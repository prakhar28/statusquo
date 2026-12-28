"""A sentence that says a date has passed, checked against the calendar."""
from __future__ import annotations

import json
from datetime import date

import pytest

from statusquo import db as sqdb
from statusquo.agent.passed import against_today, correct_passed
from statusquo.corpus import DATA

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")
TODAY = date(2026, 12, 28)
DUE = {"mobile-approvals": (date(2027, 1, 1), ["jira:MOB-101"])}


CORRECTED = ("The AI wrote that Jan 1, 2027 has passed. It is still 4 days ahead (today is Dec 28, 2026), so that wording "
             "was corrected. Check anything it concluded from it.")
LEFT = "The answer says Jan 1, 2027 has passed. It is still 4 days ahead: today is Dec 28, 2026."


def fixed(text: str, due=DUE, today=TODAY) -> tuple[str, list[str]]:
    a = {"summary": text}
    told = [x["what"] for x in correct_passed(a, due, today)]
    return a["summary"], told


@pytest.mark.parametrize("text, now", [
    ("Mobile approvals is off track. The Jan 1 due date has already passed.",
     "Mobile approvals is off track. The Jan 1 due date has not yet passed."),
    ("3 dev-days left. The Jira due date (2027-01-01) has passed; work remains.",
     "3 dev-days left. The Jira due date (2027-01-01) has not yet passed; work remains."),
    ("The due date (2027-01-01) is already past, and work remains.", "The due date (2027-01-01) is not yet past, and work remains."),
    ("The projection is Jan 13, and the January 1st, 2027 target was missed.",
     "The projection is Jan 13, and the January 1st, 2027 target was not yet missed."),
    ("Mobile approvals has already passed its Jan 1 due date.", "Mobile approvals has not yet passed its Jan 1 due date."),
    ("The due date has passed.", "The due date has not yet passed."),
    ("Due Jan 1: it's already passed.", "Due Jan 1: it has not yet passed."),
    ("It is overdue against the target date.", "It is not yet overdue against the target date."),
    ('Omar wrote "all fine", but the Jan 1 date has passed. The due date has passed.',
     'Omar wrote "all fine", but the Jan 1 date has not yet passed. The due date has not yet passed.'),
])
def test_a_future_date_called_past_is_corrected_and_the_reader_told(text, now):
    assert fixed(text) == (now, [CORRECTED])
    assert fixed(now) == (now, [])


@pytest.mark.parametrize("text", [
    "The Jan 1 release is overdue by 3 days.",
    "Two overdue tickets were due Jan 1.",
    "With the Jan 1 date now behind us, the team is late.",
])
def test_wording_that_cannot_be_turned_round_keeps_a_warning(text):
    assert fixed(text) == (text, [LEFT])


@pytest.mark.parametrize("text", [
    "The Dec 23 due date has already passed.",
    "Audit log export shipped on Dec 23, and Jan 8 is next.",
    "The Jan 1 due date hasn't passed yet.",
    "The Jan 1 due date has not passed.",
    "It ships on Jan 13, after the Jan 1 due date has passed.",
    "Once Jan 1 has passed, tell customers.",
    "The Jan 1 due date will be missed by 8 working days.",
    "The Jan 1 release has passed review.",
    "Since the Dec 23 date has passed, the team aims for Jan 8.",
    "6/12 tickets have passed testing.",
    'Omar wrote "the Jan 1 date has already passed".',
])
def test_a_correct_or_conditional_sentence_is_not(text):
    assert fixed(text) == (text, [])


def test_it_reads_every_part_the_model_words_itself_and_reports_once():
    late = "The Jan 1 date has already passed."
    a = {"summary": late, "features": [{"feature": "mobile-approvals", "reason": late}],
         "contradictions": [{"feature": "mobile-approvals", "what": "x", "assessment": late,
                             "claims": [{"claim": "Jan 8 has already passed", "citation": "slack:S-028"}]}]}
    got = correct_passed(a, DUE, TODAY)
    assert [(x["feature"], x["kind"], x["citations"]) for x in got] == [("mobile-approvals", "passed", ["jira:MOB-101"])]
    good = "The Jan 1 date has not yet passed."
    assert (a["summary"], a["features"][0]["reason"], a["contradictions"][0]["assessment"]) == (good, good, good)
    assert a["contradictions"][0]["claims"][0]["claim"] == "Jan 8 has already passed"       # somebody else's words
    two = {**DUE, "sso-scim": (date(2027, 1, 8), ["jira:PLAT-101"])}
    assert fixed("The due date has passed.", two)[1] == []      # whose isn't known, so nothing is claimed


def test_the_prompt_says_how_far_each_date_is():
    assert against_today({"2027-01-01", "2026-12-23", "2026-12-28", "2026-12-27", None}, TODAY) == (
        "2026-12-23: 5 days ago\n2026-12-27: 1 day ago\n2026-12-28: today\n2027-01-01: 4 days ahead")


def test_no_false_alarm_on_the_committed_answers():
    """Real answers, each about its own day in October."""
    rep = json.loads((DATA / "evals" / "agent_results.json").read_text())
    asked = {q["id"]: q["as_of"] for q in json.loads((DATA / "evals" / "questions.json").read_text())["questions"]}
    saved = rep["gemini"]["questions"] + rep["rules"]["questions"]
    assert len(saved) == 36
    for r in saved:
        due = {f["feature"]: (date.fromisoformat(f["jira_due"]), []) for f in r["answer"]["features"] if f.get("jira_due")}
        assert correct_passed(r["answer"], due, date.fromisoformat(asked[r["id"]])) == [], r["id"]


@needs_db
def test_the_chat_corrects_it_and_says_so():
    from statusquo.agent.graph import StatusAgent
    from statusquo.loader import load, needs_load
    if needs_load():
        load()

    class Wrong:
        name = "a model"

        def answer(self, prompt, artifact, schema=None):
            self.prompt = prompt
            return {"summary": "The Nov 6 due date has already passed.", "features": [], "blockers": [], "stale_tickets": [],
                    "dates": [], "contradictions": []}
    w = Wrong()
    s = StatusAgent(answerer=w).ask("omar", "What's the status of Mobile approvals?", "2026-10-30")
    assert "2026-11-06: 7 days ahead" in w.prompt and "2026-11-13: 14 days ahead" in w.prompt
    assert s["answer"]["summary"] == "The Nov 6 due date has not yet passed."
    assert [x["what"] for x in s["verify"]["disagreements"] if x["kind"] == "passed"] == [
        "The AI wrote that Nov 6, 2026 has passed. It is still 7 days ahead (today is Oct 30, 2026), so that wording was "
        "corrected. Check anything it concluded from it."]
