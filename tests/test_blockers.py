"""Which tickets are blocked: only the ones people said are, and not after they're finished."""
from __future__ import annotations

from datetime import date

import pytest

from statusquo import db as sqdb
from statusquo.agent.checks import _said_blocked

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")
KNOWN = {"MOB-103", "MOB-107", "MOB-108", "BILL-102", "BILL-106", "BILL-114", "BILL-115", "BILL-124"}


@pytest.mark.parametrize("line, blocked", [
    ("Yesterday I spent my time on MOB-107. But MOB-103 is still stuck. We are blocked by that key issue.", {"MOB-103"}),
    ("Moving on to MOB-108 today. Also, MOB-103 is still blocked by the key.", {"MOB-103"}),
    ("We have Priya on BILL-106 today, with the duplicate Kafka thing blocking BILL-102.", {"BILL-102"}),
    ("The key is blocking MOB-103 and MOB-108.", {"MOB-103", "MOB-108"}),
    ("MOB-103 is ready. We can't test it, we're blocked.", {"MOB-103"}),
    ("I will track that blocking issue as BILL-124 and link it to BILL-114.", {"BILL-114"}),
    ("Today I am starting on BILL-115. I will let you know if I get stuck on anything.", set()),
    ("I finished MOB-107. No blockers today.", set()),
    ("We are blocked by the key.", set()),
])
def test_only_the_ticket_said_to_be_blocked(line, blocked):
    assert _said_blocked(line, KNOWN) == blocked


@needs_db
@pytest.mark.parametrize("question, ticket, as_of", [
    ("What's blocking Mobile approvals?", "MOB-103", "2026-10-22"),
    ("What's blocking Mobile approvals?", "MOB-103", "2026-10-30"),
    ("What's blocking Usage billing?", "BILL-102", "2026-10-30"),
])
def test_the_chat_lists_only_the_work_held_up(question, ticket, as_of):
    from statusquo.agent.graph import make_agent
    from statusquo.loader import load, needs_load
    if needs_load():
        load()
    s = make_agent(approved=False).ask("elena", question, as_of)
    assert [b["blocked_tickets"] for b in s["answer"]["blockers"]] == [[ticket]]


def test_finished_work_is_no_longer_held_up():
    from statusquo.agent.checks import blockers
    from statusquo.corpus import Evidence, Tagger
    from statusquo.store import IndexStore

    def ticket(key, *changes):
        return {"key": key, "scope": ["mobile-approvals"], "issuetype": "Story", "summary": key, "created": "2026-10-01",
                "status": "In Progress", "blocks": [],
                "activity": [{"at": f"2026-10-{d:02}T09:00:00", "what": f"status: {a} -> {b}"} for d, a, b in changes]}
    ev = [Evidence("meeting:a", "meeting", "standup", "2026-10-12T10:00:00", frozenset({"mobile-approvals"}), frozenset(), "",
                   "[00:01] Jae Park: MOB-103 is blocked by the key. The same key is blocking MOB-107.")]
    tix = [ticket("MOB-103", (5, "To Do", "In Progress")), ticket("MOB-107", (5, "To Do", "In Progress"), (20, "In Progress", "Done"))]

    def on(day):
        got = blockers(ev, tix, {"mobile-approvals"}, Tagger(IndexStore().world, {}), date(2026, 10, day), {}, set())
        return [b["blocked_tickets"] for b in got]
    assert on(14) == [["MOB-103", "MOB-107"]]
    assert on(21) == [["MOB-103"]]
