"""The background job every connector runs. No user, no model: it reads as the connector's own
account and writes as the owner role. A question only ever reads what is stored here, as the app
role, after the access check.

Everything is fetched before the database is touched and stored in one transaction, so a failed
read keeps the last good copy and records why.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..db import OWNER_URL, connect
from ..embed import chunk
from .base import Batch, Item, Known, Source
from .http import ConnectorError
from .vectors import embed_waiting

log = logging.getLogger("statusquo.connectors")
SETTLE_S = 0.5              # people send two messages in a row, and a tool may announce one just before it can be read
SCHEMA = Path(__file__).resolve().parents[2] / "db" / "connectors_schema.sql"


def ensure_schema(url: str | None = None) -> None:
    with connect(url or OWNER_URL) as db, db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo connectors schema'))")
        cur.execute(SCHEMA.read_text())


def _lock(cur, s: Source) -> None:
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"statusquo {s.connector} sync",))


# ---------------------------------------------------------------- storing

_COLS = "id, connector, account, source, kind, at_raw, day, scope, people, title, text, url, facts, updated"
_UPSERT = (f"INSERT INTO conn.items ({_COLS}) VALUES ({', '.join(['%s'] * 14)}) ON CONFLICT (id) DO UPDATE SET "
           + ", ".join(f"{c} = excluded.{c}" for c in _COLS.split(", ")[1:])
           + ", read_at = now() WHERE excluded.updated >= conn.items.updated")


def store_items(cur, s: Source, items: list[Item]) -> None:
    for i in items:
        e = i.evidence
        cur.execute(_UPSERT, (e.id, s.connector, s.account, e.source, e.kind, e.at, e.at[:10], sorted(e.scope), sorted(e.people),
                              e.title, e.text, i.url, json.dumps(i.facts), i.updated))
        if s.searchable and cur.rowcount:       # 0: what is stored is newer
            _store_chunks(cur, s, i)


def _store_chunks(cur, s: Source, i: Item) -> None:
    """The same access tag as the item, in the same transaction. A piece whose text didn't change
    keeps its vector."""
    cs = chunk(i.evidence)
    cur.execute("DELETE FROM conn.chunks WHERE item_id = %s AND NOT (id = ANY(%s))", (i.id, [c.id for c in cs]))
    cur.executemany(
        "INSERT INTO conn.chunks (id, item_id, connector, seq, day, scope, text, sha) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON CONFLICT (id) DO UPDATE SET day = excluded.day, scope = excluded.scope, text = excluded.text, sha = excluded.sha, "
        "embedding = CASE WHEN conn.chunks.sha = excluded.sha THEN conn.chunks.embedding END",
        [(c.id, i.id, s.connector, c.seq, c.day, sorted(c.scope), c.text, c.sha) for c in cs])


def remove_items(cur, s: Source, ids: set[str]) -> None:
    if ids:
        cur.execute("DELETE FROM conn.items WHERE connector = %s AND account = %s AND id = ANY(%s)",
                    (s.connector, s.account, sorted(ids)))


def known_items(cur, s: Source) -> dict[str, Known]:
    cur.execute("SELECT id, updated, read_at, facts FROM conn.items WHERE connector = %s AND account = %s", (s.connector, s.account))
    return {r[0]: Known(*r[1:]) for r in cur.fetchall()}


def forget(connector: str, url: str | None = None, keep: list[str] | None = None) -> None:
    """Drop the local copy. Nothing changes in the tool. keep: accounts to leave alone."""
    with connect(url or OWNER_URL) as db, db.cursor() as cur:
        for t in ("items", "sync"):
            cur.execute(f"DELETE FROM conn.{t} WHERE connector = %s AND NOT (account = ANY(%s))", (connector, keep or []))


# ---------------------------------------------------------------- one read

def sync(s: Source, full: bool = True, url: str | None = None, embedder: Callable | None = None) -> dict:
    """Raises nothing for a problem with the tool: it is recorded and reported."""
    url = url or OWNER_URL
    n0, started = s.requests, datetime.now(timezone.utc)
    rep: dict = {"connector": s.connector, "account": s.account, "ok": True, "full": full}
    try:
        with connect(url) as db, db.cursor() as cur:
            _lock(cur, s)
            s.prepare(cur)
            if s.only_one:
                cur.execute("SELECT account FROM conn.sync WHERE connector = %s AND account <> %s AND synced_at IS NOT NULL",
                            (s.connector, s.account))
                if was := cur.fetchone():
                    raise ConnectorError(f"the database holds data from {was[0]}: run `python -m statusquo {s.connector} forget` "
                                         "to switch", 400)
            cur.execute("INSERT INTO conn.sync (connector, account, scope) VALUES (%s,%s,%s) ON CONFLICT (connector, account) "
                        "DO UPDATE SET scope = excluded.scope RETURNING synced_at, rules", (s.connector, s.account, sorted(s.scope)))
            last, rules = cur.fetchone()
            known = known_items(cur, s)
        now_rules = hashlib.sha256(s.rules().encode()).hexdigest()
        full = rep["full"] = full or last is None or rules != now_rules
        batch = s.read(None if full else last, known)
        with connect(url) as db, db.cursor() as cur:
            _lock(cur, s)
            s.save(cur, batch)
            cur.execute("UPDATE conn.sync SET synced_at = %s, full_at = CASE WHEN %s THEN %s ELSE full_at END, "
                        "rules = CASE WHEN %s THEN %s ELSE rules END, counts = %s, notes = %s, error = NULL, error_at = NULL "
                        "WHERE connector = %s AND account = %s",
                        (started, full, started, full, now_rules, json.dumps(batch.counts), batch.notes, s.connector, s.account))
        rep.update(items=len(batch.items), removed=len(batch.gone), **batch.counts, notes=batch.notes)
    except (ConnectorError, TypeError, ValueError, KeyError, AttributeError) as e:
        why = str(e)
        if not isinstance(e, ConnectorError):       # the tool sent something in a shape we don't know
            log.exception("reading %s failed", s.connector)
            why = f"{s.connector.capitalize()}'s answer couldn't be read ({type(e).__name__}); the worker's log has the details"
        rep.update(ok=False, error=why)
        with connect(url) as db, db.cursor() as cur:
            cur.execute("INSERT INTO conn.sync (connector, account, scope, error, error_at) VALUES (%s,%s,%s,%s,now()) "
                        "ON CONFLICT (connector, account) DO UPDATE SET error = excluded.error, error_at = excluded.error_at",
                        (s.connector, s.account, sorted(s.scope), why))
    if s.searchable:
        rep["waiting_for_vectors"] = embed_waiting(s.connector, url, embedder)
    rep["requests"] = s.requests - n0
    return rep


# ---------------------------------------------------------------- the worker

def run(sources: list[Source], full_every_s: float, changed_every_s: float | None = None, tick: Callable | None = None,
        tick_every_s: float = 2, url: str | None = None, news: threading.Event | None = None, news_gap_s: float = 0) -> int:
    """Forever. Survives anything but a missing configuration. tick: something else to do in between,
    like delivering what people approved. news: set by a connector whose tool says when something
    changed; then it reads at once, but not sooner than news_gap_s after the last read began."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ready = False
    pause = tick_every_s if tick else min(5, changed_every_s or full_every_s)
    earliest, next_changed, next_full = 0.0, 0.0, {id(s): 0.0 for s in sources}
    while True:
        try:
            if not ready:
                ensure_schema(url)
                ready = True
            if tick:
                tick()
            now = time.monotonic()
            if now >= next_changed or (news is not None and news.is_set() and now >= earliest):
                if news is not None:
                    news.clear()                    # before reading: what comes in meanwhile is read next
                earliest, next_changed = now + news_gap_s, now + (changed_every_s or full_every_s)
                for s in sources:
                    full = now >= next_full[id(s)]
                    rep = sync(s, full, url)
                    if rep["full"] and rep["ok"]:
                        next_full[id(s)] = now + full_every_s
                    (log.info if rep["ok"] else log.error)("sync %s", json.dumps(rep))
        except Exception:                 # e.g. the database is restarting
            log.exception("trying again shortly")
            time.sleep(10)
        if news is None:
            time.sleep(pause)
        elif news.wait(pause):
            time.sleep(max(SETTLE_S, min(pause, earliest - time.monotonic())))


__all__ = ["Batch", "ensure_schema", "forget", "known_items", "remove_items", "run", "store_items", "sync"]
