"""Meeting-to-tickets: the flow, the permission rules around it, and approval into the mock Jira.

Needs Postgres (docker compose up -d db, then python -m statusquo db load); skips without it.
Uses the rules extractor or a fake one, so no model is called. Every test starts and ends
with no uploads, drafts or approved tickets (reset_tickets).
"""
from __future__ import annotations

import json
import re

import pytest

from statusquo import db as sqdb
from statusquo.corpus import Tagger
from statusquo.store import IndexStore

pytestmark = pytest.mark.skipif(not sqdb.available(sqdb.APP_URL), reason="no Postgres (docker compose up -d db)")

STORE = IndexStore()
WORLD = STORE.world
TF = STORE.manifest["ticket_feature"]
PEOPLE = [p["id"] for p in WORLD["people"]]
ACCESS = {p: set(fs) for p, fs in WORLD["access"].items()}
TAGGER = Tagger(WORLD, TF)
MEETINGS = sorted({e.id.split(":", 1)[1].split("#")[0] for k in STORE.manifest["partitions"] for e in STORE.load(k)
                   if e.source == "meeting"})


@pytest.fixture(autouse=True)
def clean():
    from statusquo.loader import ensure_tickets, reset_tickets
    ensure_tickets()
    reset_tickets()
    yield
    reset_tickets()


def flow(extractor=None, save=True):
    from statusquo.tickets.graph import TicketFlow
    from statusquo.tickets.repo import TicketRepo
    return TicketFlow(TicketRepo(sqdb.connect(sqdb.APP_URL, autocommit=True)), WORLD, TF, extractor, save=save)


# ---------------------------------------------------------------- the flow finds what matters

def test_finds_the_apns_blocker_that_has_no_ticket():
    s = flow().run("omar", "M-standup-mobile-d06")
    blockers = [d for d in s["drafts"] if d["kind"] == "blocker"]
    assert len(blockers) == 1
    b = blockers[0]
    assert "apns" in b["summary"].lower() and b["blocks"] == ["MOB-103"] and b["existing_ticket"] is None
    assert b["feature"] == "mobile-approvals" and b["issuetype"] == "Bug"


def test_a_blocker_tracked_in_the_meeting_is_marked_already_tracked():
    s = flow().run("grace", "M-standup-billing-d10")
    assert [(d["kind"], d["existing_ticket"]) for d in s["drafts"]] == [("blocker", "BILL-124")]


def test_kickoff_items_point_at_the_tickets_that_already_exist():
    s = flow().run("omar", "M-kickoff-offline-mode")
    hints = {d["duplicate_hint"] for d in s["drafts"]}
    assert {"MOB-113", "MOB-114", "MOB-116"} <= hints
    assert all(d["assignee"] == "chloe" for d in s["drafts"])


# ---------------------------------------------------------------- access

def test_no_access_is_refused_like_a_meeting_that_does_not_exist():
    a = flow().run("omar", "M-kickoff-usage-billing")
    b = flow().run("omar", "M-does-not-exist")
    assert a["refused"] and b["refused"] and a["reason"] == b["reason"]
    assert a["drafts"] == [] and a["segments"] == []


def test_someone_with_no_features_is_refused_before_any_read():
    s = flow().run("mallory", "M-standup-mobile-d06")
    assert s["refused"] and s["audit"]["db_queries"] == 0


def test_attending_a_meeting_grants_nothing():
    """Omar (Mobile EM) attends the director review. He gets its Mobile parts, no others."""
    att = json.loads((STORE.dir.parent / "artifacts" / "transcripts" / "M-director_review-d10.json").read_text())["attendees"]
    assert "omar" in att
    s = flow(save=False).run("omar", "M-director_review-d10")
    assert s["segments"] and all(set(x["scope"]) <= ACCESS["omar"] for x in s["segments"])
    s_all = flow(save=False).run("elena", "M-director_review-d10")
    assert len(s_all["segments"]) > len(s["segments"])


def test_leak_sweep_every_person_every_meeting():
    """Every person reads every meeting: each segment returned is inside their access, and
    its text names no feature outside it."""
    from statusquo.access import Viewer
    from statusquo.tickets.repo import TicketRepo
    repo = TicketRepo(sqdb.connect(sqdb.APP_URL, autocommit=True))
    n = 0
    for p in PEOPLE:
        pp = next(x for x in WORLD["people"] if x["id"] == p)
        v = Viewer(p, pp["name"], pp["role"], pp.get("team"), frozenset(ACCESS[p]))
        for m in MEETINGS:
            for sg in repo.segments(v, m):
                n += 1
                assert set(sg["scope"]) <= ACCESS[p], (p, m, sg["id"])
                assert TAGGER.features(sg["text"]) <= ACCESS[p], (p, m, sg["id"])
        listed = repo.meetings(v)
        assert all(set(x["features"]) <= ACCESS[p] for x in listed)
    assert n > 500


class Fake:
    """A model that misbehaves in every way verify must catch."""
    name = "fake"

    def __init__(self, tickets):
        self.tickets, self.prompts = tickets, []

    def extract(self, prompt, ctx):
        self.prompts.append(prompt)
        return {"tickets": self.tickets(self.seg_ids(prompt))}

    @staticmethod
    def seg_ids(prompt):
        return re.findall(r'<segment id="([^"]+)">', prompt)


def test_verify_drops_and_cleans_what_the_model_gets_wrong():
    base = {"description": "", "kind": "blocker", "issuetype": "Bug", "estimate_days": None, "confidence": "high",
            "quote": "", "existing_ticket": None, "assignee": None}

    def tickets(ids):
        mob = ids[0]
        return [
            {**base, "summary": "Replace revoked APNs key", "feature": "mobile-approvals", "citations": [mob],
             "assignee": "priya", "existing_ticket": "BILL-102", "blocks": ["MOB-103", "BILL-102"]},
            {**base, "summary": "Invented", "feature": "mobile-approvals", "citations": ["meeting:M-kickoff-usage-billing"]},
            {**base, "summary": "Wrong feature", "feature": "usage-billing", "citations": [mob]},
            {**base, "summary": "Sneaky", "feature": "mobile-approvals", "citations": [mob],
             "description": "Also check usage-based billing metering"},
            {**base, "summary": "Replace revoked APNs key", "feature": "mobile-approvals", "citations": [mob]},
        ]
    fake = Fake(tickets)
    s = flow(fake).run("omar", "M-standup-mobile-d06")
    assert [d["summary"] for d in s["drafts"]] == ["Replace revoked APNs key"]
    d = s["drafts"][0]
    assert d["assignee"] is None and d["existing_ticket"] is None and d["blocks"] == ["MOB-103"]
    whys = sorted(x["why"] for x in s["dropped"])
    assert whys == ["cites no segment it was given", "duplicate of another draft",
                    "feature is not in the cited segments", "names a feature outside your access"]
    assert all(x["summary"] == "" for x in s["dropped"] if x["why"] == "names a feature outside your access")
    # the model only ever saw what Omar may see
    assert TAGGER.features(fake.prompts[0]) <= ACCESS["omar"]


def _blocker(who, meeting, says, **kw):
    """One blocker draft from a model that cites the part of the meeting where `says` is."""
    class Cites(Fake):
        def extract(self, prompt, ctx):
            seg = next(i for i, text in re.findall(r'<segment id="([^"]+)">\n(.*?)\n</segment>', prompt, re.S) if says in text)
            return {"tickets": [{"summary": "Get what is missing", "description": "", "kind": "blocker", "issuetype": "Bug",
                                 "estimate_days": None, "confidence": "high", "existing_ticket": None, "assignee": None,
                                 "quote": says, "citations": [seg], **kw}]}
    d, = flow(Cites(None)).run(who, meeting)["drafts"]
    return d


STUCK = "I have a blocker on MOB-103 though. The APNs auth key got revoked."


def test_the_stuck_ticket_is_not_the_one_tracking_its_blocker():
    """A local model did this on Dec 28: approved, the draft would have had no link to MOB-103."""
    d = _blocker("omar", "M-standup-mobile-d06", STUCK, feature="mobile-approvals", existing_ticket="MOB-103", blocks=[])
    assert d["existing_ticket"] is None and d["blocks"] == ["MOB-103"]
    assert d["notes"] == ["MOB-103 is the work this blocks, not a ticket for the blocker"]


def test_the_stuck_ticket_is_filled_in_from_the_quoted_line():
    d = _blocker("omar", "M-standup-mobile-d06", STUCK, feature="mobile-approvals", blocks=[])
    assert d["existing_ticket"] is None and d["blocks"] == ["MOB-103"]


def test_a_blocker_that_really_is_tracked_stays_tracked():
    d = _blocker("grace", "M-standup-billing-d10", "BILL-124", feature="self-serve-checkout", existing_ticket="BILL-124", blocks=[])
    assert d["existing_ticket"] == "BILL-124" and "BILL-124" not in d["blocks"]


def test_prompt_instructions_name_no_feature_or_ticket():
    """Examples in the instructions must be made up: a real key or feature name there would reach
    every prompt, including people who can't see it."""
    from statusquo.tickets.extract import INSTRUCTIONS
    assert TAGGER.matches(INSTRUCTIONS) == []


def test_rls_blocks_writes_outside_access_or_as_someone_else():
    import psycopg
    conn = sqdb.connect(sqdb.APP_URL, autocommit=True)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with sqdb.viewer_session(conn, "omar") as cur:
            cur.execute("INSERT INTO tix.issues (key, project, scope, issuetype, summary) "
                        "VALUES ('BILL-999', 'BILL', '{usage-billing}', 'Task', 'x')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        with sqdb.viewer_session(conn, "omar") as cur:
            cur.execute("INSERT INTO tix.runs (id, meeting_id, run_by, scope, extractor, segments, drafts) "
                        "VALUES ('R-x', 'M', 'elena', '{mobile-approvals}', 'x', 0, 0)")
    with sqdb.viewer_session(conn, "omar") as cur:
        cur.execute("SELECT count(*) FROM tix.issues WHERE 'usage-billing' = ANY(scope)")
        assert cur.fetchone()[0] == 0


# ---------------------------------------------------------------- API: review and approve

fastapi = pytest.importorskip("fastapi")


def client():
    from fastapi.testclient import TestClient

    from statusquo.api.app import create_app
    from tests.test_api import fake_verifier, settings
    return TestClient(create_app(settings(), verifier=fake_verifier))


def H(p):
    return {"authorization": f"Bearer tok:{p}"}


def test_approve_with_edits_creates_the_ticket_in_the_mock_jira():
    with client() as c:
        r = c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"), json={})
        assert r.status_code == 200
        d = r.json()["drafts"][0]
        r = c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"),
                   json={"summary": "Replace the revoked APNs auth key", "assignee": "jae"})
        assert r.status_code == 200, r.text
        issue = r.json()["issue"]
        assert re.fullmatch(r"MOB-1\d\d", issue["key"]) and int(issue["key"].split("-")[1]) >= 118
        assert issue["reporter"] == "omar" and issue["assignee"] == "jae" and issue["status"] == "To Do"
        assert issue["links"] == [{"type": "blocks", "key": "MOB-103"}] and issue["origin"] == "statusquo"
        assert r.json()["draft"]["edits"]["summary"][1] == "Replace the revoked APNs auth key"
        assert c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={}).status_code == 409
        keys = [i["key"] for i in c.get("/api/jira?origin=statusquo", headers=H("omar")).json()["issues"]]
        assert keys == [issue["key"]]
        # the Mobile designer-free Billing EM sees neither the draft nor the ticket
        assert c.get("/api/jira?origin=statusquo", headers=H("grace")).json()["issues"] == []
        assert c.get("/api/drafts", headers=H("grace")).json()["drafts"] == []
        assert c.get("/api/jira?origin=statusquo", headers=H("elena")).json()["issues"][0]["key"] == issue["key"]


def test_approval_is_checked_against_the_reviewers_access():
    with client() as c:
        d = c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"), json={}).json()["drafts"][0]
        u = f"/api/drafts/{d['id']}/approve"
        assert c.post(u, headers=H("grace"), json={}).status_code == 404          # can't see it: same as missing
        assert c.post(u, headers=H("omar"), json={"feature": "usage-billing"}).status_code == 422
        assert c.post(u, headers=H("omar"), json={"assignee": "priya"}).status_code == 422
        assert c.post(u, headers=H("omar"), json={"description": "also blocks usage-based billing"}).status_code == 422
        assert c.post(u, headers=H("omar"), json={"reporter": "elena"}).status_code == 422
        assert c.post(u, headers=H("omar"), json={"issuetype": "Epic"}).status_code == 422
        r = c.post(f"/api/drafts/{d['id']}/reject", headers=H("nina"), json={"note": "dup"})
        assert r.status_code == 200 and r.json()["draft"]["decided_by"] == "nina"
        assert c.post(u, headers=H("omar"), json={}).status_code == 409


def test_run_refusals_and_body_cannot_pick_the_person():
    with client() as c:
        r = c.post("/api/meetings/M-kickoff-usage-billing/drafts", headers=H("omar"), json={})
        assert r.status_code == 404 and r.json()["refused"]
        assert c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"),
                      json={"asker": "elena"}).status_code == 422
        assert c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"),
                      json={"model": True}).status_code == 403
        assert c.get("/api/meetings/M-kickoff-usage-billing", headers=H("omar")).status_code == 404
        ids = {m["id"] for m in c.get("/api/meetings", headers=H("omar")).json()["meetings"]}
        assert "M-standup-mobile-d06" in ids and "M-kickoff-usage-billing" not in ids


TRANSCRIPT = """[00:01] Omar Haddad: Quick sync on mobile approvals.
[00:10] Jae Park: I'm blocked on MOB-105, the staging approvals API returns 500 for every swipe.
[00:30] Ravi Iyer: I can take the empty state for the approval inbox, about two days.
[00:45] Grace Kim: Separately, usage-based billing metering is late again.
[01:00] Omar Haddad: Thanks all."""


def test_upload_keeps_only_parts_inside_the_uploaders_access():
    with client() as c:
        r = c.post("/api/meetings", headers=H("omar"), json={"title": "Mobile sync", "date": "2026-10-29",
                                                             "context": "mobile-approvals", "text": TRANSCRIPT})
        assert r.status_code == 200, r.text
        up = r.json()
        assert up["dropped_segments"] >= 1 and up["saved_segments"] >= 1 and set(up["features"]) <= ACCESS["omar"]
        mid = up["meeting_id"]
        segs = c.get(f"/api/meetings/{mid}", headers=H("omar")).json()["segments"]
        assert not any("billing" in s["text"].lower() for s in segs)
        assert c.get(f"/api/meetings/{mid}", headers=H("grace")).status_code == 404
        assert c.get(f"/api/meetings/{mid}", headers=H("elena")).status_code == 200
        run = c.post(f"/api/meetings/{mid}/drafts", headers=H("omar"), json={}).json()
        kinds = {(d["kind"], d["assignee"]) for d in run["drafts"]}
        assert ("blocker", None) in kinds and ("action_item", "ravi") in kinds
        # context must be one of the uploader's own features or their team
        r = c.post("/api/meetings", headers=H("omar"), json={"title": "x sync", "date": "2026-10-29",
                                                             "context": "usage-billing", "text": TRANSCRIPT})
        assert r.status_code == 403
        r = c.post("/api/meetings", headers=H("omar"), json={"title": "x sync", "date": "2026-10-29",
                                                             "context": "mobile", "text": "no speakers here at all"})
        assert r.status_code == 422


def test_upload_and_drafting_work_with_a_repository_connected(monkeypatch):
    monkeypatch.setenv("STATUSQUO_GITHUB", "1")      # as the app runs: the repository is one more feature
    with client() as c:
        assert any(f["connected"] for f in c.get("/api/me", headers=H("elena")).json()["features"])
        plat = "Sofia Novak: I'm blocked on PLAT-103, the Azure test tenant expired."
        for who, context, text, key in (("omar", "mobile", TRANSCRIPT, "MOB-105"), ("marcus", "platform", plat, "PLAT-103"),
                                        ("elena", "mobile-approvals", TRANSCRIPT, "MOB-105")):
            r = c.post("/api/meetings", headers=H(who), json={"title": "Team sync", "date": "2026-10-29", "context": context,
                                                              "text": text})
            assert r.status_code == 200, r.text
            run = c.post(f"/api/meetings/{r.json()['meeting_id']}/drafts", headers=H(who), json={})
            assert run.status_code == 200, run.text
            assert [key] in [d["blocks"] for d in run.json()["drafts"]]


def test_a_word_file_becomes_text_for_the_form_and_saves_nothing():
    from tests.test_upload import MEET, docx, paragraphs
    with client() as c:
        assert c.post("/api/transcripts/text", content=docx(paragraphs(MEET))).status_code == 401
        before = c.get("/api/meetings", headers=H("omar")).json()
        r = c.post("/api/transcripts/text", headers=H("omar"), content=docx(paragraphs(MEET)))
        assert r.status_code == 200 and "Jae Park: MOB 103 is still blocked." in r.json()["text"]
        assert c.get("/api/meetings", headers=H("omar")).json() == before
        assert c.post("/api/transcripts/text", headers=H("omar"), content=b"not word").status_code == 422
        assert c.post("/api/transcripts/text", headers=H("omar"), content=b"x" * 5_000_001).status_code == 413
        r = c.post("/api/meetings", headers=H("omar"), json={"title": "Mobile standup", "date": "2026-12-28",
                                                             "context": "mobile", "text": r.json()["text"]})
        run = c.post(f"/api/meetings/{r.json()['meeting_id']}/drafts", headers=H("omar"), json={}).json()
        assert [d["blocks"] for d in run["drafts"] if d["kind"] == "blocker"] == [["MOB-103"]]
