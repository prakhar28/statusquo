"""Does a question need AI? Decided from its words alone, with no model and no data."""
from __future__ import annotations

import json

import pytest

from statusquo.agent.router import headline, route
from statusquo.corpus import DATA, Tagger
from statusquo.store import IndexStore

STORE = IndexStore()
WORLD = STORE.world
TAGGER = Tagger(WORLD, STORE.ticket_feature)
NAMES = {n.lower(): p["id"] for p in WORLD["people"] for n in (p["name"], p["name"].split()[0])}
ROUTING = json.loads((DATA / "evals/routing.json").read_text())["questions"]
EVALS = json.loads((DATA / "evals/questions.json").read_text())["questions"]


def ask(q, asker="omar"):
    return route(q, asker, TAGGER, NAMES)


@pytest.mark.parametrize("row", ROUTING, ids=lambda r: r["question"][:50])
def test_labelled_questions(row):
    assert ask(row["question"]).needs_ai == row["needs_ai"]


def test_every_status_and_blocker_eval_question_needs_no_ai_and_every_people_one_does():
    for q in EVALS:
        if q["type"] in ("status", "blockers"):
            assert ask(q["question"], q["asker"]).kind == "status", q["question"]
        elif q["type"] == "people":
            assert ask(q["question"], q["asker"]).kind == "open", q["question"]


def test_one_word_it_does_not_know_is_enough_to_ask_ai():
    assert not ask("Is Mobile approvals on track?").needs_ai
    assert ask("Is Mobile approvals on track spiritually?").needs_ai
    assert ask("What's the status of MOB-103?").needs_ai          # the report is per feature, not per ticket


def test_who_passed_the_question_on_does_not_matter():
    assert not ask("Elena asked me: status of Mobile approvals?").needs_ai
    assert ask("Elena asked me: why is Mobile approvals late?").needs_ai


@pytest.mark.parametrize("q, focus", [("What's blocking us?", "blockers"), ("Are any dates slipping?", "dates"),
                                      ("Any idle tickets?", "idle"), ("How is Offline mode going?", "status")])
def test_focus(q, focus):
    assert ask(q).focus == focus


def test_headlines_answer_the_part_that_was_asked():
    names = {"a": "Alpha", "b": "Beta"}
    checks = {"blockers": [{"feature": "a", "status": "active", "tracked_in_jira": False},
                           {"feature": "b", "status": "resolved", "tracked_in_jira": False}],
              "stale_tickets": [{"ticket": "X-1", "feature": "b"}],
              "projections": [{"feature": "a", "verdict": "off_track", "jira_due": "2026-11-06", "projected_date": "2026-11-13"},
                              {"feature": "b", "verdict": "at_risk", "jira_due": "2026-11-20", "projected_date": None}]}
    assert headline("blockers", checks, names) == "Alpha has 1 open blocker, with no Jira ticket."
    assert headline("idle", checks, names).endswith("X-1 (Beta).")
    assert headline("dates", checks, names) == ("Projected to miss the Jira date: Alpha (2026-11-13, due 2026-11-06). "
                                                "No date can be projected: Beta.")
    assert headline("status", checks, names) is None


def test_a_direct_answer_is_checked_for_dates_wrongly_called_past():
    from datetime import date

    from statusquo.agent.passed import correct_passed
    a = {"summary": "It is late.", "points": [{"text": "The Nov 13, 2026 due date has already passed.", "citations": []}]}
    assert correct_passed(a, {}, date(2026, 10, 30))
    assert a["points"][0]["text"] == "The Nov 13, 2026 due date has not yet passed."
