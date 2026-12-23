"""Copy the connected repositories into Postgres. The indexing step: no user, no model.

    python -m statusquo github sync                 once
    python -m statusquo github sync --every 1800    keep going (the github-sync service)

Everything is fetched before the database is touched, then a repository's rows are replaced
in one transaction, so a failed sync leaves the last good copy in place and records why.
Runs as the owner role, like the loader. Repositories removed from the config are removed
from the database too.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..corpus import Tagger
from ..db import OWNER_URL, connect
from ..store import IndexStore
from .client import GitHubClient, GitHubError
from .config import RepoSource, load_sources, overlay
from .items import Builder, GitHubItem

SCHEMA = Path(__file__).resolve().parents[2] / "db" / "github_schema.sql"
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


def apply_config(cur, world: dict, sources: list[RepoSource]) -> None:
    """Schema, features and access for exactly the configured repositories."""
    cur.execute(SCHEMA.read_text())
    keep = [s.feature for s in sources]
    repos = [s.repo for s in sources]
    cur.execute("SELECT feature FROM sq.github_sync WHERE NOT (feature = ANY(%s))", (keep,))
    gone = [r[0] for r in cur.fetchall()]
    cur.execute("DELETE FROM sq.evidence WHERE id IN (SELECT id FROM sq.github_items WHERE NOT (repo = ANY(%s)))", (repos,))
    cur.execute("DELETE FROM sq.github_sync WHERE NOT (repo = ANY(%s))", (repos,))
    cur.execute("DELETE FROM sq.feature_access WHERE feature = ANY(%s)", (gone + keep,))
    cur.execute("DELETE FROM sq.features WHERE id = ANY(%s)", (gone,))
    feats = {f["id"]: f for f in world["features"]}
    for s in sources:
        f = feats[s.feature]
        cur.execute("INSERT INTO sq.features VALUES (%s,%s,%s,NULL) ON CONFLICT (id) DO UPDATE "
                    "SET name = excluded.name, team = excluded.team", (f["id"], f["name"], f["team"]))
        cur.executemany("INSERT INTO sq.feature_access VALUES (%s,%s)",
                        [(p, s.feature) for p, fs in world["access"].items() if s.feature in fs])
        cur.execute("INSERT INTO sq.github_sync (repo, feature) VALUES (%s,%s) ON CONFLICT (repo) DO UPDATE "
                    "SET feature = excluded.feature", (s.repo, s.feature))


def store_items(cur, source: RepoSource, items: list[GitHubItem], cut: list[str]) -> dict:
    cur.execute("DELETE FROM sq.evidence WHERE id IN (SELECT id FROM sq.github_items WHERE repo = %s)", (source.repo,))
    evs = [i.evidence for i in items]
    cur.executemany(
        "INSERT INTO sq.evidence (id, source, kind, at, at_raw, day, scope, people, title, text) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [(e.id, e.source, e.kind, e.at, e.at, e.at[:10], sorted(e.scope), sorted(e.people), e.title, e.text) for e in evs])
    cur.executemany(
        "INSERT INTO sq.github_items (id, repo, feature, kind, number, author, draft, url, scope, activity) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        [(i.id, source.repo, source.feature, i.kind, i.number, i.author, i.draft, i.url, sorted(i.evidence.scope),
          json.dumps(i.activity)) for i in items])
    counts = {k: sum(i.kind == k for i in items) for k in ("commit", "pull_request", "issue")}
    cur.execute("UPDATE sq.github_sync SET synced_at = now(), counts = %s, cut_short = %s, error = NULL, error_at = NULL "
                "WHERE repo = %s", (json.dumps(counts), cut, source.repo))
    return counts


def sync(url: str | None = None, sources: list[RepoSource] | None = None, client_factory=GitHubClient) -> list[dict]:
    sources = load_sources() if sources is None else sources
    store = IndexStore(sources=[])
    world = overlay(store.world, sources)
    tagger = Tagger(world, store.ticket_feature)
    with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo github sync'))")
        apply_config(cur, world, sources)
    report = []
    for s in sources:
        client = client_factory(s.repo)
        row = {"repo": s.repo, "ok": True}
        try:
            items, cut = fetch(s, tagger, client)
            with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('statusquo github sync'))")
                row.update(store_items(cur, s, items, cut), cut_short=cut)
        except GitHubError as e:
            row.update(ok=False, error=str(e))
            with connect(url or OWNER_URL) as conn, conn.cursor() as cur:
                cur.execute("UPDATE sq.github_sync SET error = %s, error_at = now() WHERE repo = %s", (str(e), s.repo))
        finally:
            client.close()
        row["requests"] = client.requests
        report.append(row)
    return report


def main_sync(every: int | None = None) -> int:
    while True:
        try:
            rep = sync()
            print(json.dumps(rep), flush=True)
            ok = all(r["ok"] for r in rep)
        except Exception as e:          # e.g. the database is being reloaded: try again next time
            if not every:
                raise
            print(json.dumps({"ok": False, "error": f"{type(e).__name__}: {e}"}), flush=True)
            ok = False
        if not every:
            return 0 if ok else 1
        time.sleep(every)
