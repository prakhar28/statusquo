"""Many people at once: a slow model holds nobody else up, a cut database connection costs no
error, simultaneous answers don't damage each other's cost log, and an approved ticket shows up
in the next answer. Needs Postgres (docker compose up -d db)."""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from statusquo import db as sqdb
from synth.llm import Ledger, Usage
from tests.test_api import FakeGemini, FakeLedger, H, client

needs_db = pytest.mark.skipif(not sqdb.available(sqdb.APP_URL), reason="no Postgres (docker compose up -d db)")
ASK = {"question": "Why is Mobile approvals late?"}      # needs AI


class SlowModel(FakeGemini):
    def __init__(self):
        self.writing, self.finish = threading.Semaphore(0), threading.Event()

    def answer(self, prompt, artifact, schema=None):
        self.writing.release()
        assert self.finish.wait(30)
        return super().answer(prompt, artifact)


@needs_db
def test_a_model_that_is_writing_holds_no_database_connection():
    m = SlowModel()
    with client(allow_model=True, pool_size=1, max_model_calls=2, engine_probe=lambda: None,
                gemini_factory=lambda r: (m, None, FakeLedger())) as c, ThreadPoolExecutor(2) as ex:
        slow = [ex.submit(c.post, "/api/ask", headers=H("omar"), json=ASK) for _ in range(2)]
        try:
            for _ in slow:
                assert m.writing.acquire(timeout=20)
            assert c.get("/api/health").status_code == 200          # the pool's only connection is free
            assert c.get("/api/meetings", headers=H("omar")).status_code == 200
            r = c.post("/api/ask", headers=H("omar"), json=ASK).json()   # a third AI answer: the rules instead
            assert r["answerer"] == "rules (no model)" and "Too many" in r["fallback"]
            assert c.post("/api/ask", headers=H("omar"), json={**ASK, "model": True}).status_code == 429
            r = c.post("/api/ask", headers=H("omar"), json={"question": "Status of Mobile approvals?"}).json()
            assert r["answerer"] == "rules (no model)" and r["fallback"] is None    # needs no AI, so nothing to wait for
        finally:
            m.finish.set()
        assert [f.result().json()["answerer"] for f in slow] == ["fake-gemini"] * 2


@needs_db
def test_answers_being_written_count_towards_the_budget():
    m = SlowModel()
    with client(allow_model=True, max_cost_usd=0.05, engine_probe=lambda: None,
                gemini_factory=lambda r: (m, None, FakeLedger())) as c, ThreadPoolExecutor(1) as ex:
        slow = ex.submit(c.post, "/api/ask", headers=H("omar"), json=ASK)
        try:
            assert m.writing.acquire(timeout=20)
            assert "budget" in c.post("/api/ask", headers=H("omar"), json=ASK).json()["fallback"]
        finally:
            m.finish.set()
        assert slow.result().json()["answerer"] == "fake-gemini"


@needs_db
def test_cut_connections_are_replaced_without_an_error():
    with client() as c:
        assert c.get("/api/health").status_code == 200
        with sqdb.connect(sqdb.OWNER_URL, autocommit=True) as conn:
            n = conn.execute("SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
                             "WHERE usename = 'statusquo_app' AND datname = current_database()").fetchone()[0]
        assert n >= 1
        assert [c.get("/api/meetings", headers=H("omar")).status_code for _ in range(5)] == [200] * 5


def test_an_unreachable_database_is_a_503(monkeypatch):
    from statusquo.api import app as api
    monkeypatch.setattr(api, "make_pool", lambda size: sqdb.make_pool("postgresql://x@127.0.0.1:1/x", size, timeout=0.5))
    with client() as c:
        r = c.get("/api/meetings", headers=H("omar"))
        assert r.status_code == 503 and r.headers["retry-after"] and "database" in r.json()["detail"]
        assert c.get("/api/health").status_code == 503


def test_answers_that_finish_together_all_reach_the_cost_log(tmp_path):
    runs = tmp_path / "runs.jsonl"

    def one(i):
        led = Ledger(log_path=tmp_path / "log.jsonl", runs_path=runs)
        led.record("agent", f"q{i}", "m", Usage(input_tokens=10), 0.1)
        return led.close({"person": f"p{i}"})
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(one, range(200)))
    assert {json.loads(x)["person"] for x in runs.read_text().splitlines()} == {f"p{i}" for i in range(200)}


@needs_db
def test_an_approved_ticket_shows_up_in_the_status_chat():
    from statusquo.loader import reset_tickets
    q = {"question": "What is blocking Mobile approvals?", "model": False}
    reset_tickets()
    try:
        with client() as c:
            def apns(**kw):
                a = c.post("/api/ask", headers=H("omar"), json={**q, **kw}).json()
                return a, next(b for b in a["answer"]["blockers"] if "MOB-103" in b["blocked_tickets"])
            assert apns()[1]["ticket"] is None
            d = c.post("/api/meetings/M-standup-mobile-d06/drafts", headers=H("omar"), json={"model": False}).json()["drafts"][0]
            assert d["blocks"] == ["MOB-103"]
            r = c.post(f"/api/drafts/{d['id']}/approve", headers=H("omar"), json={"summary": "Get a new key", "assignee": "jae"})
            key = r.json()["issue"]["key"]
            a, b = apns()
            assert b["ticket"] == key and b["tracked_in_jira"] and f"jira:{key}" in b["citations"]
            assert f"{key} Get a new key (To Do)" in a["answer"]["features"][0]["reason"]
            assert "Get a new key" in a["sources"][f"jira:{key}"]["title"]
            assert apns(as_of="2026-10-20")[1]["ticket"] is None        # it didn't exist yet
            for who in ("grace", "marcus"):                               # outside Mobile approvals
                text = c.post("/api/ask", headers=H(who), json={**q, "question": "What is blocking us?"}).text
                assert key not in text and "Get a new key" not in text
    finally:
        reset_tickets()
