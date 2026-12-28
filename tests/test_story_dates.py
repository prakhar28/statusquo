"""Moving the sample company's dates by whole weeks, so meetings and Slack fit a real Jira filled
today. The strongest check: on the moved data, with the answer key moved too, every eval question
gets the same marks as on the original."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

import pytest

from statusquo import db as sqdb
from statusquo.agent.checks import nearest
from statusquo.jira.config import ConfigError
from statusquo.store import IndexStore
from statusquo.story_dates import move_evidence, move_stamp, move_text, shift_from_env

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")
WEEKS8 = timedelta(days=56)
STORE = IndexStore()
ITEMS = [e for k in STORE.manifest["partitions"] for e in STORE.load(k)]
TARGETS = {f["id"]: date.fromisoformat(f["target_date"]) for f in STORE.world["features"] if f.get("target_date")}


@pytest.mark.parametrize("old,new", [
    ("on track for November 13th.", "on track for January 8th."),
    ("Nov 17, not Nov 13. did you know on Nov 17 back in 1970", "Jan 12, not Jan 8. did you know on Nov 17 back in 1970"),
    ("review on Mon Oct 12", "review on Mon Dec 7"),
    ("October twenty-eighth is at risk", "December twenty-third is at risk"),
    ("November sixth. Yes, the sixth.", "January first. Yes, the first."),
    ("mocks on the twelfth, so", "mocks on the seventh, so"),
    ("our mid-November goal", "our early-January goal"),
    ("the December date", "the January date"),
    ("the third floor, the fourth quarter, down on 4th, the first one, it may ship", None),
    ("at 2026-10-07T09:30:00-04:00, due 2026-11-13", "at 2026-12-02T09:30:00-05:00, due 2027-01-08"),
])
def test_a_date_moves_and_keeps_its_style(old, new):
    assert move_text(old, date(2026, 10, 7), WEEKS8, [date(2026, 11, 13), date(2026, 12, 4)]) == (new or old)
    assert move_text(old, date(2026, 10, 7), timedelta(0)) == old


@pytest.mark.parametrize("weeks", [1, 8, 9, 12])
def test_every_date_in_the_story_moves_and_moves_back(weeks):
    s = timedelta(weeks=weeks)
    there = [move_evidence(e, s, TARGETS) for e in ITEMS]
    assert [move_evidence(e, -s, {f: d + s for f, d in TARGETS.items()}) for e in there] == ITEMS
    assert all(date.fromisoformat(a.at[:10]) - date.fromisoformat(b.at[:10]) == s for a, b in zip(there, ITEMS))
    if weeks >= 4:
        assert not [e.id for e in there if re.search(r"\bOct(ober)?\b|2026-10", e.title + e.text)]


def test_a_year_is_read_from_when_it_was_said():
    assert nearest(1, 8, date(2026, 12, 18)) == date(2027, 1, 8)
    assert nearest(12, 23, date(2027, 1, 5)) == date(2026, 12, 23)
    assert nearest(2, 30, date(2026, 12, 1)) is None
    assert move_stamp("2026-10-30", WEEKS8) == "2026-12-25" and move_stamp(None, WEEKS8) is None


def test_only_whole_weeks_and_only_with_the_real_jira(monkeypatch):
    monkeypatch.setenv("STATUSQUO_STORY_SHIFT_DAYS", "56")
    assert shift_from_env() == timedelta(0)
    monkeypatch.setenv("STATUSQUO_JIRA", "1")
    assert shift_from_env() == WEEKS8
    for bad in ("55", "-7", "eight"):
        monkeypatch.setenv("STATUSQUO_STORY_SHIFT_DAYS", bad)
        with pytest.raises(ConfigError):
            shift_from_env()


@pytest.fixture
def original_after():
    yield
    from statusquo.loader import load
    load()


@needs_db
def test_the_answer_key_holds_on_the_moved_dates(original_after, monkeypatch):
    from statusquo.agent import evals
    from statusquo.loader import load, needs_load
    marks = lambda rep: [(r["id"], r["checks"], r["notes"]) for r in rep["questions"]] + rep["refusals"]  # noqa: E731
    load()
    before = marks(evals.run())
    assert load(shift=WEEKS8)["story_shift_days"] == 56
    assert needs_load()                       # with the mock Jira, the original dates come back by themselves
    with pytest.raises(SystemExit):
        evals.run()                           # never score the original answer key on moved data by accident
    key = evals._load
    monkeypatch.setattr(evals, "_load", lambda name: json.loads(
        re.sub(r"\b2026-\d\d-\d\d\b", lambda m: move_stamp(m[0], WEEKS8), json.dumps(key(name)))))
    assert marks(evals.run(shift_days=56)) == before
