"""Permission-filtered retrieval: offline, no model calls."""
from __future__ import annotations

import json
import re

import pytest

from statusquo import evals
from statusquo.access import Viewer, permit
from statusquo.corpus import DATA, Tagger, _sentences, load_corpus
from statusquo.retrieval import REFUSAL, Retriever
from statusquo.store import INDEX, IndexStore, build_index


@pytest.fixture(scope="module")
def corpus():
    return load_corpus()


@pytest.fixture(scope="module")
def r():
    return Retriever()


@pytest.fixture(scope="module")
def report():
    return evals.run()


# ---------------------------------------------------------------- eval set

def test_every_permission_probe_passes(report):
    probes = [q for q in report["questions"] if q["type"] == "permission_probe"]
    assert len(probes) == 23
    bad = [(q["id"], q["problems"]) for q in probes if not q["pass"]]
    assert not bad, bad


def test_every_other_question_is_answerable_and_in_scope(report):
    bad = [(q["id"], q["problems"]) for q in report["questions"] if not q["pass"]]
    assert not bad, bad


def test_sweep_finds_no_leaks(report):
    assert report["sweep"]["items_checked"] > 10_000
    assert report["sweep"]["leaks"] == []


# ---------------------------------------------------------------- the rule itself

def test_access_matches_world(corpus):
    for pid, feats in corpus.world["access"].items():
        assert Viewer.of(corpus, pid).features == frozenset(feats)


def test_unknown_user_sees_nothing(r):
    res = r.retrieve("mallory", "What's going on with everything?")
    assert res.refused and res.evidence == [] and res.prompt_context() == ""


def test_empty_scope_is_never_visible(corpus):
    from statusquo.corpus import Evidence
    e = Evidence("x", "slack", "thread", "2026-10-01", frozenset(), frozenset(), "t", "t")
    assert not permit(Viewer.of(corpus, "elena"), e)


def test_refusal_reveals_nothing(r):
    res = r.retrieve("omar", "Any blockers on Usage-based billing? Is it the Kafka thing?")
    assert res.refused and res.reason == REFUSAL and res.evidence == []
    assert res.prompt_context() == ""
    assert "BILL-" not in json.dumps(res.to_dict())


def test_attendance_does_not_grant_access(r):
    # Omar sat in the director review where Dana reported; he still can't pull Billing.
    res = r.retrieve("omar", "What did Dana say about her features in the director review?")
    assert res.refused


def test_mixed_question_returns_only_the_visible_part(r):
    res = r.retrieve("marcus", "Compare SSO + SCIM provisioning with Offline mode")
    assert not res.refused
    assert res.topic_features == ["sso-scim"]
    assert all(e.scope <= {"sso-scim", "audit-log-export"} for e in res.evidence)
    assert "MOB-" not in res.prompt_context()


def test_designer_gets_only_their_sentences_from_the_director_review(r):
    # Mateo designs Usage-based billing but not Self-serve checkout.
    res = r.retrieve("mateo", "What's the real status of Usage-based billing?")
    ctx = res.prompt_context()
    assert "usage-based billing is also" in ctx.lower()
    assert "self-serve checkout feature is completely on track" not in ctx.lower()


def test_cross_team_blocker_thread_is_director_only(r, corpus):
    # S-007: a Billing dev asks in #team-platform about the Kafka duplicates. It touches
    # both teams, so only someone who sees both (the director) gets it.
    s007 = next(e for e in corpus.items if e.id == "slack:S-007")
    assert "usage-billing" in s007.scope and "sso-scim" in s007.scope
    who = [p["id"] for p in corpus.world["people"] if permit(Viewer.of(corpus, p["id"]), s007)]
    assert who == ["elena"]


def test_as_of_filters_later_evidence(r):
    res = r.retrieve("elena", "What's the real status of Audit log export?", as_of="2026-10-09")
    assert res.evidence and all(e.at[:10] <= "2026-10-09" for e in res.evidence)


def test_prompt_context_is_exactly_the_released_evidence(r):
    res = r.retrieve("zoe", "Give me a status check on Mobile approvals.")
    ctx = res.prompt_context()
    assert ctx.count("<evidence ") == len(res.evidence)
    assert "offline mode is on track" not in ctx.lower()


# ---------------------------------------------------------------- access first, then data

def test_committed_index_is_up_to_date(tmp_path):
    build_index(tmp_path)
    assert (tmp_path / "manifest.json").read_text() == (INDEX / "manifest.json").read_text()
    for f in (tmp_path / "partitions").glob("*.jsonl"):
        assert f.read_text() == (INDEX / "partitions" / f.name).read_text(), f"stale: {f.name}"
    assert len(list((INDEX / "partitions").glob("*.jsonl"))) == len(list((tmp_path / "partitions").glob("*.jsonl")))


def test_refusal_reads_no_evidence_at_all():
    store = IndexStore()
    Retriever(store).retrieve("omar", "Is Usage-based billing on track?")
    assert store.opened == []


def test_request_reads_only_partitions_inside_access():
    store = IndexStore()
    Retriever(store).retrieve("omar", "What's going on this month?")
    assert store.opened
    assert all(set(k.split("+")) <= {"mobile-approvals", "offline-mode"} for k in store.opened)


def test_restricted_partitions_are_never_read(tmp_path):
    """Corrupt every partition Omar may not see. If a request touched one, it would crash."""
    import shutil
    shutil.copytree(INDEX, tmp_path / "index")
    allowed = {"mobile-approvals", "offline-mode"}
    poisoned = 0
    for f in (tmp_path / "index" / "partitions").glob("*.jsonl"):
        if not set(f.stem.split("+")) <= allowed:
            f.write_text("not json, and you should never have opened me\n")
            poisoned += 1
    assert poisoned > 15
    r = Retriever(IndexStore(tmp_path / "index"))
    for q in ["What's going on this month?", "What's the real status of Mobile approvals?",
              "Is Usage-based billing on track?", "What is Priya working on?", "Any blockers on Billing?"]:
        r.retrieve("omar", q)  # must not raise


def test_manifest_holds_no_evidence_text():
    m = json.loads((INDEX / "manifest.json").read_text())
    assert set(m) == {"version", "items", "partitions", "ticket_feature", "person_features"}
    assert "Kafka" not in json.dumps(m) and "APNs" not in json.dumps(m)


# ---------------------------------------------------------------- tagging vs the answer key

def _fact_features(fact: dict, meeting_feature: str | None, corpus, truth_state) -> set[str]:
    feats = set()
    if fact.get("feature"):
        feats.add(fact["feature"])
    for key in fact.get("tickets", []) or []:
        if key in corpus.ticket_feature:
            feats.add(corpus.ticket_feature[key])
    blockers = {b["id"]: b for b in truth_state["blockers"]}
    for ref in fact.get("refs", []):
        if ref in blockers and blockers[ref].get("feature"):
            feats.add(blockers[ref]["feature"])
    if fact.get("kind") == "ticket_assignment" and meeting_feature:
        feats.add(meeting_feature)
    return feats


def test_tagging_never_under_tags_a_planned_fact(corpus):
    """Independent check from the answer key: every planned fact about feature F must
    land in evidence whose scope includes F. For segmented meetings this uses the
    validator's quote of where the fact appears, sentence by sentence."""
    comms = json.loads((DATA / "truth" / "comms.json").read_text())
    state = json.loads((DATA / "truth" / "state.json").read_text())
    items = {e.id: e for e in corpus.items}
    tagger = Tagger(corpus.world, corpus.ticket_feature)
    checked, misses = 0, []

    def norm(s):
        return re.sub(r"\s+", " ", s).strip().lower()

    for m in comms["meetings"]:
        art = json.loads((DATA / "artifacts" / "transcripts" / f"{m['id']}.json").read_text())
        quotes = {q["id"]: q.get("evidence", "") for q in art["validation"]["report"]["required"]}
        segs = [e for e in corpus.items if e.id == f"meeting:{m['id']}" or e.id.startswith(f"meeting:{m['id']}#")]
        for fact in m["facts"]:
            feats = _fact_features(fact, m.get("feature"), corpus, state)
            if not feats:
                continue
            quote = quotes.get(fact["id"], "")
            named = tagger.features(quote)
            if named and not (named & feats):
                continue  # the validator quoted the wrong place (seen once: F-0191)
            for sent in _sentences(quote):
                if len(sent) < 20:
                    continue
                holders = [e for e in segs if norm(sent) in norm(e.text)]
                for e in holders:
                    checked += 1
                    if not feats <= e.scope:
                        misses.append((e.id, fact["id"], sorted(feats), sorted(e.scope), sent[:80]))
    for s in comms["slack"]:
        e = items[f"slack:{s['id']}"]
        for fact in s["facts"]:
            feats = _fact_features(fact, s.get("feature"), corpus, state)
            checked += 1
            if not feats <= e.scope:
                misses.append((e.id, fact["id"], sorted(feats), sorted(e.scope), ""))
    assert checked > 300
    assert not misses, misses[:10]


# ---------------------------------------------------------------- embeddings (no DB, no network)

def test_merged_batch_vectors_are_never_cached(tmp_path, monkeypatch):
    """gemini-embedding-2 returned one vector for a 50-text batch on the first Mac run.
    The embedder must notice, fall back to one text per call, and cache one vector per chunk."""
    import numpy as np
    from types import SimpleNamespace
    from statusquo import embed as E

    calls = []

    class FakeModels:
        def embed_content(self, model, contents, config):
            calls.append(len(contents))
            return SimpleNamespace(embeddings=[SimpleNamespace(values=[float(len(contents))] * 8)],
                                   usage_metadata=None, metadata=None)

    emb = E.VertexEmbedder.__new__(E.VertexEmbedder)
    emb.name, emb.dim, emb.batch = "fake", 8, 50
    emb.client = SimpleNamespace(models=FakeModels())
    emb.ledger = SimpleNamespace(record=lambda *a, **k: 0.0)
    texts = [f"t{i}" for i in range(7)]
    m = emb.embed(texts)
    assert m.shape == (7, 8)
    assert calls[0] == 7 and all(c == 1 for c in calls[1:]) and len(calls) == 8


def test_old_cache_versions_are_ignored(tmp_path):
    import numpy as np
    from statusquo.embed import EmbeddingCache
    np.savez_compressed(tmp_path / "m-8.npz", sha=np.array(["a"]), vec=np.zeros((1, 8), dtype=np.float16))
    assert EmbeddingCache("m", 8, tmp_path).vecs == {}
