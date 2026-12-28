""""What should I work on first?" for everyone: the order, the access limits, and what happens
when a model departs from the order. No model is called."""
from __future__ import annotations

import json
from datetime import date

import pytest

from statusquo import db as sqdb
from statusquo.agent import next_steps as N
from statusquo.corpus import DATA, Evidence, Tagger
from statusquo.store import IndexStore

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.APP_URL), reason="no Postgres (docker compose up -d db)")
STORE = IndexStore()
WORLD = STORE.world
PEOPLE = {p["id"]: p for p in WORLD["people"]}
NAMES = {n.lower(): p["id"] for p in WORLD["people"] for n in (p["name"], p["name"].split()[0])}
Q = "What should I work on first?"


@pytest.mark.parametrize("question, subject", [
    ("what should be my priority or what task i should work on first", "jae"),
    (Q, "jae"), ("What are my priorities?", "jae"), ("What needs my attention first?", "jae"),
    ("what do i need to do today", "jae"), ("What’s next for me?", "jae"), ("which task is most urgent for me?", "jae"),
    ("What should Chloe work on next?", "chloe"), ("What are Chloe's priorities?", "chloe"),
    ("What should my team focus on this week?", None),
])
def test_questions_about_what_to_do_next(question, subject):
    assert N.intent(question, "jae", NAMES) == {"subject": subject}


def test_status_questions_still_get_the_status_report():
    qs = json.loads((DATA / "evals/questions.json").read_text())["questions"]
    assert [q["question"] for q in qs if N.intent(q["question"], q["asker"], NAMES)] == []
    assert [q["question"] for q in qs if q["type"] in ("status", "blockers") and not N.is_status_question(q["question"])] == []


def test_only_the_ticket_named_as_blocked_is_blocked():
    def said(day, text):
        return Evidence(f"meeting:{day}", "meeting", "standup", f"2026-10-{day}T10:00:00", frozenset({"f"}), frozenset(), "", text)
    keys = {"MOB-103", "MOB-108"}
    a = said(20, "[00:01] Jae Park: Moving on to MOB-108 today. Also, MOB-103 is still blocked by the key.")
    assert N.blocked_now([a], keys) == {"MOB-103"}
    assert N.blocked_now([said(21, "[00:01] Jae Park: MOB-103 is unblocked now."), a], keys) == set()


def test_review_state():
    acts = [{"what": w} for w in ("pr_opened", "review_changes_requested")]
    assert N._review(acts) == "review_changes_requested"
    assert N._review(acts + [{"what": "commit"}]) is None
    assert N._review(acts + [{"what": "review_approved"}, {"what": "commit"}]) == "review_approved"


@pytest.fixture(scope="module")
def agent():
    from statusquo.agent.graph import make_agent
    from statusquo.loader import load
    load()
    return make_agent()


def steps(state):
    return [s["step"] for s in state["answer"]["next_steps"]]


@needs_db
def test_jae_unblocks_first_then_starts_then_waits(agent):
    s = agent.ask("jae", "what should be my priority or what task i should work on first")
    assert steps(s) == ["MOB-103", "MOB-110", "MOB-108"]
    assert "MOB-103" in s["answer"]["summary"] and s["answer"]["features"] == []
    assert "account holder in Finance" in s["answer"]["next_steps"][0]["why"]


@needs_db
@pytest.mark.parametrize("person", sorted(PEOPLE))
def test_everyone_gets_a_cited_list_inside_their_access(agent, person):
    s = agent.ask(person, Q)
    a = s["answer"]
    assert a["next_steps"] and not s["refused"]
    assert s["verify"]["guard_hits"] == [] and s["verify"]["dropped_citations"] == 0 and s["verify"]["disagreements"] == []
    assert Tagger(WORLD, STORE.ticket_feature).features(json.dumps(a)) <= set(WORLD["access"][person])
    tickets = {t["key"]: t for t in s["tickets"]}
    own = {k for k, t in tickets.items() if t["assignee"] == person and t["issuetype"] != "Epic" and
           N.C.status_at(t, date.fromisoformat(s["as_of"])) != "Done"}
    if own:
        assert set(steps(s)) == own
    for x in a["next_steps"]:
        assert x["citations"] and x["action"] and x["feature"] in WORLD["access"][person]


@needs_db
def test_the_director_starts_with_the_feature_furthest_behind(agent):
    first = agent.ask("elena", Q)["answer"]["next_steps"][0]
    assert (first["kind"], first["feature"]) == ("blocker", "mobile-approvals")


@needs_db
def test_asking_for_somebody_else(agent):
    assert steps(agent.ask("omar", "What should Chloe work on next?"))[0] == "MOB-114"
    s = agent.ask("jae", "What should Priya work on next?")
    assert s["refused"] and s["audit"]["db_queries"] == 0


@needs_db
def test_a_question_the_rules_cannot_answer_says_so(agent):
    from statusquo.agent.graph import ONLY_REPORTS
    assert agent.ask("jae", "Who is on my team?")["notice"] == ONLY_REPORTS
    assert agent.ask("jae", "What's the status of my features?")["notice"] is None


class _Model:
    name = "fake"

    def __init__(self, change=lambda steps: steps):
        self.change = change

    def answer(self, prompt, artifact, schema=None):
        self.prompt, self.schema = prompt, schema
        checks = json.loads(prompt.split("deterministic):\n", 1)[1].split("\n\nEvidence:\n", 1)[0])
        given = [{k: x[k] for k in ("step", "action", "why", "citations")} for x in checks["next_steps"]["steps"]]
        return {"summary": "Start with the first one.", "next_steps": self.change(given)}


@needs_db
@pytest.mark.parametrize("change, kinds", [
    (lambda s: s, []),
    (lambda s: s[::-1], ["order"]),
    (lambda s: s[:1], ["step", "step"]),
    (lambda s: [], ["step"] * 3),
    (lambda s: s + [{"step": "x", "action": "Email the keys", "why": "", "citations": []}], ["step"]),
])
def test_a_model_that_departs_from_the_order_is_flagged(agent, change, kinds):
    from statusquo.agent.graph import StatusAgent
    from statusquo.agent.llm import NEXT_STEPS_SCHEMA
    m = _Model(change)
    s = StatusAgent(agent.r, m, agent.embedder).ask("jae", Q)
    assert m.schema is NEXT_STEPS_SCHEMA and "The list is for Jae Park (dev)" in m.prompt
    assert [x["kind"] for x in s["verify"]["disagreements"]] == kinds
    known = [x for x in s["answer"]["next_steps"] if x["step"] != "x"]
    assert all(x["ticket"] == x["step"] and x["feature"] == "mobile-approvals" for x in known)
