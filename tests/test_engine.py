"""Which engine the server picks, and that a local model never turns into a Gemini call."""
from __future__ import annotations

import dataclasses
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from statusquo.api import engine
from statusquo.api.settings import ApiSettings
from statusquo.embed import HashEmbedder, LocalEmbedder
from synth.config import SETTINGS
from synth.llm import Ledger, LocalClient

NOMIC = "text-embedding-nomic-embed-text-v1.5"


@pytest.fixture
def use(monkeypatch):
    """use(llm_provider="local", ...): the settings the engine sees."""
    def _use(**kw):
        s = dataclasses.replace(SETTINGS, **{"local_model": "", **kw})
        monkeypatch.setattr(engine, "SETTINGS", s)
        return s
    return _use


@pytest.fixture
def lm_studio():
    """A stand-in LM Studio on a real port. pages: path -> JSON body; anything else is 404."""
    pages: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = pages.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.end_headers()
            self.wfile.write(json.dumps(body or {}).encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/v1", pages
    srv.shutdown()
    srv.server_close()


def models(*ids):
    return {"data": [{"id": i} for i in ids]}


def native(*loaded, downloaded=("big-model",)):
    return {"models": [{"type": "llm", "key": k, "loaded_instances": []} for k in downloaded] +
                      [{"type": "embedding", "key": NOMIC, "loaded_instances": [{"id": NOMIC, "config": {"context_length": 2048}}]}] +
                      [{"type": "llm", "key": i, "loaded_instances": [{"id": i, "config": {"context_length": c}}]} for i, c in loaded]}


def test_local_server_off(use):
    use(llm_provider="local", local_base_url="http://127.0.0.1:9/v1")
    s = engine.Engine(True, lambda: True).status()
    assert s.active == "rules" and "isn't running" in s.reason


def test_lm_studio_uses_a_loaded_model_not_just_a_downloaded_one(use, lm_studio, tmp_path):
    url, pages = lm_studio
    use(llm_provider="local", local_base_url=url)
    pages["/v1/models"] = models("big-model", NOMIC)          # just-in-time loading lists every download
    pages["/api/v1/models"] = native()
    assert "no chat model is loaded" in engine.probe_local()
    pages["/api/v1/models"] = native(("qwen", 32768))
    assert engine.probe_local() is None
    c = LocalClient(Ledger(log_path=tmp_path / "l", runs_path=tmp_path / "r"), base_url=url)
    assert c.model == "qwen"
    pages["/api/v1/models"] = native(("qwen", 4096))
    assert "4096" in engine.probe_local()


def test_other_local_servers_have_only_the_openai_list(use, lm_studio):
    url, pages = lm_studio
    use(llm_provider="local", local_base_url=url)
    pages["/v1/models"] = models("llama")
    assert engine.probe_local() is None
    pages["/v1/models"] = models(NOMIC)
    assert "no chat model" in engine.probe_local()


def test_the_check_is_reused_for_a_few_seconds(use):
    use(llm_provider="local")
    calls = []
    e = engine.Engine(True, lambda: True, probe=lambda: calls.append(1))
    assert [e.status().active for _ in range(5)] == ["local"] * 5 and len(calls) == 1


def test_gemini_needs_permission_budget_and_credentials(use):
    use(llm_provider="gemini")
    assert engine.Engine(True, lambda: True, probe=lambda: None).status().active == "gemini"
    assert engine.Engine(False, lambda: True, probe=lambda: None).status().active == "rules"
    assert "budget" in engine.Engine(True, lambda: False, probe=lambda: None).status().reason
    assert engine.Engine(True, lambda: True, probe=lambda: "no credentials").status().reason == "no credentials"


def test_a_local_setup_never_embeds_with_gemini(use):
    use(llm_provider="local")
    assert engine.query_embedder("gemini-embedding-2", None) is None
    assert isinstance(engine.query_embedder(NOMIC, None), LocalEmbedder)
    assert isinstance(engine.query_embedder("hash", None), HashEmbedder)
    use(llm_provider="gemini")
    assert engine.query_embedder(NOMIC, None) is None


@pytest.mark.parametrize("provider,model,gemini,want", [
    ("local", None, None, True), ("local", "0", None, False), ("gemini", None, None, False),
    ("gemini", "1", None, True), ("gemini", None, "1", True), ("gemini", "0", "1", False)])
def test_models_are_on_by_default_only_when_free(monkeypatch, provider, model, gemini, want):
    from statusquo.api import settings as st
    monkeypatch.setattr(st._config, "SETTINGS", dataclasses.replace(SETTINGS, llm_provider=provider))
    for k, v in (("STATUSQUO_ALLOW_MODEL", model), ("STATUSQUO_ALLOW_GEMINI", gemini)):
        monkeypatch.delenv(k, raising=False) if v is None else monkeypatch.setenv(k, v)
    assert ApiSettings().allow_model is want
