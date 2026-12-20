"""Postgres + pgvector retrieval and the status agent.

Needs a running database (docker compose up -d db). Skipped if there isn't one.
The fixture (re)loads the database from data/: committed vectors if the cache is
complete, the hash embedder if there is no cache.
"""
from __future__ import annotations

from datetime import date

import numpy as np
import pytest

from statusquo import db as sqdb
from statusquo.access import Viewer
from statusquo.agent import checks as C
from statusquo.embed import EmbeddingCache, HashEmbedder, chunks_of
from statusquo.store import IndexStore

pytestmark = pytest.mark.skipif(not sqdb.available(sqdb.OWNER_URL), reason="no Postgres (docker compose up -d db)")


@pytest.fixture(scope="module")
def loaded():
    from statusquo.loader import load
    return load()


@pytest.fixture(scope="module")
def r(loaded):
    from statusquo.db_retrieval import DbRetriever
    return DbRetriever()


@pytest.fixture(scope="module")
def store():
    return IndexStore()


@pytest.fixture(scope="module")
def all_chunks(store):
    return chunks_of(e for k in store.manifest["partitions"] for e in store.load(k))


# ---------------------------------------------------------------- retrieval

def test_retrieval_evals_pass_on_postgres(r):
    from statusquo import evals
    rep = evals.run(r)
    s = rep["summary"]
    assert s["all_questions"]["pass"] == s["all_questions"]["total"] == 52, rep["failures"][:3]
    assert s["sweep_leaks"] == 0


def test_rls_hides_everything_without_a_viewer(r):
    with r.conn.cursor() as cur:
        for t in ("evidence", "chunks", "tickets"):
            cur.execute(f"SELECT count(*) FROM sq.{t}")
            assert cur.fetchone()[0] == 0, t


def test_rls_alone_limits_each_person_to_their_features(r, store, all_chunks):
    """No WHERE clause at all: the policy by itself must return exactly the permitted rows."""
    for p in store.world["people"]:
        v = Viewer.of(store, p["id"])
        expected = sum(1 for c in all_chunks if c.scope <= v.features)
        with sqdb.viewer_session(r.conn, p["id"]) as cur:
            cur.execute("SELECT count(*), bool_and(scope <@ %s) FROM sq.chunks", (sorted(v.features),))
            n, inside = cur.fetchone()
        assert n == expected, p["id"]
        assert inside in (True, None), p["id"]


def test_unknown_user_gets_nothing(r):
    with sqdb.viewer_session(r.conn, "mallory") as cur:
        cur.execute("SELECT count(*) FROM sq.evidence")
        assert cur.fetchone()[0] == 0


def test_vector_search_returns_only_permitted_chunks_and_a_full_top_k(r, store, all_chunks):
    rng = np.random.default_rng(7)
    for p in store.world["people"]:
        v = Viewer.of(store, p["id"])
        for f in sorted(v.features):
            q = rng.standard_normal(768).astype(np.float32)
            hits = r.search(v, q, {f}, "2026-10-30", k=10)
            assert all(set(h["scope"]) <= v.features for h in hits)
            assert all(f in h["scope"] for h in hits)
            permitted = sum(1 for c in all_chunks if c.scope <= v.features and f in c.scope and c.day <= "2026-10-30")
            assert len(hits) == min(10, permitted), (p["id"], f)


def test_search_for_a_hidden_feature_returns_nothing(r, store):
    v = Viewer.of(store, "zoe")  # designer: not on billing
    assert "usage-billing" not in v.features
    assert r.search(v, np.ones(768, dtype=np.float32), {"usage-billing"}, None) == []


def test_refusal_sends_no_query(r):
    q0 = r.queries
    res = r.retrieve("omar", "Is usage-based billing on track?")
    assert res.refused and not res.evidence and r.queries == q0


# ---------------------------------------------------------------- agent

@pytest.fixture(scope="module")
def agent_report(loaded):
    from statusquo.agent import evals as agent_evals
    return agent_evals.run(model=False)


def test_rules_baseline_scores(agent_report):
    s = agent_report["summary"]
    assert s["refusals"]["pass"] == s["refusals"]["total"] == 17
    assert s["refusals"]["db_queries"] == 0
    assert s["citations_valid"]["pass"] == s["citations_valid"]["total"]
    assert s["leak_guard_hits"] == 0
    assert s["traps_caught"]["pass"] == s["traps_caught"]["total"]
    assert s["questions"]["pass"] == s["questions"]["total"] == 18


class _Forger:
    """An answerer that cites evidence the asker never got and names a hidden feature."""
    name = "forger"

    def __init__(self, text=""):
        self.text = text

    def answer(self, prompt, artifact):
        return {"summary": "ok " + self.text, "features": [], "stale_tickets": [], "dates": [], "contradictions": [],
                "blockers": [{"feature": "mobile-approvals", "summary": "x", "status": "active", "tracked_in_jira": False,
                              "citations": ["slack:S-005", "meeting:M-standup-mobile-d06#L4-L5"]}]}


def test_verify_drops_citations_the_asker_was_not_given(r):
    from statusquo.agent.graph import StatusAgent
    s = StatusAgent(r, _Forger(), HashEmbedder()).ask("omar", "Status of Mobile approvals?")
    assert s["verify"]["dropped_citations"] == 1          # slack:S-005 is a billing thread
    assert s["answer"]["blockers"][0]["citations"] == ["meeting:M-standup-mobile-d06#L4-L5"]


def test_verify_withholds_an_answer_that_names_a_hidden_feature(r):
    from statusquo.agent.graph import StatusAgent
    s = StatusAgent(r, _Forger("also usage-based billing is late"), HashEmbedder()).ask("omar", "Status of Mobile approvals?")
    assert s["verify"]["guard_hits"]
    assert "withheld" in s["answer"]["summary"]


def test_agent_never_puts_restricted_text_in_the_prompt(r, store):
    from statusquo.agent.graph import StatusAgent
    from statusquo.corpus import Tagger

    class Capture(_Forger):
        def answer(self, prompt, artifact):
            self.prompt = prompt
            return super().answer(prompt, artifact)

    tagger = Tagger(store.world, store.ticket_feature)
    for asker, q in [("omar", "What's slowing Mobile down this week?"), ("zoe", "Status of SSO?"),
                     ("grace", "What's blocking the Billing team right now?")]:
        cap = Capture()
        StatusAgent(r, cap, HashEmbedder()).ask(asker, q)
        v = Viewer.of(store, asker)
        hidden = {f for _, f in tagger.matches(cap.prompt)} - v.features
        assert not hidden, (asker, hidden)


# ---------------------------------------------------------------- pure helpers (no DB needed, kept here for locality)

def test_working_days():
    assert C.working_days_between(date(2026, 10, 8), date(2026, 10, 30)) == 16
    assert C.add_working_days(date(2026, 10, 30), 1) == date(2026, 11, 2)


def test_embedding_cache_round_trip(tmp_path, all_chunks):
    cache = EmbeddingCache("hash", 768, tmp_path)
    some = all_chunks[:20]
    m = HashEmbedder().embed([c.text for c in some])
    cache.add(some, m)
    cache.save()
    again = EmbeddingCache("hash", 768, tmp_path)
    assert not again.missing(some)
    assert np.allclose(again.get(some[0]), m[0], atol=1e-3)
