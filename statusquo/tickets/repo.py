"""Every database read and write for meeting-to-tickets.

All of it runs as the app role inside viewer_session(), so row-level security limits
each table to the signed-in person's features (and, for inserts and decisions, records
them as themselves). Queries also name the viewer's features, as in db_retrieval.py.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from ..access import Viewer
from ..db import viewer_session
from ..jira.config import enabled as jira_enabled

MEETING_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_LINES = re.compile(r"\s*\(lines \d+-\d+\)$")
DRAFT_COLS = ("id, run_id, meeting_id, scope, feature, kind, issuetype, summary, description, assignee, "
              "estimate_days::float, due_date::text, blocks, existing_ticket, duplicate_hint, quote, citations, "
              "confidence, status, created_by, created_at::text, decided_by, decided_at::text, decision_note, "
              "edits, issue_key")
ISSUE_COLS = ("key, project, scope, issuetype, summary, description, status, assignee, reporter, labels, "
              "estimate_days::float, duedate::text, links, created::text, origin, draft_id, source")


class NotFound(LookupError):
    pass


class Conflict(RuntimeError):
    pass


# The real Jira's tickets under the mock Jira's column names, plus where each one is.
JIRA_COLS = ("i.key, i.project, i.scope, i.issuetype, i.summary, i.description, i.status, i.assignee, i.reporter, i.labels, "
             "i.estimate_days::float, i.duedate::text, "
             "(SELECT coalesce(jsonb_agg(jsonb_build_object('type', 'blocks', 'key', b)), '[]') FROM unnest(i.blocks) b) AS links, "
             "i.created::text, CASE WHEN d.id IS NULL THEN 'jira' ELSE 'statusquo' END AS origin, i.draft_id, "
             "CASE WHEN d.id IS NOT NULL THEN jsonb_build_object('meeting_id', d.meeting_id, 'approved_by', d.decided_by) END AS source, "
             "i.url")


def _rows(cur) -> list[dict]:
    cols = [d.name.split("::")[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


class TicketRepo:
    def __init__(self, conn, jira: bool | None = None):
        """jira: tickets come from the real Jira, and approvals go there. Default: STATUSQUO_JIRA."""
        self.conn = conn
        self.jira = jira_enabled() if jira is None else jira
        self.queries = 0     # sessions opened; a refusal before reading must leave this at 0

    def _s(self, viewer: Viewer):
        self.queries += 1
        return viewer_session(self.conn, viewer.id)

    # ---------------------------------------------------------------- meetings
    def meetings(self, viewer: Viewer) -> list[dict]:
        """Meetings with at least one segment this viewer may read, and only what those
        segments say (title, date, features of the visible parts)."""
        if not viewer.features:
            return []
        vis = sorted(viewer.features)
        with self._s(viewer) as cur:
            cur.execute(
                "SELECT split_part(substr(id, 9), '#', 1) AS mid, min(title), min(at_raw), "
                "array_agg(DISTINCT f), count(DISTINCT id) "
                "FROM sq.evidence, unnest(scope) f WHERE source = 'meeting' AND scope <@ %(v)s GROUP BY 1",
                {"v": vis})
            synth = cur.fetchall()
            cur.execute(
                "SELECT s.meeting_id, min(s.title), min(m.started_at)::text, array_agg(DISTINCT f), count(DISTINCT s.id), "
                "min(m.uploaded_by) FROM tix.segments s JOIN tix.meetings m ON m.id = s.meeting_id, unnest(s.scope) f "
                "WHERE s.scope <@ %(v)s GROUP BY 1", {"v": vis})
            ups = cur.fetchall()
            cur.execute("SELECT meeting_id, status, count(*) FROM tix.drafts WHERE scope <@ %(v)s GROUP BY 1, 2",
                        {"v": vis})
            counts: dict[str, dict] = {}
            for mid, st, n in cur.fetchall():
                counts.setdefault(mid, {})[st] = n
        out = []
        for mid, title, at, feats, n in synth:
            out.append({"id": mid, "title": _LINES.sub("", title), "at": at, "kind": mid.split("-")[1],
                        "features": sorted(feats), "segments": n, "uploaded": False, "drafts": counts.get(mid, {})})
        for mid, title, at, feats, n, by in ups:
            out.append({"id": mid, "title": title, "at": at, "kind": "upload", "features": sorted(feats),
                        "segments": n, "uploaded": True, "uploaded_by": by, "drafts": counts.get(mid, {})})
        out.sort(key=lambda m: m["at"] or "", reverse=True)
        return out

    def segments(self, viewer: Viewer, meeting_id: str) -> list[dict]:
        if not viewer.features or not MEETING_ID.fullmatch(meeting_id or ""):
            return []
        vis = sorted(viewer.features)
        with self._s(viewer) as cur:
            if meeting_id.startswith("U-"):
                cur.execute("SELECT s.id, s.scope, s.title, s.text, m.started_at::text FROM tix.segments s "
                            "JOIN tix.meetings m ON m.id = s.meeting_id "
                            "WHERE s.meeting_id = %(m)s AND s.scope <@ %(v)s ORDER BY s.seq", {"m": meeting_id, "v": vis})
            else:
                cur.execute("SELECT id, scope, title, text, at_raw FROM sq.evidence WHERE source = 'meeting' "
                            "AND (id = %(id)s OR id LIKE %(like)s) AND scope <@ %(v)s",
                            {"id": f"meeting:{meeting_id}", "like": f"meeting:{meeting_id}#%", "v": vis})
            rows = cur.fetchall()
        segs = [{"id": r[0], "scope": sorted(r[1]), "title": r[2], "text": r[3], "at": r[4]} for r in rows]
        if not meeting_id.startswith("U-"):
            def line(s):
                m = re.search(r"#L(\d+)-L(\d+)(?:\.(\d+))?$", s["id"])
                return (int(m.group(1)), int(m.group(3) or 0)) if m else (0, 0)
            segs.sort(key=line)
        return segs

    def save_upload(self, viewer: Viewer, meeting_id: str, title: str, started_at: str, context: str | None,
                    kept: list[dict], dropped: int, lines: int) -> None:
        scope = sorted({f for s in kept for f in s["scope"]})
        with self._s(viewer) as cur:
            cur.execute("INSERT INTO tix.meetings (id, title, started_at, context, scope, uploaded_by, lines, dropped_segments) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (meeting_id, title, started_at, context, scope, viewer.id, lines, dropped))
            cur.executemany("INSERT INTO tix.segments (id, meeting_id, seq, scope, speakers, title, text) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            [(s["id"], meeting_id, s["seq"], s["scope"], s["speakers"], s["title"], s["text"]) for s in kept])

    # ---------------------------------------------------------------- Jira, real or mock
    def issues(self, viewer: Viewer, features: set[str] | None = None, origin: str | None = None) -> list[dict]:
        if not viewer.features:
            return []
        want = sorted((features or viewer.features) & viewer.features)
        with self._s(viewer) as cur:
            if self.jira:
                cur.execute(f"SELECT {JIRA_COLS} FROM jira.issues i LEFT JOIN tix.drafts d ON d.id = i.draft_id "
                            "WHERE i.scope <@ %(v)s AND i.scope && %(w)s AND (%(o)s::text IS NULL OR "
                            "%(o)s = CASE WHEN d.id IS NULL THEN 'jira' ELSE 'statusquo' END) ORDER BY i.created DESC, i.key",
                            {"v": sorted(viewer.features), "w": want, "o": origin})
                return _rows(cur)
            cur.execute(f"SELECT {ISSUE_COLS} FROM tix.issues WHERE scope <@ %(v)s AND scope && %(w)s "
                        "AND (%(o)s::text IS NULL OR origin = %(o)s) ORDER BY created DESC, key",
                        {"v": sorted(viewer.features), "w": want, "o": origin})
            return _rows(cur)

    # ---------------------------------------------------------------- runs and drafts
    def save_run(self, viewer: Viewer, run: dict, drafts: list[dict]) -> None:
        with self._s(viewer) as cur:
            cur.execute("INSERT INTO tix.runs (id, meeting_id, run_by, scope, extractor, segments, drafts, dropped, cost, ms) "
                        "VALUES (%(id)s,%(meeting_id)s,%(run_by)s,%(scope)s,%(extractor)s,%(segments)s,%(drafts)s,"
                        "%(dropped)s,%(cost)s,%(ms)s)",
                        {**run, "dropped": json.dumps(run["dropped"]), "cost": json.dumps(run["cost"]) if run.get("cost") else None})
            cur.executemany(
                "INSERT INTO tix.drafts (id, run_id, meeting_id, scope, feature, kind, issuetype, summary, description, "
                "assignee, estimate_days, due_date, blocks, existing_ticket, duplicate_hint, quote, citations, confidence, "
                "created_by) VALUES (%(id)s,%(run_id)s,%(meeting_id)s,%(scope)s,%(feature)s,%(kind)s,%(issuetype)s,"
                "%(summary)s,%(description)s,%(assignee)s,%(estimate_days)s,%(due_date)s,%(blocks)s,%(existing_ticket)s,"
                "%(duplicate_hint)s,%(quote)s,%(citations)s,%(confidence)s,%(created_by)s)", drafts)

    def drafts(self, viewer: Viewer, meeting_id: str | None = None, status: str | None = None) -> list[dict]:
        if not viewer.features:
            return []
        with self._s(viewer) as cur:
            cur.execute(f"SELECT {DRAFT_COLS} FROM tix.drafts WHERE scope <@ %(v)s "
                        "AND (%(m)s::text IS NULL OR meeting_id = %(m)s) AND (%(s)s::text IS NULL OR status = %(s)s) "
                        "ORDER BY created_at DESC, id", {"v": sorted(viewer.features), "m": meeting_id, "s": status})
            rows = _rows(cur)
            if self.jira:
                self._deliveries(cur, rows)
            return rows

    @staticmethod
    def _deliveries(cur, drafts: list[dict]) -> None:
        """Adds to each approved draft how its ticket is getting on in Jira."""
        cur.execute("SELECT o.draft_id, o.state, o.error, o.warning, i.url FROM jira.outbox o LEFT JOIN jira.issues i "
                    "ON i.key = o.issue_key WHERE o.draft_id = ANY(%s)", ([d["id"] for d in drafts],))
        by = {r[0]: {"state": "pending" if r[1] == "sending" else r[1], "error": r[2], "warning": r[3], "url": r[4]}
              for r in cur.fetchall()}
        for d in drafts:
            if d["id"] in by:
                d["jira"] = by[d["id"]]

    def retry(self, viewer: Viewer, draft_id: str) -> dict:
        """Ask the worker to try a refused ticket again."""
        with self._s(viewer) as cur:
            cur.execute(f"SELECT {DRAFT_COLS} FROM tix.drafts WHERE id = %s AND scope <@ %s", (draft_id, sorted(viewer.features)))
            rows = _rows(cur)
            if not rows:
                raise NotFound(draft_id)
            cur.execute("UPDATE jira.outbox SET state = 'pending', next_at = now(), error = NULL "
                        "WHERE draft_id = %s AND state = 'failed'", (draft_id,))
            if not cur.rowcount:
                raise Conflict("not waiting for another try")
            self._deliveries(cur, rows)
            return rows[0]

    def decide(self, viewer: Viewer, draft_id: str, approve: bool, finalize, note: str | None,
               project_of: dict[str, str]) -> dict:
        """Approve or reject one draft, in one transaction. finalize(draft) returns the fields
        the ticket is created with (the draft plus the reviewer's edits) after checking them
        against the reviewer's access; it raises ValueError to refuse."""
        now = datetime.now(timezone.utc)
        with self._s(viewer) as cur:
            cur.execute(f"SELECT {DRAFT_COLS} FROM tix.drafts WHERE id = %s AND scope <@ %s FOR UPDATE",
                        (draft_id, sorted(viewer.features)))
            rows = _rows(cur)
            if not rows:
                raise NotFound(draft_id)   # missing or outside access: same answer
            d = rows[0]
            if d["status"] != "draft":
                raise Conflict(f"already {d['status']}" + (f" as {d['issue_key']}" if d["issue_key"] else ""))
            if not approve:
                cur.execute("UPDATE tix.drafts SET status = 'rejected', decided_by = %s, decided_at = %s, decision_note = %s "
                            "WHERE id = %s", (viewer.id, now, note, draft_id))
                return {**d, "status": "rejected", "decided_by": viewer.id, "decision_note": note}
            f = finalize(d)
            project = project_of[f["feature"]]
            if self.jira:
                return self._approve_for_jira(cur, viewer, d, f, project, now, note)
            cur.execute("UPDATE tix.counters SET next = next + 1 WHERE project = %s RETURNING next - 1", (project,))
            key = f"{project}-{cur.fetchone()[0]}"
            edits = _edits(d, f)
            desc = f["description"].rstrip() + (f"\n\nFrom meeting {d['meeting_id']}: \"{d['quote']}\"" if d["quote"] else "")
            cur.execute(
                "INSERT INTO tix.issues (key, project, scope, issuetype, summary, description, status, assignee, reporter, "
                "labels, estimate_days, duedate, links, origin, draft_id, source) VALUES "
                "(%s,%s,%s,%s,%s,%s,'To Do',%s,%s,%s,%s,%s,%s,'statusquo',%s,%s)",
                (key, project, f["scope"], f["issuetype"], f["summary"], desc, f["assignee"], viewer.id, [f["feature"]],
                 f["estimate_days"], f["due_date"], json.dumps([{"type": "blocks", "key": k} for k in d["blocks"]]),
                 draft_id, json.dumps({"meeting_id": d["meeting_id"], "citations": d["citations"],
                                       "approved_by": viewer.id, "run_id": d["run_id"]})))
            cur.execute("UPDATE tix.drafts SET status = 'approved', decided_by = %s, decided_at = %s, decision_note = %s, "
                        "edits = %s, issue_key = %s WHERE id = %s",
                        (viewer.id, now, note, json.dumps(edits) if edits else None, key, draft_id))
            cur.execute(f"SELECT {ISSUE_COLS} FROM tix.issues WHERE key = %s", (key,))
            return {"draft": {**d, "status": "approved", "issue_key": key, "edits": edits or None},
                    "issue": _rows(cur)[0]}


    def _approve_for_jira(self, cur, viewer: Viewer, d: dict, f: dict, project: str, now, note: str | None) -> dict:
        """The approval and the order to create the ticket, in one transaction. The background
        worker creates it, usually within seconds (statusquo/jira/deliver.py)."""
        edits = _edits(d, f)
        payload = {**{k: f[k] for k in ("summary", "description", "issuetype", "feature", "assignee", "estimate_days", "due_date")},
                   "project": project, "blocks": d["blocks"], "quote": d["quote"], "meeting_id": d["meeting_id"]}
        cur.execute("INSERT INTO jira.outbox (draft_id, scope, payload, approved_by) VALUES (%s,%s,%s,%s)",
                    (d["id"], sorted(set(f["scope"]) | set(d["scope"])), json.dumps(payload, default=str), viewer.id))
        cur.execute("UPDATE tix.drafts SET status = 'approved', decided_by = %s, decided_at = %s, decision_note = %s, edits = %s "
                    "WHERE id = %s", (viewer.id, now, note, json.dumps(edits, default=str) if edits else None, d["id"]))
        return {"draft": {**d, "status": "approved", "decided_by": viewer.id, "edits": edits or None,
                          "jira": {"state": "pending", "error": None, "warning": None, "url": None}}, "issue": None}


def _edits(d: dict, f: dict) -> dict:
    return {k: [d[k], f[k]] for k in ("summary", "description", "issuetype", "feature", "assignee", "estimate_days", "due_date")
            if _norm(d[k]) != _norm(f[k])}


def _norm(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v if v not in ("",) else None
