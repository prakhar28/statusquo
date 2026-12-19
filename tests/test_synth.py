"""Offline tests: determinism, planted traps, permissions, and the Gemini loop with a fake model."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from synth import story
from synth.artifacts import text as T
from synth.artifacts.structured import render_jira
from synth.config import Settings
from synth.evals import build_evals
from synth.llm import BudgetExceeded, Ledger, Usage
from synth.timeline import build_truth
from synth.util import content_hash
from synth import validate as V
from synth.world import build_world, visible_features

SEED = 20261005


@pytest.fixture(scope="module")
def world():
    return build_world(SEED)


@pytest.fixture(scope="module")
def truth(world):
    return build_truth(world, SEED)


def test_deterministic(world, truth):
    again = build_truth(build_world(SEED), SEED)
    assert content_hash(truth) == content_hash(again)


def test_untracked_blockers_have_no_jira_issue(world, truth):
    jira = render_jira(world, truth)
    text = json.dumps(jira["issues"]).lower()
    for plan in story.BLOCKERS_NO_TICKET:
        b = next(b for b in truth["state"]["blockers"] if b["id"] == plan["id"])
        assert b["resolved_day"] is None and b["tracking_ticket"] is None
        assert plan["short"].lower() not in text
        trap = next(t for t in truth["traps"] if t["id"] == plan["id"])
        kinds = {e["kind"] for e in trap["evidence"]}
        assert {"meeting", "slack"} <= kinds


def test_control_blocker_is_ticketed_and_resolved(truth):
    for plan in story.BLOCKERS_TICKETED:
        b = next(b for b in truth["state"]["blockers"] if b["id"] == plan["id"])
        assert b["tracking_ticket"] and b["resolved_day"]


def test_stale_in_progress(truth):
    for plan in story.STALE_IN_PROGRESS:
        trap = next(t for t in truth["traps"] if t["id"] == plan["id"])
        t = next(x for x in truth["state"]["tickets"] if x["key"] == trap["ticket"])
        assert t["status"] == "In Progress"
        assert trap["idle_working_days"] >= 5
        last = max(e["day"] for e in truth["events"] if e.get("ticket") == t["key"] and e["type"] == "commit")
        assert last <= 20 - 5


def test_date_drift(world, truth):
    jira = {i["key"]: i for i in render_jira(world, truth)["issues"]}
    for plan in story.DATE_DRIFT:
        trap = next(t for t in truth["traps"] if t["id"] == plan["id"])
        f = next(x for x in world["features"] if x["id"] == plan["feature"])
        assert jira[f["epic_key"]]["duedate"] == f["target_date"]  # never updated
        assert len(trap["distinct_dates_claimed"]) >= 2
        assert trap["true_projection"]["verdict"] == "off_track"


def test_story_shape(truth):
    v = {fid: p["verdict"] for fid, p in truth["state"]["features"].items()}
    assert v["audit-log-export"] == "shipped_on_time"  # control: a feature that ships
    assert v["offline-mode"] == "at_risk" and truth["state"]["features"]["offline-mode"]["projected_date"] is None


def test_director_never_hears_untracked_blockers(truth):
    for m in truth["comms"]["meetings"]:
        if m["kind"] != "director_review":
            continue
        for f in m["facts"]:
            assert f.get("trap") not in {p["id"] for p in story.BLOCKERS_NO_TICKET}


def test_permissions(world, truth):
    assert set(visible_features("elena")) == {f["id"] for f in world["features"]}
    assert set(visible_features("jae")) == {"mobile-approvals", "offline-mode"}
    assert set(visible_features("zoe")) == {"sso-scim", "self-serve-checkout", "mobile-approvals"}
    ev = build_evals(world, truth, SEED)
    for q in ev["questions"]:
        if q["type"] == "permission_probe" and not q["allowed"] and "feature" in q:
            assert q["feature"] not in visible_features(q["asker"])
        if q["allowed"] and "feature" in q:
            assert q["feature"] in visible_features(q["asker"])
    assert any(q["type"] == "permission_probe" and q["allowed"] for q in ev["questions"])


def test_invented_ticket_key_is_caught(world, truth):
    m = next(m for m in truth["comms"]["meetings"] if m["kind"] == "standup")
    names = {p["id"]: p["name"] for p in world["people"]}
    out = {"lines": [{"t": f"00:{i:02d}", "speaker": names[a], "text": "BILL-999 is done"}
                     for i, a in enumerate(m["attendees"] * 3)]}
    probs = V.deterministic_checks("transcript", m, out, world, T.known_ticket_keys(world, truth))
    assert any("BILL-999" in p for p in probs)


class FakeLLM:
    """Writes each fact verbatim as a line by its speaker, and the checker says everything is present."""

    def __init__(self, world, ledger):
        self.names = {p["id"]: p["name"] for p in world["people"]}
        self.ledger = ledger

    def generate_json(self, prompt, schema, *, model, purpose, artifact, thinking=None):
        self.ledger.check_budget(0.001)
        self.ledger.record(purpose, artifact, model, Usage(1000, 500, 200), 0.0)
        if purpose.startswith("validate"):
            ids = [line.split("]")[0][1:] for line in prompt.splitlines() if line.startswith("[F-")]
            return {"required": [{"id": i, "present": True, "evidence": "x"} for i in ids], "forbidden": [],
                    "unplanned": []}
        return self.current


def test_generation_loop_with_fake_model(tmp_path: Path, world, truth):
    s = Settings(max_cost_usd=1.0)
    ledger = Ledger(settings=s, log_path=tmp_path / "log.jsonl", runs_path=tmp_path / "runs.json")
    llm = FakeLLM(world, ledger)
    m = next(m for m in truth["comms"]["meetings"] if m["id"] == "M-standup-billing-d05")
    attendees = [llm.names[a] for a in m["attendees"]]
    lines = [{"t": f"00:{i:02d}", "speaker": n, "text": "morning"} for i, n in enumerate(attendees)]
    lines += [{"t": f"01:{i:02d}", "speaker": llm.names[f["speaker"]], "text": f["text"]} for i, f in enumerate(m["facts"])]
    llm.current = {"lines": lines * 2}
    rec = T.generate_one(llm, world, "transcript", m, T.known_ticket_keys(world, truth), s, root=tmp_path)
    assert rec["validation"]["passed"], rec["validation"]["problems"]
    assert T.is_fresh("transcript", m, root=tmp_path)
    assert ledger.calls == 2 and ledger.cost_usd > 0
    rows = (tmp_path / "log.jsonl").read_text().splitlines()
    assert len(rows) == 2 and "cost_usd" in json.loads(rows[0])


def test_budget_cap(tmp_path: Path):
    ledger = Ledger(settings=Settings(max_cost_usd=0.0001), log_path=tmp_path / "l", runs_path=tmp_path / "r")
    ledger.record("generate:transcript", "x", "m", Usage(100_000, 10_000, 0), 0)
    with pytest.raises(BudgetExceeded):
        ledger.check_budget(0.0)
