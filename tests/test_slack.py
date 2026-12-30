"""The real Slack connection, against tests/fake_slack.py. No test calls the network."""
from __future__ import annotations

import json
import time
from datetime import timedelta

import httpx
import pytest

from fake_slack import READER, URL, FakeSlack
from statusquo import db as sqdb
from statusquo.connectors import sync as shared
from statusquo.connectors.spec import ConfigError, live
from statusquo.slack.client import READ, SETUP, SlackError, Uncertain
from statusquo.slack.config import load_channels
from statusquo.slack.fill import Fill, escaped
from statusquo.slack.items import plain
from statusquo.slack.sync import Workspace
from statusquo.store import IndexStore
from test_jira import ACCESS, H, TODAY, WORLD, _loaded, api, jira, needs_db, rows, shift_for  # noqa: F401  (fixtures)

STORE = IndexStore()
CHANNELS = load_channels(WORLD)
SHIFT = shift_for(TODAY)


def filled() -> FakeSlack:
    f = FakeSlack()
    f.report = Fill(f.client("xoxb-setup", SETUP), CHANNELS, WORLD, READER.user, SHIFT.days, STORE, say=lambda *_: None).apply()
    f.seen.clear()
    return f


def workspace(f: FakeSlack, channels=None, sample="BSETUP") -> Workspace:
    return Workspace(f.client(), READER, channels or CHANNELS, STORE, sample)


def bare(*names: str) -> FakeSlack:
    f = FakeSlack()
    for n in names:
        f.channel(n, READER.user)
    return f


def read(f: FakeSlack, **kw) -> list:
    return workspace(f, **kw).read(None, {}).items


# ---------------------------------------------------------------- client and settings

def test_the_reading_app_can_only_read():
    f = bare("incidents")
    for bad in (("POST", "/chat.postMessage"), ("GET", "/conversations.open"), ("GET", "/im.history"), ("POST", "/conversations.history")):
        with pytest.raises(ValueError):
            f.client(allow=READ).call(*bad)
    assert not f.seen


def test_a_refusal_says_what_to_do_and_never_shows_the_token():
    f = bare("incidents")
    f.revoked.add("xoxb-reader")
    with pytest.raises(SlackError, match="token was rejected") as e:
        f.client().call("POST", "/auth.test")
    assert "xoxb" not in str(e.value) and not e.value.temporary and len(f.seen) == 1


def test_rate_limits_are_waited_out():
    f = bare("incidents")
    f.faults = [("/auth.test", httpx.Response(429, headers={"retry-after": "9"}, json={"ok": False, "error": "ratelimited"}))]
    assert f.client().call("POST", "/auth.test")["ok"] and 9 <= f.waits[0] <= 11.7


def test_a_message_that_may_have_been_posted_is_not_posted_again():
    f = bare("incidents")
    for fault in (httpx.ReadTimeout("x"), httpx.Response(200, json={"ok": False, "error": "internal_error"}), httpx.Response(502)):
        f.faults, f.seen = [("/chat.postMessage", fault)], []
        with pytest.raises(Uncertain):
            f.client("xoxb-setup", SETUP).call("POST", "/chat.postMessage", body={})
        assert len(f.seen) == 1


def test_channel_settings_are_checked(tmp_path):
    p = tmp_path / "c.json"
    for bad in ({}, {"#x": "named"}, {"x": "feature:nope"}, {"x": "team:nope"}, {"x": "everything"}, {"X": "named"}):
        p.write_text(json.dumps({"slack": {"channels": bad}}))
        with pytest.raises(ConfigError):
            load_channels(WORLD, p)
    assert CHANNELS["team-billing"] == {"usage-billing", "self-serve-checkout"} and CHANNELS["incidents"] == frozenset()
    committed = (STORE.dir.parents[1] / "config" / "connectors.json").read_text()
    assert "slack.com" not in committed and "xoxb" not in committed


def test_the_app_manifests_ask_for_exactly_the_scopes_the_code_uses():
    from statusquo.slack.client import READ_SCOPES, SETUP_SCOPES
    for name, want in (("reading", READ_SCOPES), ("setup", SETUP_SCOPES)):
        m = json.loads((STORE.dir.parents[1] / "config" / "slack" / f"{name}-app.json").read_text())
        assert set(m["oauth_config"]["scopes"]["bot"]) == want


def test_slack_needs_the_real_jira_next_to_it(monkeypatch):
    monkeypatch.setenv("STATUSQUO_SLACK", "1")
    with pytest.raises(ConfigError, match="STATUSQUO_JIRA=1"):
        live()


# ---------------------------------------------------------------- messages

def test_markup_becomes_one_line_of_plain_text():
    got = plain("<@U1> see <https://x.y|the doc>, <https://z.z> &amp; <#C1|team-x> <!here>\n&lt;b&gt; a@b.co", {"U1": "Omar Haddad"}.get)
    assert got == "@Omar Haddad see the doc, https://z.z & #team-x @here <b> [email]"
    assert escaped("a < b & <https://x.y/z> <script>") == "a &lt; b &amp; <https://x.y/z> &lt;script&gt;"


def test_threads_are_tagged_by_channel_and_by_what_they_name():
    f = bare("feat-offline-mode", "team-mobile", "incidents")
    a = f.say("feat-offline-mode", "U1", "queue works")
    f.say("feat-offline-mode", "U2", "does this touch Stripe Tax?", thread=a)
    f.say("team-mobile", "U1", "lunch?")
    f.say("incidents", "U1", "coffee machine is down")
    f.say("incidents", "U1", "SCIM is down")
    f.say("incidents", "U1", "Omar joined", subtype="channel_join")
    got = {i.evidence.text.splitlines()[1].split(": ", 1)[1]: i for i in read(f)}
    assert {k: set(i.evidence.scope) for k, i in got.items()} == {
        "queue works": {"offline-mode", "self-serve-checkout"},       # a reply names another feature: both are needed
        "lunch?": {"mobile-approvals", "offline-mode"}, "SCIM is down": {"sso-scim"}}
    i = got["queue works"]
    assert i.evidence.people == {"omar"} and i.url == f"{URL}archives/{f.find('feat-offline-mode')}/p{a.replace('.', '')}"
    assert i.evidence.text.count("\n") == 2 and i.evidence.source == "slack"


def test_only_the_named_bot_may_say_who_wrote_a_message_and_when():
    f = bare("feat-offline-mode")
    meta = {"event_type": "statusquo_sample", "event_payload": {"person": "elena", "at": "2026-12-01T09:00:00-05:00"}}
    f.say("feat-offline-mode", "", "all good", bot_id="BOTHER", username="CI", subtype="bot_message", metadata=meta)
    f.say("feat-offline-mode", "U2", "all good", metadata=meta)
    f.say("feat-offline-mode", "", "all good", bot_id="BSETUP", username="x", subtype="bot_message", metadata=meta)
    who = lambda **kw: sorted(i.evidence.text.splitlines()[1].split(" ", 1)[1] for i in read(f, **kw))  # noqa: E731
    assert who() == ["CI: all good", "Elena Ruiz: all good", "Prakhar Jain: all good"]
    assert "Elena Ruiz: all good" not in who(sample=None)


def test_channels_it_may_not_read_are_left_alone():
    f = bare("feat-offline-mode", "team-mobile", "random")
    for n in ("feat-offline-mode", "team-mobile", "random"):
        f.say(n, "U1", "offline mode news")
    f.members[f.find("team-mobile")].clear()
    b = workspace(f).read(None, {})
    assert {i.facts["channel"] for i in b.items} == {f.find("feat-offline-mode")}
    assert any("#team-mobile: the app isn't in it" in n for n in b.notes) and "random" not in str(b.notes)
    f.channels[f.find("feat-offline-mode")]["is_ext_shared"] = True
    with pytest.raises(SlackError, match="can't read any"):
        workspace(f).read(None, {})


# ---------------------------------------------------------------- the sample

def test_filling_twice_posts_nothing_new_and_finishes_what_was_cut_off():
    f = filled()
    n = sum(len(m) for m in f.messages.values())
    assert n == f.report["posted"] == 147 and f.report["bot"] == "BSETUP"
    lost = [m["ts"] for m in f.messages[f.find("team-mobile")] if m.get("thread_ts")][-2:]
    for ts in lost:
        f.delete(ts)
    again = Fill(f.client("xoxb-setup", SETUP), CHANNELS, WORLD, READER.user, SHIFT.days, STORE, say=lambda *_: None)
    assert "post 2 messages" in again.plan()[2]
    assert again.apply()["posted"] == 2 and sum(len(m) for m in f.messages.values()) == n
    with pytest.raises(ConfigError, match="moved by"):
        Fill(f.client("xoxb-setup", SETUP), CHANNELS, WORLD, READER.user, 7, STORE).plan()


def test_filling_refuses_a_channel_that_is_not_its_own():
    f = bare("team-mobile")
    with pytest.raises(ConfigError, match="already exists"):
        Fill(f.client("xoxb-setup", SETUP), CHANNELS, WORLD, READER.user, 0, STORE).plan()


def test_the_sample_reads_back_as_the_sample_data_itself():
    """Same people, times, words and access tags as `db load` gives the committed threads."""
    from datetime import date

    from statusquo.story_dates import move_evidence
    targets = {x["id"]: date.fromisoformat(x["target_date"]) for x in WORLD["features"] if x.get("target_date")}
    norm = lambda e: (e.at, e.title, " ".join(e.text.replace("<http", "http").replace(">", "").split()), e.scope, e.people)  # noqa: E731
    want = sorted(norm(move_evidence(e, SHIFT, targets)) for k in STORE.manifest["partitions"] for e in STORE.load(k) if e.source == "slack")
    got = sorted(norm(i.evidence) for i in read(filled()))
    assert len(got) == len(want)
    for g, w in zip(got, want):
        assert g[:4] == w[:4] and g[4] <= w[4], (g, w)


# ---------------------------------------------------------------- Postgres and the chat

@pytest.fixture()
def slack(jira, monkeypatch):  # noqa: F811
    """A filled workspace next to a filled Jira, both read once, with the app switched to them."""
    monkeypatch.setenv("STATUSQUO_SLACK", "1")
    shared.forget("slack")
    f = filled()
    f.ws = workspace(f)
    f.sync = lambda full=False, **kw: shared.sync(f.ws, full, **kw)
    f.first = f.sync(True, embedder=_hash)
    assert f.first["ok"], f.first
    f.seen.clear()
    yield f
    shared.forget("slack")


def _hash(name):
    from statusquo.embed import HashEmbedder
    return HashEmbedder()


def ids(person: str, table: str = "items") -> set[str]:
    with sqdb.connect(sqdb.APP_URL, autocommit=True) as c, sqdb.viewer_session(c, person) as cur:
        cur.execute(f"SELECT {'id' if table == 'items' else 'item_id'}, scope FROM conn.{table} WHERE connector = 'slack'")
        got = cur.fetchall()
    assert all(set(s) <= ACCESS.get(person, set()) for _, s in got)
    return {i for i, _ in got}


@needs_db
def test_row_security_limits_threads_and_their_vectors(slack):
    everything = {r[0] for r in rows("SELECT id FROM conn.items WHERE connector = 'slack'")}
    assert ids("elena") == everything == ids("elena", "chunks")
    assert set() < ids("omar") < everything and ids("omar") == ids("omar", "chunks") and ids("mallory") == set()
    import psycopg
    with sqdb.connect(sqdb.APP_URL, autocommit=True) as c:
        for sql in ("DELETE FROM conn.items", "UPDATE conn.items SET scope = '{}'", "INSERT INTO conn.sync VALUES ('slack', 'x')"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), sqdb.viewer_session(c, "elena") as cur:
                cur.execute(sql)


@needs_db
def test_the_answer_key_holds_with_real_jira_and_real_slack(slack):
    import re

    from statusquo.agent import evals
    from statusquo.agent.graph import StatusAgent
    from statusquo.story_dates import move_stamp
    moved = lambda name: json.loads(re.sub(r"\b2026-\d\d-\d\d\b", lambda m: move_stamp(m[0], SHIFT), json.dumps(evals._load(name))))  # noqa: E731
    traps, agent = {t["id"]: t for t in moved("truth/traps.json")}, StatusAgent()
    qs = [q for q in moved("evals/questions.json")["questions"] if q["type"] in ("status", "blockers") and q["as_of"] == "2026-12-25"]
    got = [evals.score_question(q, a := agent.ask(q["asker"], q["question"], "2026-12-28"), traps, a["viewer"].features) for q in qs]
    assert len(got) == 18 and [(r["question"], r["notes"]) for r in got if not r["pass"]] == []
    assert not [i for i in a["evidence"] if i.startswith("slack:S-")]        # none of it from the sample files


@needs_db
def test_a_blocker_posted_in_slack_reaches_the_right_people(slack):
    q = {"question": "What's blocking offline mode?"}
    ts = slack.say("feat-offline-mode", "U2", "I'm blocked by the encryption keychain review, legal hasn't answered", at=time.time())
    slack.seen.clear()
    rep = slack.sync()
    assert rep["ok"] and rep["items"] == 1 and not rep["full"] and ("GET", "/conversations.replies") not in slack.seen
    iid = f"slack:{slack.find('feat-offline-mode')}:{ts}"
    with api() as c:
        r = c.post("/api/ask", headers=H("omar"), json=q).json()
        b = next(b for b in r["answer"]["blockers"] if iid in b["citations"])
        assert b["status"] == "active" and not b["tracked_in_jira"]
        assert r["sources"][iid]["url"].startswith(f"{URL}archives/") and "legal" in r["sources"][iid]["text"]
        assert {x["name"] for x in r["last_read"]} == {"jira", "slack"} and all(x["synced_at"] for x in r["last_read"])
        no = c.post("/api/ask", headers=H("tom"), json=q).json()
        assert no["last_read"] == []
        assert no["refused"] and no["audit"]["db_queries"] == 0 and "keychain" not in json.dumps(no)
        cs = {x["name"]: x for x in c.get("/api/connections", headers=H("omar")).json()["connections"]}
        assert cs["slack"]["real"] and cs["slack"]["accounts"][0]["items"] == len(ids("omar")) and not cs["figma"]["real"]
        assert not cs["slack"]["sample"] and cs["github"]["sample"]
        assert not cs["github"]["real"] and c.get("/api/connections").status_code == 401


@needs_db
def test_replies_edits_and_deletions_are_noticed_within_the_window(slack):
    ch = slack.find("feat-offline-mode")
    ts = slack.say("feat-offline-mode", "U1", "first", at=time.time() - 60)
    text = lambda: rows("SELECT text FROM conn.items WHERE id = %s", f"slack:{ch}:{ts}")  # noqa: E731
    slack.sync()
    r = slack.say("feat-offline-mode", "U2", "a reply", thread=ts, at=time.time())
    assert slack.sync()["items"] == 1 and "Prakhar Jain: a reply" in text()[0][0]
    slack.delete(r)
    assert slack.sync()["items"] == 1 and "a reply" not in text()[0][0]
    slack.message(ts).update(text="second", edited={"ts": "1"})
    assert slack.sync()["items"] == 1 and "second" in text()[0][0] and "first" not in text()[0][0]
    assert slack.sync()["items"] == 0
    slack.delete(ts)
    assert slack.sync()["removed"] == 1 and text() == []


@needs_db
@pytest.mark.parametrize("how", ["left", "private", "archived", "unlisted"])
def test_losing_a_channel_removes_what_was_read_from_it(slack, how):
    ch = slack.find("team-mobile")
    mine = lambda: rows("SELECT count(*) FROM conn.items WHERE facts->>'channel' = %s", ch)[0][0]  # noqa: E731
    before = rows("SELECT count(*) FROM conn.items WHERE connector = 'slack'")[0][0]
    had = mine()
    assert had
    if how == "left":
        slack.members[ch].discard(READER.user)
    elif how == "unlisted":
        slack.ws.channels = {k: v for k, v in CHANNELS.items() if k != "team-mobile"}
    else:
        slack.channels[ch][f"is_{how}"] = True
    assert slack.sync()["removed"] == had and mine() == 0
    assert rows("SELECT count(*) FROM conn.items WHERE connector = 'slack'")[0][0] == before - had
    if how == "left":                                       # and it comes back whole
        slack.members[ch].add(READER.user)
        assert slack.sync()["items"] == had


@needs_db
def test_changing_what_a_channel_is_about_tags_everything_again(slack):
    ch = slack.find("feat-offline-mode")
    assert any(ch in i for i in ids("omar"))
    slack.ws.channels = {**CHANNELS, "feat-offline-mode": frozenset({"usage-billing"})}
    rep = slack.sync()
    assert rep["full"] and not any(ch in i for i in ids("omar") | ids("omar", "chunks"))


@needs_db
@pytest.mark.parametrize("trouble,says", [("revoked", "token was rejected"), ("nowhere", "can't read any"), ("other", "another workspace"),
                                          ("odd", "couldn't be read")])
def test_a_failed_read_keeps_the_last_copy_and_says_why(slack, trouble, says):
    n = rows("SELECT count(*) FROM conn.items WHERE connector = 'slack'")
    if trouble == "revoked":
        slack.revoked.add("xoxb-reader")
    elif trouble == "nowhere":
        slack.members = {k: set() for k in slack.members}
    elif trouble == "other":
        slack.team = "T2"
    else:
        slack.faults = [("/conversations.list", httpx.Response(200, json={"ok": True, "channels": [{}]}))]
    rep = slack.sync(True)
    assert not rep["ok"] and says in rep["error"] and rows("SELECT count(*) FROM conn.items WHERE connector = 'slack'") == n
    error = rows("SELECT error FROM conn.sync WHERE connector = 'slack'")[0][0]
    assert says in error and not [c for c in CHANNELS if c in error]        # everyone signed in may read this


@needs_db
def test_the_chat_says_when_slack_is_out_of_date(slack):
    from statusquo.agent.graph import StatusAgent
    q = "What's the status of Mobile approvals?"
    assert StatusAgent().ask("omar", q)["notice"] is None
    with sqdb.connect(sqdb.OWNER_URL) as c:
        c.execute("UPDATE conn.sync SET synced_at = now() - interval '2 hours' WHERE connector = 'slack'")
    assert "Slack was last read at" in StatusAgent().ask("omar", q)["notice"]
    shared.forget("slack")
    assert "Slack hasn't been read yet" in StatusAgent().ask("omar", q)["notice"]


# ---------------------------------------------------------------- search by meaning

@needs_db
def test_new_text_is_found_by_meaning_and_only_by_those_who_may(slack, monkeypatch):
    from statusquo.access import Viewer
    from statusquo.db_retrieval import DbRetriever
    r = DbRetriever()
    name = r.embedder_name()
    slack.say("feat-offline-mode", "U1", "zebra crossing pelican migration", at=time.time())

    def off(_):
        raise RuntimeError("the model is off")
    assert slack.sync(embedder=off)["waiting_for_vectors"] == 1         # stored, answerable, not yet searchable
    qv = _hash(name).embed(["zebra crossing pelican migration"])[0]
    hit = lambda who, f: [h["evidence_id"] for h in r.search(Viewer.of(r.store, who), qv, {f}, None, 3, ["slack"])  # noqa: E731
                          if "zebra" in h["text"]]
    assert hit("omar", "offline-mode") == []
    assert slack.sync(embedder=_hash)["waiting_for_vectors"] == 0       # the next read catches up
    assert len(hit("omar", "offline-mode")) == 1 and hit("tom", "offline-mode") == []
    assert not [h for h in r.search(Viewer.of(r.store, "elena"), qv, set(ACCESS["elena"]), None, 50, ["slack"])
                if h["evidence_id"].startswith("slack:S-")]
    r.conn.close()


@needs_db
def test_only_changed_text_is_embedded_again(slack):
    sent = []

    class Counting:
        def embed(self, texts, purpose=""):
            sent.extend(texts)
            return _hash("").embed(texts)
    slack.sync(True, embedder=lambda _: Counting())
    assert sent == []
    slack.say("feat-offline-mode", "U1", "something new", at=time.time())
    slack.sync(embedder=lambda _: Counting())
    assert len(sent) == 1 and "something new" in sent[0]


@needs_db
def test_vectors_stop_at_the_cost_limit_and_the_text_stays_usable(slack, tmp_path):
    from dataclasses import replace

    from statusquo.connectors import vectors
    from synth.config import SETTINGS
    from synth.llm import Ledger

    class Paid:
        ledger = Ledger(settings=replace(SETTINGS, max_cost_usd=0.0), log_path=tmp_path / "l", runs_path=tmp_path / "r")

        def embed(self, *a, **k):
            raise AssertionError("spent past the limit")
    was = rows("SELECT value FROM sq.meta WHERE key = 'load'")[0][0]
    n = rows("SELECT count(*) FROM conn.chunks WHERE connector = 'slack'")[0][0]
    try:
        with sqdb.connect(sqdb.OWNER_URL) as c:
            c.execute("UPDATE sq.meta SET value = %s WHERE key = 'load'", (json.dumps({**was, "embedder": "gemini-of-another-kind"}),))
        assert vectors.embed_waiting("slack", sqdb.OWNER_URL, lambda _: Paid()) == n
    finally:
        with sqdb.connect(sqdb.OWNER_URL) as c:
            c.execute("UPDATE sq.meta SET value = %s WHERE key = 'load'", (json.dumps(was),))
    assert rows("SELECT count(*) FROM conn.items WHERE connector = 'slack'")[0][0] > 0


# ---------------------------------------------------------------- upgrading

@needs_db
def test_a_database_from_before_the_shared_tables_is_brought_over(slack):
    """What an existing installation has: GitHub's own tables in sq, and ticket text in jira.issues."""
    from statusquo.jira.sync import ensure_schema
    with sqdb.connect(sqdb.OWNER_URL) as c:
        c.execute("ALTER TABLE jira.issues ADD COLUMN IF NOT EXISTS text text")
        c.execute("UPDATE jira.issues SET text = 'x'")
        c.execute("ALTER TABLE jira.issues ALTER COLUMN text SET NOT NULL")
        c.execute("INSERT INTO sq.evidence VALUES ('github:pr:a/b#1','github','pull_request',now(),'x','2026-12-01','{sso-scim}','{}','t','t')")
        c.execute("CREATE TABLE sq.github_items (id text PRIMARY KEY REFERENCES sq.evidence(id) ON DELETE CASCADE)")
        c.execute("INSERT INTO sq.github_items VALUES ('github:pr:a/b#1')")
        c.execute("CREATE TABLE sq.github_sync (repo text)")
    try:
        ensure_schema()
        ensure_schema()
        assert rows("SELECT count(*) FROM sq.evidence WHERE id = 'github:pr:a/b#1'") == [(0,)]
        assert rows("SELECT to_regclass('sq.github_items')::text") == [(None,)]
        from test_jira import connection
        with sqdb.connect(sqdb.OWNER_URL) as c:
            c.execute("DELETE FROM conn.items WHERE connector = 'jira'")        # as right after the upgrade
        assert rows("SELECT count(*) FROM jira.issues") == [(59,)]
    finally:
        with sqdb.connect(sqdb.OWNER_URL) as c:
            c.execute("ALTER TABLE jira.issues DROP COLUMN text")


