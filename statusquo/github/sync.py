"""Reads the connected repositories. What happens to the result is the shared part's job
(statusquo/connectors/sync.py).

    python -m statusquo github sync                 once
    python -m statusquo github run --every 1800     keep going (the github-sync service)

Every read is complete. Repositories removed from the config are removed from the database too.
"""
from __future__ import annotations

from datetime import datetime, timezone

from ..connectors import sync as shared
from ..connectors.base import Batch, Item, Known, Source
from ..corpus import Tagger
from ..db import OWNER_URL, connect
from ..store import IndexStore
from .client import GitHubClient
from .config import RepoSource, load_sources, overlay
from .items import Builder, GitHubItem

MAX_COMMITS, MAX_PULLS, MAX_ISSUES = 500, 300, 300
MAX_DETAILED = 20     # pull requests whose reviews are read: every open one first, then the latest


def fetch(source: RepoSource, tagger: Tagger, client: GitHubClient) -> tuple[list[GitHubItem], list[str]]:
    """(items, which lists were cut short)"""
    b = Builder(source, tagger)
    branch = client.get()["default_branch"]
    pulls, more_p = client.pages("/pulls", MAX_PULLS, state="all", sort="updated", direction="desc")
    commits, more_c = client.pages("/commits", MAX_COMMITS, sha=branch)
    issues, more_i = client.pages("/issues", MAX_ISSUES, state="all", sort="updated", direction="desc")
    items: dict[str, GitHubItem] = {}

    def add_commit(c: dict, where: str, pull: int | None = None) -> None:
        if len(c.get("parents") or []) > 1:
            return                      # merge commits: the pull request already says it
        it = b.commit(c, where, pull)
        items.setdefault(it.id, it)

    for c in commits:
        add_commit(c, branch)
    pulls.sort(key=lambda p: p["state"] != "open")   # stable: open first, then latest updated
    for n, p in enumerate(pulls):
        sub = f"/pulls/{p['number']}"
        reviews, own = None, []
        if n < MAX_DETAILED:
            reviews, _ = client.pages(f"{sub}/reviews", 100)
            if p["state"] == "open":    # work that isn't on the default branch yet
                own, _ = client.pages(f"{sub}/commits", 100)
        it = b.pull(p, reviews, own)
        items[it.id] = it
        for c in own:
            add_commit(c, f"{p['head']['ref']} (pull request #{p['number']}, not merged)", p["number"])
    for i in issues:
        if "pull_request" not in i:     # GitHub lists pull requests as issues too
            it = b.issue(i)
            items[it.id] = it
    cut = [n for n, more in (("pull requests", more_p), ("commits", more_c), ("issues", more_i)) if more]
    return list(items.values()), cut


class RepositorySource(Source):
    connector, only_one = "github", False

    def __init__(self, repo: RepoSource, world: dict, tagger: Tagger, client: GitHubClient):
        self.s, self.world, self.tagger, self.client = repo, world, tagger, client
        self.account, self.scope = repo.repo, (repo.feature,)

    @property
    def requests(self) -> int:
        return self.client.requests

    def prepare(self, cur) -> None:
        """The repository is a feature, and the config says who may see it."""
        f = next(f for f in self.world["features"] if f["id"] == self.s.feature)
        cur.execute("INSERT INTO sq.features VALUES (%s,%s,%s,NULL) ON CONFLICT (id) DO UPDATE "
                    "SET name = excluded.name, team = excluded.team", (f["id"], f["name"], f["team"]))
        cur.execute("DELETE FROM sq.feature_access WHERE feature = %s", (f["id"],))
        cur.executemany("INSERT INTO sq.feature_access VALUES (%s,%s)",
                        [(p, f["id"]) for p, fs in self.world["access"].items() if f["id"] in fs])

    def read(self, since: datetime | None, known: dict[str, Known]) -> Batch:
        now = datetime.now(timezone.utc).isoformat()
        got, cut = fetch(self.s, self.tagger, self.client)
        items = [Item(g.evidence, now, g.url, {"feature": self.s.feature, "kind": g.kind, "number": g.number, "author": g.author,
                                               "draft": g.draft, "activity": g.activity}) for g in got]
        return Batch(items, set(known) - {i.id for i in items},
                     {k: sum(g.kind == k for g in got) for k in ("commit", "pull_request", "issue")}, cut)


def connected(sources: list[RepoSource] | None = None, client_factory=GitHubClient, url: str | None = None) -> list[RepositorySource]:
    """One Source for each repository in the config. The ones no longer there are removed."""
    sources = load_sources() if sources is None else sources
    store = IndexStore(sources=[])
    world = overlay(store.world, sources)
    tagger = Tagger(world, store.ticket_feature)
    shared.ensure_schema(url)
    shared.forget("github", url, keep=[s.repo for s in sources])
    known, keep = [f["id"] for f in store.world["features"]], [s.feature for s in sources]
    with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM sq.feature_access WHERE NOT (feature = ANY(%s))", (known + keep,))
        cur.execute("DELETE FROM sq.features WHERE NOT (id = ANY(%s))", (known + keep,))
    return [RepositorySource(s, world, tagger, client_factory(s.repo)) for s in sources]


def sync(url: str | None = None, sources: list[RepoSource] | None = None, client_factory=GitHubClient) -> list[dict]:
    report = []
    for s in connected(sources, client_factory, url):
        try:
            report.append(shared.sync(s, url=url))
        finally:
            s.client.close()
    return report
