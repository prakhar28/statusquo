"""Reads the connected Jira projects, and runs the worker that also delivers approved tickets.

    python -m statusquo jira sync      one complete read
    python -m statusquo jira run       the background worker (docker-compose.jira.yml)

Every minute the worker reads what changed in the last while; every hour it reads everything,
which also notices tickets that were deleted or moved away. Jira's search can lag behind a write,
so the windows overlap, and a ticket stored in the last few minutes is never taken for deleted.

Storing, and what happens when a read fails, is the shared part's job (statusquo/connectors/sync.py).
A ticket's text goes there. The facts the checks need (status, due date, activity) are Jira's own
table, jira.issues, written in the same transaction.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..connectors import sync as shared
from ..connectors.base import Batch, Item, Known, Source
from ..connectors.spec import ConfigError
from ..corpus import Tagger
from ..db import OWNER_URL, connect
from ..store import IndexStore
from .client import DELIVER, JiraClient, JiraError
from .config import JiraSource, load_source, read_token, site
from .items import MAX_COMMENTS, Builder, Ticket, status_names

log = logging.getLogger("statusquo.jira")
SCHEMA = Path(__file__).resolve().parents[2] / "db" / "jira_schema.sql"
OVERLAP_MIN = 15          # how far a "what changed" read looks back beyond the last one
GRACE = timedelta(minutes=15)
CHANGED_EVERY_S, FULL_EVERY_S, DELIVER_EVERY_S = 60, 3600, 2


def ensure_schema(url: str | None = None) -> None:
    shared.ensure_schema(url)
    with connect(url or OWNER_URL) as db, db.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo jira schema'))")
        cur.execute(SCHEMA.read_text())


class Connection(Source):
    """One Jira site and what's known about it: field ids and statuses, looked up again on every
    complete read."""

    connector = "jira"

    def __init__(self, client: JiraClient, source: JiraSource, store: IndexStore | None = None):
        self.client, self.source = client, source
        self.store = store or IndexStore()
        self.tagger = Tagger(self.store.world, self.store.ticket_feature)
        self.builder: Builder | None = None

    @classmethod
    def from_env(cls) -> "Connection":
        store = IndexStore()
        return cls(JiraClient(site(), DELIVER, read_token()), load_source(store.world), store)

    @property
    def account(self) -> str:
        return self.client.site

    @property
    def requests(self) -> int:
        return self.client.requests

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

    def read(self, since: datetime | None, known: dict[str, Known]) -> Batch:
        started = datetime.now(timezone.utc)
        tickets = self.fetch(since)
        gone: set[str] = set()
        if since is None:
            if known and not tickets:
                raise JiraError("Jira returned no tickets at all, so the last copy was kept", 400)
            seen = {t.evidence.id for t in tickets}
            gone = {i for i, k in known.items() if i not in seen and k.read_at < started - GRACE}
        return Batch(tickets, gone, {"tickets": len(tickets)})

    def save(self, cur, batch: Batch) -> None:
        cur.execute("DELETE FROM jira.issues WHERE key = ANY(%s)", ([i.removeprefix("jira:") for i in batch.gone],))
        shared.remove_items(cur, self, batch.gone)
        store_tickets(cur, batch.items, self)


COLS = ("issue_id, key, project, scope, people, issuetype, summary, description, status, assignee, reporter, labels, duedate, "
        "estimate_days, epic, created, updated, activity, blocks, draft_id, url")


def store_tickets(cur, tickets: list[Ticket], conn: Connection) -> None:
    if not tickets:
        return
    ids, keys = [t.issue_id for t in tickets], [t.key for t in tickets]
    # A ticket that moved to another project has a new key: its text under the old one goes.
    cur.execute("SELECT 'jira:' || i.key FROM jira.issues i JOIN unnest(%s::text[], %s::text[]) AS n(id, key) ON i.issue_id = n.id "
                "WHERE i.key <> n.key AND NOT (i.key = ANY(%s))", (ids, keys, keys))
    shared.remove_items(cur, conn, {r[0] for r in cur.fetchall()})
    # A key can pass from one ticket to another when tickets move between projects.
    cur.execute("DELETE FROM jira.issues i USING unnest(%s::text[], %s::text[]) AS n(id, key) "
                "WHERE i.key = n.key AND i.issue_id <> n.id", (ids, keys))
    sets = ", ".join(f"{c} = excluded.{c}" for c in COLS.split(", ")[1:])
    cur.executemany(
        f"INSERT INTO jira.issues ({COLS}) VALUES ({', '.join(['%s'] * 21)}) ON CONFLICT (issue_id) DO UPDATE "
        f"SET {sets}, read_at = now() WHERE excluded.updated >= jira.issues.updated",
        [(t.issue_id, t.key, t.project, sorted(t.scope), sorted(t.evidence.people), t.issuetype, t.summary, t.description,
          t.status, t.assignee, t.reporter, list(t.labels), t.duedate, t.estimate_days, t.epic, t.created, t.updated,
          json.dumps(t.activity), t.blocks, t.draft_id, t.url) for t in tickets])
    shared.store_items(cur, conn, [Item(t.evidence, t.updated, t.url) for t in tickets])


def sync(conn: Connection, full: bool = True, url: str | None = None) -> dict:
    return shared.sync(conn, full, url)


def forget_tickets(url: str | None = None) -> None:
    with connect(url or OWNER_URL) as db, db.cursor() as cur:
        cur.execute("DELETE FROM jira.issues")


def forget(url: str | None = None) -> None:
    """Remove everything read from Jira. Approvals and the tickets in Jira stay."""
    forget_tickets(url)
    shared.forget("jira", url)


def run() -> int:
    from .deliver import deliver_due

    ensure_schema()
    conn = Connection.from_env()

    def tick() -> None:
        for r in deliver_due(conn):
            log.info("delivery %s", json.dumps(r))

    return shared.run([conn], FULL_EVERY_S, CHANGED_EVERY_S, tick, DELIVER_EVERY_S)


__all__ = ["Connection", "ConfigError", "sync", "run", "ensure_schema", "forget", "store_tickets"]
