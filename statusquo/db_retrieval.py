"""Permission-filtered retrieval on Postgres + pgvector.

Same contract as retrieval.Retriever (and the same evals pass against it):
  1. The asker is resolved to a Viewer and the question's topic is read. A refusal
     returns here: no query is sent to the database at all.
  2. Every query runs as the app role inside viewer_session(), so row-level security
     limits every evidence table to the asker's features.
  3. Every query also names the asker's features itself: `scope <@ %(visible)s`.
  4. Vector search puts that filter in a MATERIALIZED CTE. Postgres must build the
     permitted set first and only then order it by distance, so similarity is only
     ever computed over rows the asker may see, and a top-k can't come back short
     because restricted rows crowded it out.
"""
from __future__ import annotations

import copy
from datetime import timezone

import numpy as np

from .access import Viewer
from .corpus import Evidence
from .jira.config import enabled as jira_enabled
from .db import APP_URL, borrow, connect, viewer_session
from .retrieval import Retriever
from .store import IndexStore, scope_key

SEARCH_SQL = """
WITH permitted AS MATERIALIZED (
    SELECT id, evidence_id, scope, text, embedding
    FROM sq.chunks
    WHERE scope <@ %(visible)s            -- the asker's access, before anything else
      AND scope && %(wanted)s             -- the features the question is about
      AND day <= %(as_of)s
      AND (%(sources)s::text[] IS NULL OR split_part(evidence_id, ':', 1) = ANY(%(sources)s))
)
SELECT id, evidence_id, scope, text, embedding <=> %(q)s AS distance
FROM permitted
ORDER BY distance
LIMIT %(k)s
"""


# With the real Jira connected, its tickets stand in for the synthetic Jira's. Row-level security
# applies to both tables, and callers filter this on scope like the plain table.
JIRA_EVIDENCE = """(
    SELECT id, source, kind, at_raw, day, scope, people, title, text FROM sq.evidence WHERE source <> 'jira'
    UNION ALL
    SELECT 'jira:' || key, 'jira', 'issue', to_char(updated AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
           (updated AT TIME ZONE 'UTC')::date, scope, people, summary, text FROM jira.issues
) AS evidence"""


class DbStore(IndexStore):
    """Metadata from data/index/manifest.json (no evidence text); evidence from Postgres.
    `opened` records the scope of every row read, so evals can prove nothing outside
    the asker's access was read."""

    def load(self, key: str):  # pragma: no cover - the DB path never reads partition files
        raise RuntimeError("DbStore reads evidence from Postgres, not from partition files")


class DbRetriever(Retriever):
    def __init__(self, conn=None, url: str | None = None):
        """conn: a connection, or a pool (db.make_pool)."""
        super().__init__(DbStore())
        self.conn = conn or connect(url or APP_URL, autocommit=True)
        self.jira = jira_enabled()     # tickets come from the real Jira, not the synthetic one
        self.queries = 0  # number of evidence queries sent; refusals must leave this at 0

    def for_request(self) -> "DbRetriever":
        """The same retriever with its own audit counters. Everything else is shared and read-only."""
        r = copy.copy(self)
        r.store = copy.copy(self.store)
        r.store.opened = []
        r.queries = 0
        return r

    def _session(self, viewer: Viewer):
        self.queries += 1
        return viewer_session(self.conn, viewer.id)

    def _note(self, scopes) -> None:
        for s in scopes:
            k = scope_key(s)
            if k not in self.store.opened:
                self.store.opened.append(k)

    @property
    def _evidence_rows(self) -> str:
        return JIRA_EVIDENCE if self.jira else "sq.evidence"

    # ---------------------------------------------------------------- Retriever hook
    def _read(self, viewer: Viewer, wanted: set[str], as_of: str | None):
        with self._session(viewer) as cur:
            cur.execute(
                f"SELECT id, source, kind, at_raw, day, scope, people, title, text "
                f"FROM {self._evidence_rows} WHERE scope <@ %(visible)s AND scope && %(wanted)s "
                "AND day <= %(as_of)s",
                {"visible": sorted(viewer.features), "wanted": sorted(wanted), "as_of": as_of or "9999-12-31"})
            rows = cur.fetchall()
        items = [_ev(r) for r in rows]
        self._note({e.scope for e in items})
        return sorted({scope_key(e.scope) for e in items}), items

    # ---------------------------------------------------------------- agent tools
    def search(self, viewer: Viewer, query_vec: np.ndarray, wanted: set[str], as_of: str | None,
               k: int = 12, sources: list[str] | None = None) -> list[dict]:
        if not viewer.features or not wanted:
            return []
        with self._session(viewer) as cur:
            cur.execute(SEARCH_SQL, {"visible": sorted(viewer.features), "wanted": sorted(wanted & viewer.features),
                                     "as_of": as_of or "9999-12-31", "sources": sources,
                                     "q": np.asarray(query_vec, dtype=np.float32), "k": k})
            rows = cur.fetchall()
        self._note({frozenset(r[2]) for r in rows})
        return [{"chunk_id": r[0], "evidence_id": r[1], "scope": sorted(r[2]), "text": r[3], "distance": float(r[4])}
                for r in rows]

    def evidence(self, viewer: Viewer, ids: list[str] | None = None, like: list[str] | None = None,
                 as_of: str | None = None) -> list[Evidence]:
        if not viewer.features or not (ids or like):
            return []
        with self._session(viewer) as cur:
            cur.execute(
                "SELECT id, source, kind, at_raw, day, scope, people, title, text "
                f"FROM {self._evidence_rows} WHERE scope <@ %(visible)s AND day <= %(as_of)s "
                "AND (id = ANY(%(ids)s) OR id LIKE ANY(%(like)s))",
                {"visible": sorted(viewer.features), "as_of": as_of or "9999-12-31",
                 "ids": ids or [], "like": like or []})
            items = [_ev(r) for r in cur.fetchall()]
        self._note({e.scope for e in items})
        return items

    def tickets(self, viewer: Viewer, wanted: set[str]) -> list[dict]:
        if not viewer.features or not wanted:
            return []
        with self._session(viewer) as cur:
            cur.execute(
                "SELECT key, scope, issuetype, summary, status, assignee, duedate::text, estimate_days, epic, "
                + ("created::text, activity, blocks, draft_id IS NOT NULL AS from_meeting, url FROM jira.issues " if self.jira else
                   "created::text, activity FROM sq.tickets ") +
                "WHERE scope <@ %(visible)s AND scope && %(wanted)s "
                "ORDER BY key",
                {"visible": sorted(viewer.features), "wanted": sorted(wanted & viewer.features)})
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self._note({frozenset(r["scope"]) for r in rows})
        for r in rows:
            r["estimate_days"] = float(r["estimate_days"]) if r["estimate_days"] is not None else None
        return rows

    def approved_tickets(self, viewer: Viewer, today: str) -> list[dict]:
        """Tickets approved from meetings, in the same shape as tickets(). `today` is the
        company's current day. The synthetic company's calendar stops in October, so a ticket
        approved later than that counts as created on its last day."""
        if not viewer.features or self.jira:       # with the real Jira, tickets() already has them
            return []
        with self._session(viewer) as cur:
            cur.execute(
                "SELECT key, scope, issuetype, summary, status, assignee, duedate::text, estimate_days::float, "
                "NULL AS epic, least(created, (%(today)s::date + 1)::timestamptz - interval '1 second')::text AS created, links "
                "FROM tix.issues WHERE origin = 'statusquo' AND scope <@ %(visible)s ORDER BY key",
                {"visible": sorted(viewer.features), "today": today})
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self._note({frozenset(r["scope"]) for r in rows})
        for r in rows:
            r["blocks"] = [x["key"] for x in r.pop("links") if x.get("type") == "blocks"]
            r["activity"] = []        # filing a ticket isn't work on it
            r["from_meeting"] = True
        return rows

    def jira_state(self, viewer: Viewer) -> dict:
        """When Jira was last read, and why the latest attempt failed if it did."""
        with viewer_session(self.conn, viewer.id) as cur:
            cur.execute("SELECT synced_at, error, extract(epoch FROM now() - synced_at)::float FROM jira.sync")
            at, err, age = cur.fetchone() or (None, None, None)
        return {"synced_at": at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if at else None,
                "error": err, "age_s": age}

    def github(self, viewer: Viewer, wanted: set[str]) -> dict[str, dict]:
        """Connected repositories by feature: when each was last synced, and the facts about
        every item in it this person may see."""
        feats = sorted(wanted & viewer.features & self.connected)
        out: dict[str, dict] = {f: {"synced_at": None, "error": None, "cut_short": [], "items": []} for f in feats}
        if not feats:
            return out
        with self._session(viewer) as cur:
            cur.execute("SELECT to_regclass('sq.github_items') IS NOT NULL")
            if not cur.fetchone()[0]:
                return out          # never synced
            cur.execute("SELECT feature, synced_at, error, cut_short FROM sq.github_sync WHERE feature = ANY(%s)", (feats,))
            for f, at, err, cut in cur.fetchall():
                out[f].update(synced_at=at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if at else None,
                              error=err, cut_short=cut)
            cur.execute("SELECT i.feature, i.id, i.kind, i.number, i.author, i.draft, i.url, i.activity, i.scope, e.title "
                        "FROM sq.github_items i JOIN sq.evidence e USING (id) "
                        "WHERE i.scope <@ %(visible)s AND i.feature = ANY(%(feats)s)",
                        {"visible": sorted(viewer.features), "feats": feats})
            cols = [d.name for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self._note({frozenset(r["scope"]) for r in rows})
        for r in rows:
            out[r["feature"]]["items"].append(r)
        return out

    def embedder_name(self) -> str:
        with borrow(self.conn) as conn:
            return self.stored_embedder(conn)

    def story_shift_days(self) -> int:
        """How far `db load` moved the sample work's dates (0: as written)."""
        with borrow(self.conn) as conn, conn.cursor() as cur:
            cur.execute("SELECT coalesce((value->>'story_shift_days')::int, 0) FROM sq.meta WHERE key = 'load'")
            row = cur.fetchone()
        return row[0] if row else 0

    @staticmethod
    def stored_embedder(conn) -> str:
        with conn.cursor() as cur:
            cur.execute("SELECT value->>'embedder' FROM sq.meta WHERE key = 'load'")
            row = cur.fetchone()
        return row[0] if row else "unknown"


def _ev(r) -> Evidence:
    return Evidence(r[0], r[1], r[2], r[3], frozenset(r[5]), frozenset(r[6]), r[7], r[8])
