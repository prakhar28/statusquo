"""Load the dataset into Postgres.

    docker compose up -d db
    python -m statusquo db load            # schema + data + vectors from the committed cache
    python -m statusquo db load --hash     # use the offline HashEmbedder instead (tests, no cache)

Runs as the owner role (DATABASE_URL). It reads everything once, like `index`: it's the
indexing step, not a request. Loads:
  synth.*      the raw tool data (db/schema.sql + data/seed.sql), for reference and the UI
  sq.evidence  every tagged evidence item from data/index/
  sq.chunks    chunks of each item with their vector, same scope as the item
  sq.tickets   per-ticket facts (status, due, estimate, every activity timestamp)

With the real Jira on, everything in schema sq moves forward by STATUSQUO_STORY_SHIFT_DAYS, the
same amount `jira fill` moved the tickets (see story_dates.py). synth.* and the mock Jira stay as
written; that mode reads neither.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import replace
from datetime import date, timedelta

from .corpus import DATA, Evidence
from .db import OWNER_URL, connect
from .embed import Chunk, EmbeddingCache, HashEmbedder, chunks_of
from .store import IndexStore
from .story_dates import move_evidence, move_stamp, move_text, shift_from_env

ROOT = DATA.parent


def move_chunk(c: Chunk, e: Evidence, shift: timedelta, targets: dict[str, date]) -> Chunk:
    moved = move_evidence(replace(e, text=c.text), shift, targets)
    return replace(c, day=moved.at[:10], text=moved.text)


def ticket_activity(issues: list[dict]) -> dict[str, list[dict]]:
    """Everything that happened to each ticket, in Jira and GitHub, oldest first."""
    gh = json.loads((DATA / "artifacts" / "github.json").read_text())
    acts: dict[str, list[dict]] = defaultdict(list)
    for c in gh["commits"]:
        if c.get("ticket"):
            acts[c["ticket"]].append({"at": c["at"], "what": "commit", "by": c["author"],
                                      "evidence_id": f"github:commit:{c['repo']}@{c['sha'][:10]}"})
    for pr in gh["pull_requests"]:
        if not pr.get("ticket"):
            continue
        eid = f"github:pr:{pr['repo']}#{pr['number']}"
        acts[pr["ticket"]].append({"at": pr["created_at"], "what": "pr_opened", "by": pr["author"], "evidence_id": eid})
        if pr.get("merged_at"):
            acts[pr["ticket"]].append({"at": pr["merged_at"], "what": "pr_merged", "by": pr["author"], "evidence_id": eid})
        for r in pr.get("reviews", []):
            acts[pr["ticket"]].append({"at": r["at"], "what": f"review_{r['state']}", "by": r["reviewer"], "evidence_id": eid})
    for i in issues:
        a = acts[i["key"]]
        a += [{"at": c["at"], "what": f"{c['field']}: {c['from']} -> {c['to']}", "by": c["author"],
               "evidence_id": f"jira:{i['key']}"} for c in i["changelog"]]
        a += [{"at": c["at"], "what": "comment", "by": c["author"], "evidence_id": f"jira:{i['key']}"}
              for c in i["comments"] if c["author"] != "github-bot"]  # bot comments mirror PR events
        a.sort(key=lambda x: x["at"])
    return acts


def ticket_rows(store: IndexStore, ev_scope: dict[str, frozenset]) -> list[dict]:
    jira = json.loads((DATA / "artifacts" / "jira.json").read_text())["issues"]
    acts = ticket_activity(jira)
    rows = []
    for i in jira:
        scope = ev_scope.get(f"jira:{i['key']}")
        if not scope:
            continue
        a = acts[i["key"]]
        m = re.search(r"Estimate:\s*([\d.]+)d", i.get("description") or "")
        rows.append({"key": i["key"], "scope": sorted(scope), "issuetype": i["issuetype"], "summary": i["summary"],
                     "status": i["status"], "assignee": i["assignee"], "duedate": i.get("duedate"),
                     "estimate_days": float(m.group(1)) if m else None, "epic": i.get("epic"),
                     "created": i["created"], "activity": a, "last_activity": a[-1]["at"] if a else None})
    return rows


def move_tickets(rows: list[dict], shift: timedelta) -> list[dict]:
    if not shift:
        return rows
    return [{**t, "duedate": move_stamp(t["duedate"], shift), "created": move_stamp(t["created"], shift),
             "last_activity": move_stamp(t["last_activity"], shift),
             "activity": [{**a, "at": move_stamp(a["at"], shift),
                           "what": move_text(a["what"], date.fromisoformat(a["at"][:10]), shift)} for a in t["activity"]]}
            for t in rows]


def load(url: str | None = None, use_hash: bool = False, with_raw: bool = True, shift: timedelta | None = None) -> dict:
    shift = shift_from_env() if shift is None else shift
    store = IndexStore()
    w = store.world
    items = [e for k in store.manifest["partitions"] for e in store.load(k)]
    chunks = chunks_of(items)

    cache = None if use_hash else EmbeddingCache()
    if cache is not None and cache.missing(chunks):
        n = len(cache.missing(chunks))
        if cache.vecs:
            raise SystemExit(f"{n} chunks have no cached vector. Run: python -m statusquo embed  (or pass --hash)")
        cache = None  # no cache at all: fall back to the hash embedder, and say so
    if cache is None:
        embedder = HashEmbedder()
        vecs = embedder.embed([c.text for c in chunks])
        embedder_name, dim = "hash", embedder.dim
    else:
        vecs = [cache.get(c) for c in chunks]
        embedder_name, dim = cache.model, cache.dim

    # Dates move after the vectors are looked up: a vector is found by the text it was made from,
    # and a different date in a sentence isn't worth paying to embed everything again.
    if shift:
        targets = {f["id"]: date.fromisoformat(f["target_date"]) for f in w["features"] if f.get("target_date")}
        said = {e.id: e for e in items}
        chunks = [move_chunk(c, said[c.evidence_id], shift, targets) for c in chunks]
        items = [move_evidence(e, shift, targets) for e in items]

    with connect(url or OWNER_URL, autocommit=False) as conn:
        cur = conn.cursor()
        if with_raw:
            cur.execute((ROOT / "db" / "schema.sql").read_text())
            cur.execute((DATA / "seed.sql").read_text().replace("BEGIN;", "").replace("COMMIT;", ""))
        cur.execute("SET search_path = public")
        cur.execute((ROOT / "db" / "app_schema.sql").read_text())
        conn.commit()
        from pgvector.psycopg import register_vector
        register_vector(conn)

        cur.executemany("INSERT INTO sq.people VALUES (%s,%s,%s,%s)",
                        [(p["id"], p["name"], p["role"], p.get("team")) for p in w["people"]])
        cur.executemany("INSERT INTO sq.features VALUES (%s,%s,%s,%s)",
                        [(f["id"], f["name"], f["team"], move_stamp(f.get("target_date"), shift)) for f in w["features"]])
        cur.executemany("INSERT INTO sq.feature_access VALUES (%s,%s)",
                        [(pid, fid) for pid, fs in w["access"].items() for fid in fs])
        cur.executemany(
            "INSERT INTO sq.evidence (id, source, kind, at, at_raw, day, scope, people, title, text) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            [(e.id, e.source, e.kind, e.at if "T" in (e.at or "") else None, e.at or "", (e.at or "")[:10],
              sorted(e.scope), sorted(e.people), e.title, e.text) for e in items])
        cur.executemany(
            "INSERT INTO sq.chunks (id, evidence_id, seq, day, scope, text, sha, embedding) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            [(c.id, c.evidence_id, c.seq, c.day, sorted(c.scope), c.text, c.sha, v) for c, v in zip(chunks, vecs)])
        tickets = move_tickets(ticket_rows(store, {e.id: e.scope for e in items}), shift)
        cur.executemany(
            "INSERT INTO sq.tickets (key, scope, issuetype, summary, status, assignee, duedate, estimate_days, epic, "
            "created, activity, last_activity) VALUES (%(key)s,%(scope)s,%(issuetype)s,%(summary)s,%(status)s,"
            "%(assignee)s,%(duedate)s,%(estimate_days)s,%(epic)s,%(created)s,%(activity)s,%(last_activity)s)",
            [{**t, "activity": json.dumps(t["activity"])} for t in tickets])
        meta = {"embedder": embedder_name, "dim": dim, "evidence": len(items), "chunks": len(chunks),
                "tickets": len(tickets), "index_version": store.manifest["version"],
                "story_shift_days": shift.days}
        cur.execute("INSERT INTO sq.meta VALUES ('load', %s)", (json.dumps(meta),))
        conn.commit()
        meta["mock_jira"] = load_tickets_schema(conn, {e.id: e.scope for e in items})
    return meta


def load_tickets_schema(conn, ev_scope: dict[str, frozenset]) -> dict:
    """Schema tix (meeting-to-tickets and the mock Jira) and what connectors store. Kept across reloads: it seeds the
    synthetic Jira issues only where missing, and never removes approved tickets."""
    cur = conn.cursor()
    cur.execute((ROOT / "db" / "tickets_schema.sql").read_text())
    cur.execute((ROOT / "db" / "connectors_schema.sql").read_text())
    cur.execute((ROOT / "db" / "jira_schema.sql").read_text())
    jira = json.loads((DATA / "artifacts" / "jira.json").read_text())["issues"]
    rows, nxt = [], {}
    for i in jira:
        n = int(i["key"].split("-")[1])
        nxt[i["project"]] = max(nxt.get(i["project"], 0), n + 1)
        scope = ev_scope.get(f"jira:{i['key']}")
        if not scope:
            continue
        m = re.search(r"Estimate:\s*([\d.]+)d", i.get("description") or "")
        rows.append((i["key"], i["project"], sorted(scope), i["issuetype"], i["summary"], i.get("description") or "",
                     i["status"], i["assignee"], i["reporter"], i["labels"], float(m.group(1)) if m else None,
                     i.get("duedate"), json.dumps(i.get("links") or []), i["created"]))
    cur.executemany(
        "INSERT INTO tix.issues (key, project, scope, issuetype, summary, description, status, assignee, reporter, "
        "labels, estimate_days, duedate, links, created) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (key) DO NOTHING", rows)
    cur.executemany("INSERT INTO tix.counters VALUES (%s, %s) ON CONFLICT (project) DO UPDATE "
                    "SET next = GREATEST(tix.counters.next, excluded.next)", sorted(nxt.items()))
    cur.execute("SELECT count(*) FILTER (WHERE origin = 'seed'), count(*) FILTER (WHERE origin <> 'seed') FROM tix.issues")
    seeded, approved = cur.fetchone()
    conn.commit()
    return {"seeded_issues": seeded, "approved_issues": approved}


def ensure_tickets(url: str | None = None) -> dict:
    """Apply schema tix to an already loaded database (e.g. a Docker volume from before it existed)."""
    store = IndexStore()
    scope = {e.id: e.scope for k in store.manifest["partitions"] for e in store.load(k)}
    with connect(url or OWNER_URL, autocommit=False) as conn:
        return load_tickets_schema(conn, scope)


def reset_tickets(url: str | None = None) -> None:
    """Remove every upload, run, draft and approved ticket (tests, demo reset)."""
    with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM tix.issues WHERE origin <> 'seed'")
        cur.execute("DELETE FROM jira.outbox")
        cur.execute("DELETE FROM tix.drafts")
        cur.execute("DELETE FROM tix.runs")
        cur.execute("DELETE FROM tix.meetings")
        cur.execute("UPDATE tix.counters c SET next = coalesce((SELECT max(split_part(key, '-', 2)::int) + 1 "
                    "FROM tix.issues i WHERE i.project = c.project), c.next)")
        conn.commit()


def needs_load(url: str | None = None) -> bool:
    """True unless the database already holds this exact dataset (same index version, dates,
    item and chunk counts, and the committed vectors if there is a complete cache)."""
    import psycopg

    store = IndexStore()
    try:
        with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
            cur.execute("SELECT value FROM sq.meta WHERE key = 'load'")
            row = cur.fetchone()
    except psycopg.Error:
        return True
    if not row:
        return True
    m = row[0]
    items = [e for k in store.manifest["partitions"] for e in store.load(k)]
    cache = EmbeddingCache()
    want_emb = cache.model if cache.vecs and not cache.missing(chunks_of(items)) else "hash"
    return not (m.get("index_version") == store.manifest["version"] and m.get("evidence") == len(items)
                and m.get("story_shift_days", 0) == shift_from_env().days
                and m.get("chunks") == len(chunks_of(items)) and m.get("embedder") == want_emb)
