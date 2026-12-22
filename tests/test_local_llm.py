"""The local model provider (LM Studio or any OpenAI-compatible server), against a fake server."""
from __future__ import annotations

import json

import httpx
import numpy as np
import pytest

from synth.llm import Ledger, LocalClient, LocalModelError, no_null_types
from statusquo.agent.llm import ANSWER_SCHEMA, LocalAnswerer
from statusquo.embed import LocalEmbedder, make_embedder, HashEmbedder, VertexEmbedder, is_vertex_model


class FakeServer:
    """Answers /v1/models, /v1/chat/completions and /v1/embeddings like LM Studio does."""

    def __init__(self, replies=None, models=("text-embedding-nomic-embed-text-v1.5", "qwen3.6-35b-a3b"),
                 reject_null_schema=False, dim=768):
        self.replies = list(replies or [])
        self.models = models
        self.reject_null_schema = reject_null_schema
        self.dim = dim
        self.requests: list[dict] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": m} for m in self.models]})
        body = json.loads(req.content)
        self.requests.append(body)
        if req.url.path.endswith("/embeddings"):
            vecs = [np.random.default_rng(len(t)).normal(size=self.dim).tolist() for t in body["input"]]
            return httpx.Response(200, json={"data": [{"index": i, "embedding": v} for i, v in enumerate(vecs)],
                                             "usage": {"prompt_tokens": 7 * len(vecs)}})
        if self.reject_null_schema and '"null"' in json.dumps(body["response_format"]):
            return httpx.Response(400, json={"error": "Invalid json_schema: union types not supported"})
        content = self.replies.pop(0)
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1200, "completion_tokens": 300,
                      "completion_tokens_details": {"reasoning_tokens": 100}}})


def client_for(server: FakeServer, tmp_path) -> LocalClient:
    ledger = Ledger(log_path=tmp_path / "log.jsonl", runs_path=tmp_path / "runs.json")
    c = LocalClient(ledger, base_url="http://lm.test/v1")
    c.http = httpx.Client(transport=httpx.MockTransport(server))
    return c


def test_structured_request_and_free_logged_call(tmp_path):
    srv = FakeServer(replies=['{"tickets": []}'])
    c = client_for(srv, tmp_path)
    out = c.generate_json("prompt", {"type": "object"}, model="gemini-3.5-flash", purpose="tickets", artifact="m1")
    assert out == {"tickets": []}
    req = srv.requests[0]
    assert req["model"] == "qwen3.6-35b-a3b"          # first chat model, not the embedding model or a Gemini name
    assert req["response_format"]["type"] == "json_schema"
    assert req["response_format"]["json_schema"]["schema"] == {"type": "object"}
    row = json.loads((tmp_path / "log.jsonl").read_text().splitlines()[0])
    assert row["model"] == "local:qwen3.6-35b-a3b" and row["cost_usd"] == 0
    assert (row["input_tokens"], row["output_tokens"], row["thinking_tokens"]) == (1200, 200, 100)
    assert c.ledger.cost_usd == 0


def test_thinking_and_fences_are_stripped(tmp_path):
    srv = FakeServer(replies=['<think>hmm</think>\n```json\n{"a": 1}\n```'])
    assert client_for(srv, tmp_path).generate_json("p", {}, purpose="x", artifact="y") == {"a": 1}


def test_bad_json_is_retried(tmp_path):
    srv = FakeServer(replies=['{"a": ', '{"a": 2}'])
    assert client_for(srv, tmp_path).generate_json("p", {}, purpose="x", artifact="y") == {"a": 2}


def test_null_union_schema_falls_back(tmp_path):
    srv = FakeServer(replies=['{"summary": "ok"}'], reject_null_schema=True)
    c = client_for(srv, tmp_path)
    assert c.generate_json("p", ANSWER_SCHEMA, purpose="agent", artifact="q")["summary"] == "ok"
    assert srv.requests[-1]["response_format"]["json_schema"]["schema"] == no_null_types(ANSWER_SCHEMA)


def test_no_server_gives_a_clear_error(tmp_path):
    ledger = Ledger(log_path=tmp_path / "log.jsonl", runs_path=tmp_path / "runs.json")
    c = LocalClient(ledger, base_url="http://127.0.0.1:9/v1", timeout_s=2)
    with pytest.raises(LocalModelError, match="Start Server"):
        c.generate_json("p", {}, purpose="x", artifact="y")


def test_no_chat_model_loaded(tmp_path):
    c = client_for(FakeServer(models=("text-embedding-nomic-embed-text-v1.5",)), tmp_path)
    with pytest.raises(LocalModelError, match="No chat model"):
        c.generate_json("p", {}, purpose="x", artifact="y")


def test_local_answerer_uses_the_same_schema(tmp_path):
    ans = {"summary": "s", "features": [], "blockers": [], "stale_tickets": [], "dates": [], "contradictions": []}
    srv = FakeServer(replies=[json.dumps(ans)])
    a = LocalAnswerer(None, client=client_for(srv, tmp_path))
    assert a.answer("prompt", "q1") == ans
    assert a.name == "local:qwen3.6-35b-a3b"
    assert srv.requests[0]["response_format"]["json_schema"]["schema"] == ANSWER_SCHEMA


def test_local_embedder_prefixes_and_dims(tmp_path):
    srv = FakeServer(dim=1024)
    ledger = Ledger(log_path=tmp_path / "log.jsonl", runs_path=tmp_path / "runs.json")
    e = LocalEmbedder(ledger, model="text-embedding-nomic-embed-text-v1.5", dim=768, base_url="http://lm.test/v1")
    e.http = httpx.Client(transport=httpx.MockTransport(srv))
    m = e.embed(["a chunk"] * 20)
    assert m.shape == (20, 768) and np.allclose(np.linalg.norm(m, axis=1), 1, atol=1e-5)
    assert srv.requests[0]["input"][0] == "search_document: a chunk"
    assert len(srv.requests) == 2                       # batches of 16
    e.embed(["status of billing?"], purpose="agent-query")
    assert srv.requests[-1]["input"] == ["search_query: status of billing?"]
    assert ledger.cost_usd == 0


def test_local_embedder_refuses_short_vectors(tmp_path):
    e = LocalEmbedder(Ledger(log_path=tmp_path / "l", runs_path=tmp_path / "r"), model="tiny", dim=768,
                      base_url="http://lm.test/v1")
    e.http = httpx.Client(transport=httpx.MockTransport(FakeServer(dim=384)))
    with pytest.raises(LocalModelError, match="384-dim"):
        e.embed(["x"])


def test_embedder_follows_the_stored_vectors():
    assert isinstance(make_embedder("hash"), HashEmbedder)
    assert is_vertex_model("gemini-embedding-2") and not is_vertex_model("text-embedding-nomic-embed-text-v1.5")
    assert isinstance(make_embedder("text-embedding-nomic-embed-text-v1.5"), LocalEmbedder)
    assert VertexEmbedder is not None


def test_thinking_off_and_json_in_reasoning_content(tmp_path):
    srv = FakeServer(replies=[""])
    c = client_for(srv, tmp_path)

    def handler(req):
        if req.url.path.endswith("/models"):
            return srv(req)
        srv.requests.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "", "reasoning_content": '{"a": 3}'},
                                                      "finish_reason": "stop"}], "usage": {}})
    c.http = httpx.Client(transport=httpx.MockTransport(handler))
    assert c.generate_json("p", {}, purpose="x", artifact="y") == {"a": 3}
    assert srv.requests[0]["reasoning_effort"] == "none"
