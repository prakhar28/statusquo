"""The read-only GitHub connector, against a fake GitHub. No test calls the network."""
from __future__ import annotations

import json

import httpx
import pytest

from statusquo import db as sqdb
from statusquo.agent import checks as C
from statusquo.corpus import Tagger
from statusquo.github.client import GitHubClient, GitHubError
from statusquo.github.config import RepoSource, load_sources, overlay
from statusquo.github.sync import fetch
from statusquo.store import IndexStore

SRC = RepoSource("prakhar28/statusquo", "statusquo", "StatusQuo", "platform", ("status quo repo",), {"octo": "arjun"})
BASE = "/repos/prakhar28/statusquo"
needs_db = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")


def commit(sha, at, msg, login="octo", parents=1):
    return {"sha": sha * 40, "author": {"login": login} if login else None, "parents": [{}] * parents,
            "commit": {"message": msg, "author": {"name": "Sam", "email": "sam@secret.example", "date": at},
                       "committer": {"date": at}}}


def pull(n, title, created, state="open", merged=None, body="", closed=None):
    return {"number": n, "title": title, "user": {"login": "octo"}, "state": state, "draft": False, "body": body,
            "created_at": created, "merged_at": merged, "closed_at": merged or closed,
            "head": {"ref": f"b{n}"}, "base": {"ref": "main"}}


def github():
    return {
        BASE: {"default_branch": "main"},
        f"{BASE}/commits": [
            commit("a", "2026-12-20T10:00:00Z", "Add search\n\nLonger text.\n\nCo-Authored-By: Sam <sam@secret.example>"),
            commit("b", "2026-12-20T11:00:00Z", "Merge pull request #1", parents=2),
            commit("c", "2026-12-01T10:00:00Z", "Old work", login=None)],
        f"{BASE}/pulls": [
            pull(1, "Search", "2026-12-19T10:00:00Z", "closed", merged="2026-12-20T11:00:00Z"),
            pull(2, "Slow one", "2026-12-10T10:00:00Z", body="<!-- hidden note -->Ask sam@secret.example"),
            pull(3, "Port the Mobile approvals demo", "2026-12-21T10:00:00Z", body="Uses MOB-103"),
            pull(4, "Dropped", "2026-12-18T10:00:00Z", "closed", closed="2026-12-19T10:00:00Z")],
        f"{BASE}/pulls/2/commits": [commit("d", "2026-12-11T10:00:00Z", "WIP")],
        f"{BASE}/pulls/3/reviews": [{"submitted_at": "2026-12-22T09:00:00Z", "state": "APPROVED", "user": {"login": "rev"}},
                                    {"submitted_at": None, "state": "PENDING", "user": {"login": "rev"}}],
        f"{BASE}/issues": [
            {"number": 2, "pull_request": {}, "title": "Slow one"},
            {"number": 5, "title": "Crash on start", "user": {"login": "someone"}, "state": "open", "labels": [{"name": "bug"}],
             "assignees": [], "created_at": "2026-12-22T10:00:00Z", "closed_at": None, "body": "It crashes."}],
    }


class Fake:
    """Serves github() and records every request."""

    def __init__(self, data=None, status=200, headers=None):
        self.data, self.status, self.headers, self.seen = data or github(), status, headers or {}, []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.seen.append(req)
        if self.status != 200:
            return httpx.Response(self.status, json={}, headers=self.headers)
        page = int(req.url.params.get("page", 1))
        body = self.data.get(req.url.path, [])
        return httpx.Response(200, json=body if isinstance(body, dict) else body[(page - 1) * 100: page * 100])

    def client(self, repo=SRC.repo, token=""):
        return GitHubClient(repo, token, transport=httpx.MockTransport(self))


@pytest.fixture(scope="module")
def store():
    return IndexStore(sources=[SRC])


@pytest.fixture(scope="module")
def items(store):
    got, cut = fetch(SRC, Tagger(store.world, store.ticket_feature), Fake().client())
    assert cut == []
    return {i.id.split("statusquo", 1)[1]: i for i in got}


# ---------------------------------------------------------------- read-only

def test_only_get_requests_for_the_configured_repository(store):
    fake = Fake()
    fetch(SRC, Tagger(store.world, store.ticket_feature), fake.client(token="t0ken"))
    assert {r.method for r in fake.seen} == {"GET"}
    assert all(r.url.host == "api.github.com" and (r.url.path == BASE or r.url.path.startswith(BASE + "/")) for r in fake.seen)
    assert all(r.headers["authorization"] == "Bearer t0ken" for r in fake.seen)


@pytest.mark.parametrize("sub", ["/../other", "/contents/.env", "/pulls/1/merge", "/issues/1/comments", "?x"])
def test_the_client_refuses_any_other_path(sub):
    fake = Fake()
    with pytest.raises(ValueError):
        fake.client().get(sub)
    assert not fake.seen


def test_errors_say_what_to_do_and_never_show_the_token():
    for status, headers, want in ((403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1798064924"}, "rate limit"),
                                  (404, {}, "not found"), (301, {"location": "https://evil.example"}, "renamed"),
                                  (401, {}, "token was rejected")):
        fake = Fake(status=status, headers=headers)
        with pytest.raises(GitHubError, match=want) as e:
            fake.client(token="t0ken").get()
        assert "t0ken" not in str(e.value) and len(fake.seen) == 1


def test_paging_stops_at_the_cap_and_says_so():
    fake = Fake({f"{BASE}/commits": [{"n": i} for i in range(250)]})
    assert [len(x) if isinstance(x, list) else x for x in fake.client().pages("/commits", 500)] == [250, False]
    assert [len(x) if isinstance(x, list) else x for x in fake.client().pages("/commits", 150)] == [150, True]


# ---------------------------------------------------------------- tagging

def test_items_are_tagged_and_cleaned(items):
    assert set(items) == {"@aaaaaaaaaa", "@cccccccccc", "@dddddddddd", "#1", "#2", "#3", "#4", "#5"}   # no merge commit
    assert all("statusquo" in i.evidence.scope for i in items.values())
    assert items["#3"].evidence.scope == {"statusquo", "mobile-approvals"}   # names another feature: needs both
    text = json.dumps([i.evidence.to_dict() for i in items.values()])
    assert "@secret.example" not in text and "Co-Authored-By" not in text and "hidden note" not in text
    assert items["@cccccccccc"].author == "Sam"                              # no linked account
    assert items["@aaaaaaaaaa"].evidence.people == {"arjun"}                 # login mapped to a person
    assert items["#5"].id.startswith("github:issue:") and "Reviews: none" in items["#2"].evidence.text


def test_who_may_see_a_connected_repository(store):
    see = {p for p, fs in store.world["access"].items() if "statusquo" in fs}
    assert see == {"elena", "marcus", "aisha", "arjun", "sofia", "liam", "hana"}
    assert "statusquo" not in str(IndexStore(sources=[]).world["access"])


def test_config_is_validated(tmp_path):
    world = IndexStore(sources=[]).world
    assert load_sources()[0].repo == "prakhar28/statusquo"
    p = tmp_path / "c.json"
    for bad in ({"repo": "a/b/c"}, {"repo": "a/.."}, {"feature": "Bad Id"}):
        p.write_text(json.dumps({"github": [{"repo": "a/b", "feature": "f", "name": "F", "team": "platform", **bad}]}))
        with pytest.raises(ValueError):
            load_sources(p)
    for s in (RepoSource("a/b", "sso-scim", "X", "platform"), RepoSource("a/b", "f", "X", "nope"),
              RepoSource("a/b", "f", "X", "platform", people={"x": "mallory"})):
        with pytest.raises(ValueError):
            overlay(world, [s])


# ---------------------------------------------------------------- the check

def _check(items, as_of, released=None):
    from datetime import date
    rows = [{"id": i.id, "kind": i.kind, "number": i.number, "author": i.author, "draft": i.draft, "url": i.url,
             "activity": i.activity, "title": i.evidence.title} for i in items.values()]
    return C.github_activity("statusquo", SRC.repo, {"synced_at": "x", "error": None, "cut_short": [], "items": rows},
                             {r["id"] for r in rows} if released is None else released, date.fromisoformat(as_of))


def test_activity_check(items):
    g = _check(items, "2026-12-23")
    assert [(p["number"], p["idle_working_days"], p["stale"], p["reviews"]) for p in g["open_pull_requests"]] == [
        (2, 8, True, 0), (3, 1, False, 1)]
    assert [p["number"] for p in g["merged_last_7_days"]] == [1]
    assert g["commits_last_7_days"] == 1 and [i["number"] for i in g["open_issues"]] == [5]
    assert g["last_activity"] == "2026-12-22"


def test_activity_check_looks_back_in_time_and_only_at_released_items(items):
    g = _check(items, "2026-12-19")
    assert [p["number"] for p in g["open_pull_requests"]] == [2, 1] and not g["merged_last_7_days"]
    g = _check(items, "2026-12-23", released={items["#2"].id})
    assert [p["number"] for p in g["open_pull_requests"]] == [2] and g["citations"] == [items["#2"].id]


# ---------------------------------------------------------------- Postgres and the API

@pytest.fixture(scope="module")
def synced():
    from statusquo.github.sync import sync
    from statusquo.loader import load, needs_load
    if needs_load():
        load()
    fake = Fake()
    rep = sync(sources=[SRC], client_factory=fake.client)
    assert rep[0]["ok"], rep
    yield rep
    sync(sources=[], client_factory=fake.client)


@pytest.fixture()
def r(synced, monkeypatch):
    monkeypatch.setenv("STATUSQUO_GITHUB", "1")
    from statusquo.db_retrieval import DbRetriever
    x = DbRetriever()
    yield x
    x.conn.close()


@needs_db
def test_rls_alone_limits_github_rows(r):
    want = {"elena": 8, "marcus": 7, "omar": 0, "zoe": 0, "mallory": 0}   # #3 also needs Mobile approvals
    for person, n in want.items():
        with sqdb.viewer_session(r.conn, person) as cur:
            cur.execute("SELECT count(*) FROM conn.items WHERE connector = 'github'")
            assert cur.fetchone()[0] == n, person
            cur.execute("SELECT count(*) FROM conn.items WHERE id LIKE '%%prakhar28/statusquo%%'")
            assert cur.fetchone()[0] == n, person
            cur.execute("SELECT count(*) FROM conn.sync WHERE connector = 'github'")
            assert cur.fetchone()[0] == (n > 0), person
    with r.conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM conn.items WHERE connector = 'github'")
        assert cur.fetchone()[0] == 0


@needs_db
def test_the_agent_answers_from_github_only_when_the_repo_is_named(r):
    from statusquo.agent.graph import StatusAgent
    agent = StatusAgent(r)
    q = "What's the status of the StatusQuo repo?"
    s = agent.ask("elena", q, "2026-12-23")
    assert s["wanted"] == ["statusquo"] and [p["number"] for p in s["checks"]["github"][0]["open_pull_requests"]] == [2, 3]
    assert s["verify"]["dropped_citations"] == 0 and s["answer"]["features"][0]["verdict"] == "unknown"
    s = agent.ask("marcus", q, "2026-12-23")
    assert "Mobile approvals" not in json.dumps([s["answer"], s["checks"]]) and "#3" not in json.dumps(s["checks"])
    n = r.queries
    s = agent.ask("omar", q)
    assert s["refused"] and r.queries == n
    for broad in ("What's blocking the Platform team right now?", "What's going on?"):
        s = agent.ask("elena", broad)
        assert "statusquo" not in s["wanted"] and "github" not in s["checks"] and s["as_of"] == "2026-10-30"


@needs_db
def test_the_model_gets_github_rules_and_only_permitted_items(r):
    from statusquo.agent.graph import StatusAgent
    from statusquo.agent.llm import GITHUB_INSTRUCTIONS

    class Capture:
        name = "capture"

        def answer(self, prompt, artifact):
            self.prompt = prompt
            return {"summary": "", "features": [], "blockers": [], "stale_tickets": [], "dates": [], "contradictions": []}

    cap = Capture()
    StatusAgent(r, cap).ask("marcus", "What's the status of the StatusQuo repo?", "2026-12-23")
    assert GITHUB_INSTRUCTIONS in cap.prompt and "Slow one" in cap.prompt
    assert "Port the Mobile" not in cap.prompt and "MOB-103" not in cap.prompt
    StatusAgent(r, cap).ask("marcus", "Is SSO + SCIM on track?")
    assert GITHUB_INSTRUCTIONS not in cap.prompt


@needs_db
def test_a_failed_sync_keeps_the_last_copy(r):
    from statusquo.github.sync import sync
    rep = sync(sources=[SRC], client_factory=Fake(status=404).client)
    assert not rep[0]["ok"]
    from statusquo.access import Viewer
    g = r.github(Viewer.of(r.store, "elena"), {"statusquo"})["statusquo"]
    assert len(g["items"]) == 8 and "404" in g["error"] and g["synced_at"]
    sync(sources=[SRC], client_factory=Fake().client)
    assert r.github(Viewer.of(r.store, "elena"), {"statusquo"})["statusquo"]["error"] is None


@needs_db
def test_api_returns_links_and_refuses_outsiders(synced, monkeypatch):
    monkeypatch.setenv("STATUSQUO_GITHUB", "1")
    from test_api import H, client
    q = {"question": "What's the status of the StatusQuo repo?"}
    with client() as c:
        d = c.post("/api/ask", headers=H("elena"), json={**q, "as_of": "2026-12-23"}).json()
        pr = d["sources"]["github:pr:prakhar28/statusquo#2"]
        assert pr["url"] == "https://github.com/prakhar28/statusquo/pull/2"
        assert d["github"][0]["synced_at"] and d["as_of"] == "2026-12-23"
        assert c.post("/api/ask", headers=H("elena"), json=q).json()["as_of"] == c.get("/api/config").json()["as_of"]["max"]
        d = c.post("/api/ask", headers=H("omar"), json=q).json()
        assert d["refused"] and d["github"] == [] and d["sources"] == {} and d["audit"]["db_queries"] == 0
        assert c.post("/api/ask", headers=H("elena"), json={**q, "as_of": "2099-01-01"}).status_code == 422
