"""The real Jira connection, against tests/fake_jira.py. No test calls the network."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

import httpx
import pytest

from fake_jira import SITE, FakeJira
from statusquo import db as sqdb
from statusquo.corpus import Tagger
from statusquo.jira import adf
from statusquo.jira.client import DELIVER, READ, SETUP, JiraError, Uncertain
from statusquo.jira.config import ConfigError, load_source, save_secret, site
from statusquo.jira.fill import Fill, shift_for
from statusquo.jira.items import Builder, normal_status, utc
from statusquo.store import IndexStore

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")
STORE = IndexStore()
WORLD, ACCESS = STORE.world, {p: set(fs) for p, fs in STORE.world["access"].items()}
SRC = load_source(WORLD)
STORY = {i["key"]: i for i in json.loads((STORE.dir.parent / "artifacts" / "jira.json").read_text())["issues"]}
TODAY = date(2026, 12, 27)


def filled(today: date = TODAY, **kw) -> FakeJira:
    f = FakeJira(**kw)
    f.report = Fill(f.client(SETUP, "admin-token", "me@example.com"), SRC, WORLD, today, say=lambda *_: None).apply()
    f.seen.clear()
    return f


# ---------------------------------------------------------------- client

def test_each_client_can_send_only_what_its_job_needs():
    f = FakeJira()
    for allow, bad in ((READ, ("POST", "/issue")), (DELIVER, ("DELETE", "/issue/MOB-1")), (DELIVER, ("POST", "/project")),
                       (DELIVER, ("POST", "/issue/MOB-1/transitions")), (READ, ("GET", "/issue/../../user")),
                       (SETUP, ("DELETE", "/project/MOB"))):
        with pytest.raises(ValueError):
            f.client(allow).call(*bad)
    assert not f.seen


def test_rate_limits_are_waited_out_and_a_long_one_is_handed_back():
    f = FakeJira()
    slow = httpx.Response(429, headers={"retry-after": "7"}, json={})
    f.faults = [("GET", "/field", slow), ("GET", "/field", slow)]
    c = f.client(READ)
    assert c.call("GET", "/field") and len(f.waits) == 2 and all(7 <= w <= 9.2 for w in f.waits)
    f.faults = [("GET", "/field", httpx.Response(429, headers={"retry-after": "900"}, json={}))]
    with pytest.raises(JiraError) as e:
        c.call("GET", "/field")
    assert e.value.retry_after == 900 and e.value.temporary and len(f.waits) == 2


def test_a_write_with_no_answer_is_uncertain_and_not_repeated():
    f = filled()
    c = f.client(DELIVER)
    f.faults = [("POST", "/issueLink", "drop-after")]
    with pytest.raises(Uncertain):
        c.call("POST", "/issueLink", body={"inwardIssue": {"key": "MOB-103"}, "outwardIssue": {"key": "MOB-104"}})
    assert f.seen.count(("POST", "/issueLink")) == 1
    f.faults = [("GET", "/field", "drop")]
    assert c.call("GET", "/field")                       # a read is simply repeated


def test_a_rejected_token_never_appears_in_the_error():
    with pytest.raises(JiraError, match="token was rejected") as e:
        FakeJira().client(READ, token="s3cret").call("GET", "/field")
    assert "s3cret" not in str(e.value) and not e.value.temporary


def test_settings(monkeypatch, tmp_path):
    for bad in ("", "http://x.atlassian.net", "https://x.atlassian.net.evil.com", "https://evil.com/x.atlassian.net"):
        monkeypatch.setenv("STATUSQUO_JIRA_SITE", bad)
        with pytest.raises(ConfigError):
            site()
    p = tmp_path / "d" / "token"
    save_secret(p, "one")
    save_secret(p, "two")
    assert p.read_text() == "two" and p.stat().st_mode & 0o777 == 0o600 and p.parent.stat().st_mode & 0o777 == 0o700
    committed = (STORE.dir.parents[1] / "config" / "connectors.json").read_text()
    assert "atlassian" not in committed


# ---------------------------------------------------------------- reading a ticket

def test_rich_text_round_trip():
    t = "First line\nsecond\n\nNext *not bold* @all"
    assert adf.to_text(adf.from_text(t)).split() == t.split()
    doc = {"type": "doc", "content": [
        {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": x}]}]} for x in "ab"]},
        {"type": "paragraph", "content": [{"type": "mention", "attrs": {"text": "@Jae"}}, {"type": "inlineCard", "attrs": {"url": "https://x.y"}}]}]}
    assert adf.to_text(doc) == "a\nb\n@Jaehttps://x.y" and adf.to_text(None) == ""


@pytest.mark.parametrize("name,cat,want", [("Backlog", "new", "To Do"), ("IN PROGRESS", "indeterminate", "In Progress"),
                                           ("Code review", "indeterminate", "In Review"), ("Shipped", "done", "Done"), ("Odd", None, "To Do")])
def test_any_board_maps_to_four_statuses(name, cat, want):
    assert normal_status({"name": name, "statusCategory": {"key": cat}}) == want


def _ticket(**fields):
    b = Builder(SRC, WORLD, Tagger(WORLD, STORE.ticket_feature), SITE, {"Owner": "cf1", "Estimate (days)": "cf2"}, {})
    f = {"summary": "Tidy up", "status": {"id": "1", "name": "To Do"}, "issuetype": {"name": "Task"}, "created": "2026-12-27T09:00:00.000-0500",
         "updated": "2026-12-27T09:00:00.000-0500", **fields}
    return b.ticket({"id": 1, "key": "MOB-300", "fields": f}, [], [])


def test_access_tags():
    assert _ticket(labels=["mobile-approvals"]).scope == {"mobile-approvals"}
    assert _ticket().scope == {"mobile-approvals", "offline-mode"}                       # says nothing: the whole team's features
    assert _ticket(labels=["offline-mode"], description=adf.from_text("needs Stripe Tax")).scope == {"offline-mode", "self-serve-checkout"}
    assert _ticket(labels=["usage-billing"]).scope == {"usage-billing"}
    assert _ticket(labels=["made-up", "statusquo-R-abc-1"]).scope == {"mobile-approvals", "offline-mode"}


def test_owner_field_wins_over_the_jira_account_and_times_are_utc():
    t = _ticket(cf1="Jae Park", cf2=2.5, assignee={"displayName": "Omar Haddad"}, description=adf.from_text("mail me@x.example"))
    assert (t.assignee, t.estimate_days, t.created) == ("jae", 2.5, "2026-12-27T14:00:00Z") and "x.example" not in t.evidence.text
    assert _ticket(assignee={"displayName": "Omar Haddad"}).assignee == "omar"
    assert _ticket(assignee={"displayName": "Someone Else"}).assignee == "Someone Else"


# ---------------------------------------------------------------- the fill script

def test_dates_shift_by_whole_weeks():
    assert shift_for(TODAY) == timedelta(days=56) and shift_for(date(2026, 1, 1)) == timedelta(0)


def test_fill_makes_the_story_with_its_own_keys():
    f = filled()
    assert f.report["problems"] == [] and f.report["notes"] == [] and f.report["created"] == 59 == len(f.issues)
    assert {i["key"] for i in f.issues.values()} == set(STORY)
    f.admin = True
    owner = next(k for k, v in f.fields.items() if v == "Owner")
    assert f.find("MOB-103")["fields"][owner] == "Jae Park"
    assert f.find("PLAT-101")["fields"]["duedate"] == "2027-01-08"      # Nov 13 + 8 weeks
    assert f.blocks == [("BILL-124", "BILL-114")]
    # again: nothing to do, nothing done
    n = len(f.issues)
    r = Fill(f.client(SETUP, "admin-token", "me@example.com"), SRC, WORLD, TODAY + timedelta(days=30), say=lambda *_: None).apply()
    assert (r["created"], r["moved"], r["shift_days"], r["problems"], len(f.issues)) == (0, 0, 56, [], n)
    assert not [s for s in f.seen if s[0] == "DELETE" or s == ("POST", "/issue")]


@pytest.mark.parametrize("broken", [("POST", "/issue/bulk"), ("POST", "/issue"), ("DELETE", "/issue/PLAT-50"), ("POST", "/issue/MOB-103/transitions")])
def test_fill_finishes_after_being_cut_off(broken):
    f = FakeJira()
    f.faults = [(*broken, "drop-after")]

    def go():
        return Fill(f.client(SETUP, "admin-token", "me@example.com"), SRC, WORLD, TODAY, say=lambda *_: None).apply()
    with pytest.raises(Uncertain):
        go()
    r = go()
    assert r["problems"] == [] and {i["key"] for i in f.issues.values()} == set(STORY)


def test_fill_leaves_other_peoples_projects_alone():
    f = FakeJira()
    f.projects["MOB"] = {"description": "Our real mobile work", "n": 4}
    f.screens["MOB"] = set()
    fill = Fill(f.client(SETUP, "admin-token", "me@example.com"), SRC, WORLD, TODAY, say=lambda *_: None)
    for act in (fill.plan, fill.apply):
        with pytest.raises(JiraError, match="didn't make"):
            act()
    assert {m for m, _ in f.seen} == {"GET"}
    with pytest.raises(JiraError, match="administrator"):
        Fill(f.client(SETUP), SRC, WORLD, TODAY).plan()


def test_the_plan_changes_nothing():
    f = FakeJira()
    lines = Fill(f.client(SETUP, "admin-token", "me@example.com"), SRC, WORLD, TODAY).plan()
    assert "create 19 tickets in MOB: MOB-101 to MOB-119" in lines and {m for m, _ in f.seen} == {"GET"}


def test_a_board_without_in_review_says_so():
    f = filled(review=False)
    assert len(f.report["notes"]) == 4 and f.report["problems"] == []


# ---------------------------------------------------------------- sync, in Postgres

def connection(f: FakeJira):
    from statusquo.jira.sync import Connection
    return Connection(f.client(DELIVER), SRC)


@pytest.fixture(scope="module")
def _loaded():
    """The sample work as it is loaded next to a real Jira: moved by the same weeks as the tickets."""
    from statusquo.loader import load
    load(shift=shift_for(TODAY))
    yield
    load()


@pytest.fixture()
def jira(_loaded, monkeypatch):
    """A filled site, read once, with the app switched to it."""
    from statusquo.jira.sync import forget, sync
    from statusquo.loader import reset_tickets
    monkeypatch.setenv("STATUSQUO_JIRA", "1")
    reset_tickets()
    forget()
    f = filled()
    f.conn = connection(f)
    f.sync = lambda full=True: sync(f.conn, full)
    f.first = f.sync()
    yield f
    reset_tickets()
    forget()


def rows(sql: str, *args):
    with sqdb.connect(sqdb.OWNER_URL) as c, c.cursor() as cur:
        cur.execute(sql, args)
        return cur.fetchall()


def seen_by(person: str, table: str = "issues") -> set[str]:
    with sqdb.connect(sqdb.APP_URL, autocommit=True) as c, sqdb.viewer_session(c, person) as cur:
        cur.execute(f"SELECT {'key' if table == 'issues' else 'draft_id'}, scope FROM jira.{table}")
        got = cur.fetchall()
    assert all(set(s) <= ACCESS.get(person, set()) for _, s in got)
    return {k for k, _ in got}


@needs_db
def test_first_sync_reads_everything_and_row_security_limits_it(jira):
    assert jira.first["ok"] and jira.first["full"] and jira.first["tickets"] == 59
    assert {m for m, p in jira.seen if p not in ("/search/jql", "/changelog/bulkfetch")} == {"GET"}
    assert seen_by("elena") == set(STORY)
    assert seen_by("omar") == {k for k in STORY if k.startswith("MOB")}
    assert seen_by("mallory") == set()
    want = {k: (i["status"], i["assignee"], i["labels"]) for k, i in STORY.items()}
    assert {k: (s, a, sc) for k, s, a, sc in rows("SELECT key, status, assignee, scope FROM jira.issues")} == want
    with sqdb.connect(sqdb.APP_URL, autocommit=True) as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM jira.issues")
        assert cur.fetchone()[0] == 0                                   # no viewer: nothing


@needs_db
def test_changes_arrive_and_a_new_label_moves_access(jira):
    jira.move("MOB-105", "Done", by="Jae Park")
    jira.comment("MOB-104", "Billing needs usage-based billing first")
    jira.seen.clear()
    r = jira.sync(full=False)
    assert r["ok"] and not r["full"]
    act = rows("SELECT activity, status FROM jira.issues WHERE key = 'MOB-105'")[0]
    assert act[1] == "Done" and act[0][-1]["by"] == "jae" and act[0][-1]["what"].endswith("-> Done")
    assert "MOB-104" not in seen_by("omar") and "MOB-104" in seen_by("elena")
    assert ("GET", "/field") not in jira.seen


@needs_db
def test_deleted_tickets_go_and_fresh_ones_stay(jira):
    jira.admin = True
    gone, late = jira.find("MOB-110"), jira.find("MOB-111")
    jira.issues.pop(gone["id"])
    jira.lag.add(late["id"])                      # exists, but search doesn't list it yet
    assert jira.sync()["removed"] == 0            # both were read a moment ago: too soon to tell
    rows_ = lambda: {k for (k,) in rows("SELECT key FROM jira.issues")}  # noqa: E731
    assert {"MOB-110", "MOB-111"} <= rows_()
    jira.lag.clear()
    with sqdb.connect(sqdb.OWNER_URL) as c:
        c.execute("UPDATE conn.items SET read_at = now() - interval '1 hour'")
    assert jira.sync()["removed"] == 1
    assert "MOB-110" not in rows_() and "MOB-111" in rows_()


@needs_db
@pytest.mark.parametrize("how", ["hidden", "token", "empty"])
def test_a_failed_read_keeps_the_last_copy_and_says_why(jira, how):
    if how == "hidden":
        jira.hidden.add("MOB")
    elif how == "token":
        jira.tokens.clear()
    else:
        jira.lag = set(jira.issues)
    r = jira.sync()
    assert not r["ok"] and rows("SELECT count(*) FROM jira.issues") == [(59,)]
    err, at = rows("SELECT error, synced_at FROM conn.sync WHERE connector = 'jira'")[0]
    assert err == r["error"] and at


@pytest.mark.parametrize("at", [1798434309123, 1798434309, "2026-12-28T00:05:09.123-0500"])
def test_every_way_jira_writes_a_time(at):
    assert utc(at) == "2026-12-28T05:05:09Z"


@needs_db
def test_an_answer_in_an_unknown_shape_is_recorded_and_keeps_the_last_copy(jira, monkeypatch):
    monkeypatch.setattr(jira.conn.client, "changelogs", lambda ids, _: {i: [{"created": None, "items": [{}]}] for i in ids})
    r = jira.sync()
    assert not r["ok"] and "couldn't be read (TypeError)" in r["error"]
    assert rows("SELECT error FROM conn.sync WHERE connector = 'jira'") == [(r["error"],)] and rows("SELECT count(*) FROM jira.issues") == [(59,)]


def test_the_fill_joins_the_administrators_it_needs_to_delete_placeholders():
    f = filled()
    assert all(p["admins"] == {"admin"} for p in f.projects.values()) and not [i for i in f.issues.values() if i["key"].endswith("-1")]


@needs_db
def test_an_older_copy_never_replaces_a_newer_one(jira):
    from statusquo.jira.sync import store_tickets
    jira.admin = True
    old = jira.conn.fetch_one("MOB-105")
    jira.move("MOB-105", "Done")
    jira.sync(full=False)
    with sqdb.connect(sqdb.OWNER_URL) as c, c.cursor() as cur:
        store_tickets(cur, [old], jira.conn)
    assert rows("SELECT status FROM jira.issues WHERE key = 'MOB-105'") == [("Done",)]


@needs_db
def test_another_site_is_refused_until_the_copy_is_dropped(jira):
    from statusquo.jira.sync import forget
    jira.conn.client.site = "https://other.atlassian.net"
    r = jira.sync()
    assert not r["ok"] and "jira forget" in r["error"]
    forget()
    assert jira.sync()["ok"]


# ---------------------------------------------------------------- approving

def api():
    from test_api import client
    return client()


def H(p):
    return {"authorization": f"Bearer tok:{p}"}


def draft(c) -> dict:
    return c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"), json={}).json()["drafts"][0]


def state_of(c, d, who="omar") -> dict:
    return next(x for x in c.get("/api/drafts", headers=H(who)).json()["drafts"] if x["id"] == d["id"])


def due_now():
    with sqdb.connect(sqdb.OWNER_URL) as c:
        c.execute("UPDATE jira.outbox SET next_at = now(), sending_at = sending_at - interval '1 hour'")


def from_draft(f, d) -> list[dict]:
    return [i for i in f.issues.values() if f"statusquo-{d['id']}" in i["fields"].get("labels", [])]


@needs_db
def test_an_approval_becomes_a_real_ticket(jira):
    from statusquo.jira.deliver import deliver_due
    with api() as c:
        d = draft(c)
        jira.seen.clear()
        r = c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"),
                   json={"summary": "Replace the revoked APNs key", "assignee": "jae", "estimate_days": 2, "due_date": "2027-01-05"})
        assert r.status_code == 200 and r.json()["issue"] is None and r.json()["draft"]["jira"]["state"] == "pending"
        assert not jira.seen                                    # the API itself never talks to Jira
        assert deliver_due(jira.conn)[0]["key"] == "MOB-120" and deliver_due(jira.conn) == []
        x = state_of(c, d)
        assert x["issue_key"] == "MOB-120" and x["jira"] == {"state": "created", "error": None, "warning": None,
                                                             "url": f"{SITE}/browse/MOB-120"}
        i = from_draft(jira, d)[0]
        text = adf.to_text(i["fields"]["description"])
        named = {jira.fields[k]: v for k, v in i["fields"].items()}
        assert (named["Owner"], named["Estimate (days)"], named["Due date"]) == ("Jae Park", 2, "2027-01-05")
        assert "Approved in StatusQuo by Omar Haddad." in text and "From meeting M-standup-mobile-d06" in text
        assert ("MOB-120", "MOB-103") in jira.blocks
        # visible at once, to the right people, without waiting for a sync
        got = c.get("/api/jira?origin=statusquo", headers=H("omar")).json()
        assert [(q["key"], q["assignee"], q["origin"], q["links"]) for q in got["issues"]] == [
            ("MOB-120", "jae", "statusquo", [{"type": "blocks", "key": "MOB-103"}])] and got["sync"]["synced_at"]
        assert c.get("/api/jira?origin=statusquo", headers=H("grace")).json()["issues"] == []
        assert "MOB-120" not in seen_by("grace") and seen_by("grace", "outbox") == set() and seen_by("omar", "outbox") == {d["id"]}
        assert c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={}).status_code == 409
        # and the status chat knows the blocker is tracked
        a = c.post("/api/ask", headers=H("omar"), json={"question": "What's blocking Mobile approvals?", "model": False}).json()
        apns = next(b for b in a["answer"]["blockers"] if "apns" in json.dumps(b).lower())
        assert apns["tracked_in_jira"] and apns["ticket"] == "MOB-120" and a["jira"]["synced_at"]
        assert a["sources"]["jira:MOB-120"]["url"] == f"{SITE}/browse/MOB-120"


@needs_db
@pytest.mark.parametrize("fault,made", [("drop", 0), ("drop-after", 1), (httpx.Response(503, json={}), 0)])
def test_a_lost_answer_never_makes_two_tickets(jira, fault, made):
    from statusquo.jira.deliver import deliver_due
    with api() as c:
        d = draft(c)
        c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={})
        jira.faults = [("POST", "/issue", fault)]
        assert deliver_due(jira.conn)[0]["state"] == "pending" and len(from_draft(jira, d)) == made
        assert deliver_due(jira.conn) == []                     # waits before it looks again
        assert "error" in state_of(c, d)["jira"]
        due_now()
        r = deliver_due(jira.conn)[0]
        assert r["state"] == "created" and r["found"] == bool(made) and len(from_draft(jira, d)) == 1
        assert state_of(c, d)["issue_key"] == "MOB-120"


@needs_db
def test_a_worker_that_died_halfway_is_picked_up(jira):
    from statusquo.jira import deliver as D
    with api() as c:
        d = draft(c)
        c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={})
        _, p, _, by = D._claim(sqdb.OWNER_URL)                 # took the row, created the ticket, then died
        jira.conn.client.call("POST", "/issue", body={"fields": D.fields_for(jira.conn, p, f"statusquo-{d['id']}", by)}) \
            if jira.conn.builder else None
        assert D.deliver_due(jira.conn) == []                  # might still be running
        assert state_of(c, d)["jira"]["state"] == "pending"
        due_now()
        assert D.deliver_due(jira.conn)[0]["found"] and len(from_draft(jira, d)) == 1


@needs_db
def test_a_refusal_waits_for_a_person_and_can_be_retried(jira):
    from statusquo.jira.deliver import deliver_due
    with api() as c:
        d = draft(c)
        u = f"/api/drafts/{d['id']}"
        c.post(f"{u}/approve", headers=H("omar"), json={})
        assert c.post(f"{u}/retry", headers=H("omar")).status_code == 409
        jira.faults = [("POST", "/issue", httpx.Response(400, json={"errors": {"priority": "Priority is required."}}))]
        assert deliver_due(jira.conn)[0]["state"] == "failed"
        x = state_of(c, d)["jira"]
        assert x["state"] == "failed" and "Priority is required" in x["error"]
        due_now()
        assert deliver_due(jira.conn) == []
        assert c.post(f"{u}/retry", headers=H("grace")).status_code == 404
        assert c.post(f"{u}/retry", headers=H("omar")).json()["draft"]["jira"]["state"] == "pending"
        assert deliver_due(jira.conn)[0]["state"] == "created" and len(from_draft(jira, d)) == 1


@needs_db
def test_an_expired_token_holds_approvals_until_it_is_replaced(jira):
    from statusquo.jira.deliver import deliver_due
    with api() as c:
        d = draft(c)
        c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={})
        jira.tokens.clear()
        assert deliver_due(jira.conn)[0]["state"] == "pending" and "expired" in state_of(c, d)["jira"]["error"]
        jira.tokens.add("app-token")
        due_now()
        assert deliver_due(jira.conn)[0]["state"] == "created"


@needs_db
def test_missing_fields_go_into_the_description_and_a_failed_link_is_reported(jira):
    from statusquo.jira.deliver import deliver_due
    with api() as c:
        d = draft(c)
        c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={"assignee": "jae", "estimate_days": 2})
        jira.screens["MOB"] = {f for f in jira.screens["MOB"] if not f.startswith("customfield")}
        jira.faults = [("POST", "/issueLink", httpx.Response(403, json={}))]
        r = deliver_due(jira.conn)[0]
        assert r["state"] == "created" and "MOB-103" in r["warnings"][0]
        assert "Owner: Jae Park\nEstimate: 2.0d" in adf.to_text(from_draft(jira, d)[0]["fields"]["description"])
        assert "MOB-103" in state_of(c, d)["jira"]["warning"]
        assert rows("SELECT estimate_days::float FROM jira.issues WHERE key = 'MOB-120'") == [(2.0,)]


@needs_db
def test_the_app_role_cant_forge_or_alter_deliveries(jira):
    import psycopg
    with api() as c:
        d = draft(c)
        c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={})
    ins = "INSERT INTO jira.outbox (draft_id, scope, payload, approved_by) VALUES ('x', %s, '{}', %s)"
    conn = sqdb.connect(sqdb.APP_URL, autocommit=True)
    for sql, args in ((ins, (["usage-billing"], "omar")), (ins, (["mobile-approvals"], "elena")),
                      ("UPDATE jira.outbox SET payload = '{}'", ()), ("UPDATE jira.outbox SET issue_key = 'MOB-1'", ()),
                      ("INSERT INTO jira.issues (issue_id) VALUES ('1')", ()), ("DELETE FROM jira.outbox", ()),
                      ("UPDATE conn.sync SET error = 'x'", ())):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), sqdb.viewer_session(conn, "omar") as cur:
            cur.execute(sql, args)
    with sqdb.viewer_session(conn, "omar") as cur:
        cur.execute("UPDATE jira.outbox SET state = 'pending'")
        assert cur.rowcount == 0                               # only a failed one can be asked for again


# ---------------------------------------------------------------- the status chat

@needs_db
def test_the_chat_reads_the_real_jira_as_of_today(jira):
    from statusquo.agent.graph import StatusAgent
    agent = StatusAgent()
    s = agent.ask("omar", "What's the status of Mobile approvals?")
    assert s["as_of"] == str(date.today()) or s["as_of"] >= "2026-12"
    assert s["notice"] is None and {t["key"] for t in s["tickets"]} == {k for k in STORY if k.startswith("MOB")}
    assert not [e for e in s["evidence"].values() if e.source == "jira" and "2026-10" in e.at]
    n = agent.r.queries
    assert agent.ask("omar", "How is usage-based billing?")["refused"] and agent.r.queries == n


@needs_db
def test_the_chat_gets_the_answer_key_right_on_the_real_jira(jira):
    """The story's last day, asked today: every trap, verdict and blocker, with tickets from Jira and
    the meetings and Slack moved to fit them."""
    from statusquo.agent import evals
    from statusquo.agent.graph import StatusAgent
    from statusquo.story_dates import move_stamp
    s = shift_for(TODAY)
    moved = lambda name: json.loads(re.sub(r"\b2026-\d\d-\d\d\b", lambda m: move_stamp(m[0], s), json.dumps(evals._load(name))))  # noqa: E731
    traps, agent = {t["id"]: t for t in moved("truth/traps.json")}, StatusAgent()
    qs = [q for q in moved("evals/questions.json")["questions"] if q["type"] in ("status", "blockers") and q["as_of"] == "2026-12-25"]
    assert len(qs) == 18
    monday = "2026-12-28"         # fixed, so the marks don't depend on the day the tests run
    got = [evals.score_question(q, a := agent.ask(q["asker"], q["question"], monday), traps, a["viewer"].features) for q in qs]
    assert [(r["question"], r["notes"], r["checks"]) for r in got if not r["pass"]] == []


@needs_db
def test_work_after_the_import_counts_as_new(jira):
    jira.move("MOB-103", "In Progress")
    before = rows("SELECT activity FROM jira.issues WHERE key = 'MOB-103'")[0][0]
    assert before and max(a["at"] for a in before) < "2026-12-26"
    jira.sync(full=False)
    after = rows("SELECT activity FROM jira.issues WHERE key = 'MOB-103'")[0][0]
    assert after[:-1] == before and after[-1]["at"] == rows(
        "SELECT to_char(updated AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') FROM jira.issues WHERE key = 'MOB-103'")[0][0]


@pytest.mark.parametrize("setup,body,plain,want", [
    (True, "Unauthorized", True, "This is a plain token"),
    (True, "Unauthorized", False, "must be the account that made the token"),
    (False, "Unauthorized", False, "must be the service account's token"),
    (False, "Unauthorized; scope does not match", False, "valid but lacks a scope"),
])
def test_login_says_why_a_token_was_rejected_and_saves_nothing(monkeypatch, tmp_path, setup, body, plain, want):
    from statusquo.jira import cli
    from statusquo.jira.client import JiraClient

    def answer(req):
        if req.url.path == "/_edge/tenant_info":
            return httpx.Response(200, json={"cloudId": "11111111-2222-3333-4444-555555555555"})
        if req.url.host == "api.atlassian.com":
            return httpx.Response(401, json={"code": 401, "message": body})
        assert str(req.url) == f"{SITE}/rest/api/3/myself"
        return httpx.Response(200 if plain else 401, json={})
    monkeypatch.setattr(cli, "site", lambda: SITE)
    monkeypatch.setattr(cli, "JiraClient", lambda *a: JiraClient(*a, transport=httpx.MockTransport(answer)))
    monkeypatch.setattr(cli, "save_secret", lambda *a: pytest.fail("saved"))
    monkeypatch.setattr("builtins.input", lambda *_: "me@example.com")
    monkeypatch.setattr(cli.getpass, "getpass", lambda *_: "s3cret-token")
    with pytest.raises(ConfigError) as e:
        cli.login(setup)
    assert want in str(e.value) and "Received 12 characters" in str(e.value) and "s3cret" not in str(e.value)


def test_check_compares_the_tickets_dates_with_the_meetings(monkeypatch, capsys):
    from statusquo.jira import cli
    f = filled()
    monkeypatch.setattr(cli, "site", lambda: SITE)
    monkeypatch.setattr(cli, "read_token", lambda: "app-token")
    monkeypatch.setattr(cli, "JiraClient", lambda *a: f.client(DELIVER))
    monkeypatch.setenv("STATUSQUO_STORY_SHIFT_DAYS", "")
    assert cli.check() == 1 and "STATUSQUO_STORY_SHIFT_DAYS=56" in capsys.readouterr().out
    monkeypatch.setenv("STATUSQUO_STORY_SHIFT_DAYS", "56")
    assert cli.check() == 0


@needs_db
def test_the_chat_says_when_jira_is_out_of_date(jira):
    from statusquo.agent.graph import StatusAgent
    from statusquo.jira.sync import forget
    q = "What's the status of Mobile approvals?"
    with sqdb.connect(sqdb.OWNER_URL) as c:
        c.execute("UPDATE conn.sync SET synced_at = now() - interval '2 hours' WHERE connector = 'jira'")
    assert re.search(r"Jira was last read at \d{4}-", StatusAgent().ask("omar", q)["notice"])
    forget()
    assert "hasn't been read yet" in StatusAgent().ask("omar", q)["notice"]


@needs_db
def test_switched_off_nothing_changes(jira, monkeypatch):
    from statusquo.db_retrieval import DbRetriever
    from statusquo.access import Viewer
    monkeypatch.setenv("STATUSQUO_JIRA", "0")
    r = DbRetriever()
    v = Viewer.of(r.store, "omar")
    assert "url" not in r.tickets(v, v.features)[0]
    assert r.evidence(v, ids=["jira:MOB-103"])[0].at.startswith("2026-12-03")   # the synthetic ticket
