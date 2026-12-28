"""Copy the connected Jira projects into Postgres, and deliver approved tickets to Jira.

    python -m statusquo jira sync      one complete read
    python -m statusquo jira run       the background worker (docker-compose.jira.yml)

Every minute the worker reads what changed in the last while; every hour it reads everything,
which also notices tickets that were deleted or moved away. Jira's search can lag behind a write,
so the windows overlap, an older copy never replaces a newer one, and a ticket stored in the last
few minutes is never taken for deleted.

Everything is fetched before the database is touched, and stored in one transaction. A failed
read keeps the last good copy and records why.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..corpus import Tagger
from ..db import OWNER_URL, connect
from ..store import IndexStore
from .client import DELIVER, JiraClient, JiraError
from .config import ConfigError, JiraSource, load_source, read_token, site
from .items import MAX_COMMENTS, Builder, Ticket, status_names

log = logging.getLogger("statusquo.jira")
SCHEMA = Path(__file__).resolve().parents[2] / "db" / "jira_schema.sql"
OVERLAP_MIN = 15          # how far a "what changed" read looks back beyond the last one
GRACE = timedelta(minutes=15)
CHANGED_EVERY_S, FULL_EVERY_S, DELIVER_EVERY_S = 60, 3600, 2


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo jira schema'))")
        cur.execute(SCHEMA.read_text())
    conn.commit()


class Connection:
    """One Jira site and what's known about it: field ids and statuses, looked up again on every
    complete read."""

    def __init__(self, client: JiraClient, source: JiraSource, store: IndexStore | None = None):
        self.client, self.source = client, source
        self.store = store or IndexStore()
        self.tagger = Tagger(self.store.world, self.store.ticket_feature)
        self.builder: Builder | None = None

    @classmethod
    def from_env(cls) -> "Connection":
        store = IndexStore()
        return cls(JiraClient(site(), DELIVER, read_token()), load_source(store.world), store)

    def learn(self) -> Builder:
        names: dict[str, str] = {}
        for f in self.client.call("GET", "/field"):
            if f["name"] in self.source.field_names and f["name"] in names:
                raise JiraError(f"the site has two fields named {f['name']!r}: rename one of them", 400)
            names.setdefault(f["name"], f["id"])
        self.builder = Builder(self.source, self.store.world, self.tagger, self.client.site, names,
                               status_names(self.client.call("GET", "/status")))
        return self.builder

    # ------------------------------------------------------------ reading
    def tickets(self, raw: list[dict]) -> list[Ticket]:
        b = self.builder or self.learn()
        logs = self.client.changelogs([str(i["id"]) for i in raw], b.history_fields) if raw else {}
        out = []
        for i in raw:
            c = i["fields"].get("comment") or {}
            comments = c.get("comments") or []
            if c.get("total", 0) > len(comments):       # a search returns only some of them
                comments = self.client.call("GET", f"/issue/{i['id']}/comment",
                                            {"orderBy": "-created", "maxResults": MAX_COMMENTS})["comments"]
            out.append(b.ticket(i, logs.get(str(i["id"]), []), sorted(comments, key=lambda x: x["created"])))
        return out

    def fetch(self, since: datetime | None) -> list[Ticket]:
        """since None: everything."""
        if since is None or self.builder is None:
            self.learn()
        # A search quietly leaves out projects the account can't see, which would look like
        # every ticket in them had been deleted.
        for p in self.source.projects:
            if since is None:
                self.client.call("GET", f"/project/{p}")
        jql = f"project in ({', '.join(self.source.projects)})"
        if since is not None:
            # Minutes ago rather than a date: dates in a search are in the account's time zone.
            minutes = int((datetime.now(timezone.utc) - since).total_seconds() // 60) + OVERLAP_MIN
            jql += f' AND updated >= "-{minutes}m"'
        return self.tickets(self.client.search(jql + " ORDER BY updated ASC", self.builder.fields))

    def fetch_one(self, key: str) -> Ticket:
        """Straight from the ticket, not from search, so it is current."""
        b = self.builder or self.learn()
        return self.tickets([self.client.call("GET", f"/issue/{key}", {"fields": ",".join(b.fields)})])[0]


COLS = ("issue_id, key, project, scope, people, issuetype, summary, description, status, assignee, reporter, labels, duedate, "
        "estimate_days, epic, created, updated, activity, blocks, draft_id, url, text")


def store_tickets(cur, tickets: list[Ticket]) -> None:
    if not tickets:
        return
    # A key can pass from one ticket to another when tickets move between projects.
    cur.execute("DELETE FROM jira.issues i USING unnest(%s::text[], %s::text[]) AS n(id, key) "
                "WHERE i.key = n.key AND i.issue_id <> n.id", ([t.issue_id for t in tickets], [t.key for t in tickets]))
    sets = ", ".join(f"{c} = excluded.{c}" for c in COLS.split(", ")[1:])
    cur.executemany(
        f"INSERT INTO jira.issues ({COLS}) VALUES ({', '.join(['%s'] * 22)}) ON CONFLICT (issue_id) DO UPDATE "
        f"SET {sets}, read_at = now() WHERE excluded.updated >= jira.issues.updated",
        [(t.issue_id, t.key, t.project, sorted(t.scope), sorted(t.evidence.people), t.issuetype, t.summary, t.description,
          t.status, t.assignee, t.reporter, list(t.labels), t.duedate, t.estimate_days, t.epic, t.created, t.updated,
          json.dumps(t.activity), t.blocks, t.draft_id, t.url, t.evidence.text) for t in tickets])


def sync(conn: Connection, full: bool = True, url: str | None = None) -> dict:
    """One read. Raises nothing for a Jira problem: it is recorded and reported."""
    c = conn.client
    n0, started = c.requests, datetime.now(timezone.utc)
    rep: dict = {"ok": True, "full": full}
    try:
        with connect(url or OWNER_URL) as db, db.cursor() as cur:
            cur.execute("SELECT synced_at, site FROM jira.sync")
            last, was = cur.fetchone()
        if was and was != c.site:
            raise JiraError(f"the database holds tickets from {was}: run `python -m statusquo jira forget` to switch sites", 400)
        full = rep["full"] = full or last is None
        tickets = conn.fetch(None if full else last)
        with connect(url or OWNER_URL) as db, db.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo jira sync'))")
            gone = 0
            if full:
                cur.execute("SELECT count(*) FROM jira.issues")
                if cur.fetchone()[0] and not tickets:
                    raise JiraError("Jira returned no tickets at all, so the last copy was kept", 400)
                cur.execute("DELETE FROM jira.issues WHERE NOT (issue_id = ANY(%s)) AND read_at < %s",
                            ([t.issue_id for t in tickets], started - GRACE))
                gone = cur.rowcount
            store_tickets(cur, tickets)
            cur.execute("UPDATE jira.sync SET site = %s, synced_at = %s, full_at = CASE WHEN %s THEN %s ELSE full_at END, "
                        "error = NULL, error_at = NULL", (c.site, started, full, started))
        rep.update(tickets=len(tickets), removed=gone)
    except (JiraError, TypeError, ValueError, KeyError, AttributeError) as e:
        why = str(e)
        if not isinstance(e, JiraError):       # Jira sent something in a shape we don't know
            log.exception("reading Jira failed")
            why = f"Jira's answer couldn't be read ({type(e).__name__}); the worker's log has the details"
        rep.update(ok=False, error=why)
        with connect(url or OWNER_URL) as db, db.cursor() as cur:
            cur.execute("UPDATE jira.sync SET error = %s, error_at = now()", (why,))
    rep["requests"] = c.requests - n0
    return rep


def forget(url: str | None = None) -> None:
    """Remove everything read from Jira. Approvals and the tickets in Jira stay."""
    with connect(url or OWNER_URL) as db, db.cursor() as cur:
        cur.execute("DELETE FROM jira.issues")
        cur.execute("UPDATE jira.sync SET site = NULL, synced_at = NULL, full_at = NULL, error = NULL, error_at = NULL")


def main_sync() -> int:
    with connect(OWNER_URL) as db:
        ensure_schema(db)
    rep = sync(Connection.from_env())
    print(json.dumps(rep), flush=True)
    return 0 if rep["ok"] else 1


def run() -> int:
    """The worker. Survives anything but a missing configuration."""
    from .deliver import deliver_due

    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    conn = Connection.from_env()
    ready, next_changed, next_full = False, 0.0, 0.0
    while True:
        try:
            if not ready:
                with connect(OWNER_URL) as db:
                    ensure_schema(db)
                ready = True
            for r in deliver_due(conn):
                log.info("delivery %s", json.dumps(r))
            now = time.monotonic()
            if now >= next_changed:
                next_changed = now + CHANGED_EVERY_S
                full = now >= next_full
                rep = sync(conn, full=full)
                if full and rep["ok"]:
                    next_full = now + FULL_EVERY_S
                (log.info if rep["ok"] else log.error)("sync %s", json.dumps(rep))
        except Exception:                 # e.g. the database is restarting
            log.exception("trying again shortly")
            time.sleep(10)
        time.sleep(DELIVER_EVERY_S)


__all__ = ["Connection", "ConfigError", "sync", "run", "main_sync", "ensure_schema", "forget", "store_tickets"]
