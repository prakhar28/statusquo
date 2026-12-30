"""Which model answers a question that needs AI, if one can be used right now.

Whether a question needs AI at all is decided first, from the question (agent/router.py). This
is checked on every such request, so nobody has to tick a box or restart anything:

    LLM_PROVIDER=local    the local model when its server answers, else the rules
    LLM_PROVIDER=gemini   Gemini when STATUSQUO_ALLOW_MODEL=1, credentials exist and the
                          budget isn't used up, else the rules

It never goes from one model to the other. In particular a local model that is switched off
never turns into a Gemini call, so developing can't spend credit by accident.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import asdict, dataclass

from synth.config import SETTINGS

log = logging.getLogger("statusquo.api")
PROBE_TIMEOUT_S = 2.0
MIN_CONTEXT = 16384    # a status question's prompt is about 14k-19k tokens
KEEP_S = {"local": 5.0, "gemini": 60.0}    # how long one check of the provider is trusted
NAMES = {"local": "The local model", "gemini": "Gemini"}


@dataclass(frozen=True)
class EngineStatus:
    active: str            # local | gemini | rules
    label: str             # for the page: "Local model (free)"
    reason: str | None     # why no model is used, when one is configured but can't answer

    def public(self) -> dict:
        return asdict(self)


def probe_local() -> str | None:
    """None if the local server is up with a chat model, else why it can't answer."""
    import httpx

    from synth.llm import loaded_chat_models

    with httpx.Client(timeout=PROBE_TIMEOUT_S) as http:
        try:
            r = http.get(SETTINGS.local_base_url + "/models")
            r.raise_for_status()
            ids = [m["id"] for m in r.json().get("data", [])]
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return "The local model server (LM Studio) isn't running"
        loaded = loaded_chat_models(http, SETTINGS.local_base_url)
    named = SETTINGS.local_model
    if not named and not (loaded if loaded is not None else [i for i in ids if "embed" not in i.lower()]):
        return "LM Studio is running, but no chat model is loaded"
    # The model the client will use: the named one, else the first loaded one.
    ctx = next((c for i, c in loaded or [] if not named or i == named), None)
    if ctx and ctx < MIN_CONTEXT:
        return f"The local model is loaded with a context length of {ctx}; reload it with 32768"
    return None


def probe_gemini() -> str | None:
    """None if there are Google credentials to call Gemini with. Free: no model call."""
    try:
        import google.auth

        google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    except Exception:
        return "Gemini has no Google credentials on this server"
    return None


PROBES = {"local": probe_local, "gemini": probe_gemini}


class Engine:
    """probe is for tests; production checks the configured provider."""

    def __init__(self, allowed: bool, budget_ok, provider: str | None = None, probe=None):
        self.provider = "local" if (provider or SETTINGS.llm_provider) == "local" else "gemini"
        self.allowed, self.budget_ok = allowed, budget_ok
        self.probe = probe or PROBES[self.provider]
        self.lock = threading.Lock()
        self.checked: tuple[float, str | None] | None = None

    @property
    def model_label(self) -> str:
        return "Local model (free)" if self.provider == "local" else "Gemini (costs money)"

    def _problem(self) -> str | None:
        with self.lock:
            if self.checked is None or time.monotonic() - self.checked[0] > KEEP_S[self.provider]:
                self.checked = (time.monotonic(), self.probe())
            return self.checked[1]

    def status(self) -> EngineStatus:
        if not self.allowed:
            return self._rules(None)         # a choice, not a fault: nothing to explain
        if self.provider == "gemini" and not self.budget_ok():
            return self._rules("This server's Gemini budget is used up")
        problem = self._problem()
        return self._rules(problem) if problem else EngineStatus(self.provider, self.model_label, None)

    def failed(self) -> str:
        """The reason shown when a model was picked but didn't finish."""
        return f"{NAMES[self.provider]} couldn't finish"

    @staticmethod
    def _rules(reason: str | None) -> EngineStatus:
        return EngineStatus("rules", "No AI (rules)", reason)


def query_embedder(stored: str, ledger):
    """The embedder for questions, or None to answer without vector search. A question has to
    be embedded by the model that made the stored vectors; when that is the other provider's,
    search is skipped rather than calling it. The checks' own evidence is used either way."""
    from ..embed import is_vertex_model, make_embedder

    if stored != "hash" and is_vertex_model(stored) == (SETTINGS.llm_provider == "local"):
        log.warning("vector search skipped: the database holds %s vectors and LLM_PROVIDER is %s. "
                    "Set EMBED_MODEL to match and run `python -m statusquo db load`.", stored, SETTINGS.llm_provider)
        return None
    return make_embedder(stored, ledger)
