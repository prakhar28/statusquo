"""Model clients (Gemini on Vertex, or a local OpenAI-compatible server) with a token and cost ledger.

Every call is appended to data/generation_log.jsonl with its token counts and cost,
and each run's totals go to data/cost_runs.json. A run refuses to start a call
that would take it past MAX_COST_USD.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .config import DATA, SETTINGS, Settings

LOG_PATH = DATA / "generation_log.jsonl"
RUNS_PATH = DATA / "cost_runs.json"


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0  # response tokens, excluding thinking
    thinking_tokens: int = 0
    cached_tokens: int = 0

    def cost(self, s: Settings) -> float:
        billable_in = self.input_tokens - self.cached_tokens + self.cached_tokens * 0.1
        return (billable_in * s.price_input_per_m + (self.output_tokens + self.thinking_tokens)
                * s.price_output_per_m) / 1_000_000


@dataclass
class Ledger:
    settings: Settings = SETTINGS
    log_path: Path = LOG_PATH
    runs_path: Path = RUNS_PATH
    run_id: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6])
    calls: int = 0
    usage: Usage = field(default_factory=Usage)
    cost_usd: float = 0.0
    by_purpose: dict[str, dict[str, float]] = field(default_factory=dict)
    dry_run: bool = False

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def check_budget(self, next_estimate_usd: float = 0.0) -> None:
        if self.cost_usd + next_estimate_usd > self.settings.max_cost_usd:
            raise BudgetExceeded(
                f"run cost ${self.cost_usd:.4f} + next call ~${next_estimate_usd:.4f} would exceed "
                f"MAX_COST_USD=${self.settings.max_cost_usd:.2f}")

    def record(self, purpose: str, artifact: str, model: str, u: Usage, latency_s: float,
               cost_usd: float | None = None) -> float:
        """cost_usd overrides the Flash price, e.g. for embedding calls."""
        c = u.cost(self.settings) if cost_usd is None else cost_usd
        row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "run_id": self.run_id,
               "purpose": purpose, "artifact": artifact, "model": model,
               "input_tokens": u.input_tokens, "output_tokens": u.output_tokens,
               "thinking_tokens": u.thinking_tokens, "cached_tokens": u.cached_tokens,
               "cost_usd": round(c, 6), "latency_s": round(latency_s, 2)}
        with self._lock:
            self.calls += 1
            self.usage.input_tokens += u.input_tokens
            self.usage.output_tokens += u.output_tokens
            self.usage.thinking_tokens += u.thinking_tokens
            self.usage.cached_tokens += u.cached_tokens
            self.cost_usd += c
            p = self.by_purpose.setdefault(purpose, {"calls": 0, "cost_usd": 0.0})
            p["calls"] += 1
            p["cost_usd"] += c
            if not self.dry_run:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a") as fh:
                    fh.write(json.dumps(row) + "\n")
        return c

    def summary(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "calls": self.calls, "input_tokens": self.usage.input_tokens,
                "output_tokens": self.usage.output_tokens, "thinking_tokens": self.usage.thinking_tokens,
                "cost_usd": round(self.cost_usd, 4),
                "by_purpose": {k: {"calls": int(v["calls"]), "cost_usd": round(v["cost_usd"], 4)}
                               for k, v in sorted(self.by_purpose.items())},
                "pricing": {"input_per_m": self.settings.price_input_per_m,
                            "output_per_m": self.settings.price_output_per_m}}

    def close(self, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        s = {**self.summary(), **(extra or {}),
             "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if self.calls and not self.dry_run and self.runs_path.suffix == ".jsonl":
            # One appended line, so requests that finish together can't damage each other's.
            with self.runs_path.open("a") as fh:
                fh.write(json.dumps(s) + "\n")
        elif self.calls and not self.dry_run:
            runs = json.loads(self.runs_path.read_text()) if self.runs_path.exists() else []
            runs.append(s)
            self.runs_path.write_text(json.dumps(runs, indent=2) + "\n")
        return s


class LLM(Protocol):
    def generate_json(self, prompt: str, schema: dict[str, Any], *, model: str, purpose: str,
                      artifact: str, thinking: str | None = None) -> dict[str, Any]: ...


class GeminiClient:
    """Thin wrapper over google-genai on Vertex AI, using Application Default Credentials."""

    def __init__(self, ledger: Ledger, settings: Settings = SETTINGS):
        from google import genai  # imported lazily so offline layers don't need it

        self.genai = genai
        self.ledger = ledger
        self.s = settings
        self.client = genai.Client(vertexai=True, project=settings.project, location=settings.location)

    def generate_json(self, prompt: str, schema: dict[str, Any], *, model: str, purpose: str,
                      artifact: str, thinking: str | None = None) -> dict[str, Any]:
        from google.genai import types

        est = estimate_call_cost(prompt, 1500, self.s)
        self.ledger.check_budget(est)
        cfg = types.GenerateContentConfig(
            temperature=1.0,
            response_mime_type="application/json",
            response_json_schema=schema,
            thinking_config=types.ThinkingConfig(thinking_level=(thinking or self.s.generation_thinking).upper()),
        )
        delay = 4.0
        for attempt in range(5):
            t0 = time.time()
            try:
                resp = self.client.models.generate_content(model=model, contents=prompt, config=cfg)
            except Exception as e:  # retry on rate limits and transient server errors
                msg = str(e)
                if attempt < 4 and any(x in msg for x in ("429", "RESOURCE_EXHAUSTED", "503", "500", "UNAVAILABLE")):
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
            um = resp.usage_metadata
            u = Usage(input_tokens=um.prompt_token_count or 0, output_tokens=um.candidates_token_count or 0,
                      thinking_tokens=um.thoughts_token_count or 0, cached_tokens=um.cached_content_token_count or 0)
            self.ledger.record(purpose, artifact, model, u, time.time() - t0)
            text = resp.text or ""
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                if attempt < 4:
                    continue
                raise
        raise RuntimeError("unreachable")


def no_null_types(schema):
    """Fallback for an endpoint that rejects ["string", "null"]: keep the non-null type."""
    if isinstance(schema, dict):
        out = {k: no_null_types(v) for k, v in schema.items()}
        if isinstance(out.get("type"), list):
            out["type"] = next(t for t in out["type"] if t != "null")
        return out
    if isinstance(schema, list):
        return [no_null_types(x) for x in schema]
    return schema


class LocalModelError(RuntimeError):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.S)
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$")


def _parse_json(text: str) -> Any:
    t = _FENCE.sub("", _THINK.sub("", text or "").strip()).strip()
    return json.loads(t)


def loaded_chat_models(http, base_url: str) -> list[tuple[str, int | None]] | None:
    """(id, context length) of each chat model LM Studio holds in memory, from its native API.
    None if the server has no such API (Ollama, llama.cpp, an older LM Studio). /v1/models
    can't tell: with just-in-time loading it lists every downloaded model."""
    import httpx

    try:
        r = http.get(base_url.removesuffix("/v1") + "/api/v1/models")
        r.raise_for_status()
        return [(i["id"], (i.get("config") or {}).get("context_length"))
                for m in r.json()["models"] if m.get("type") == "llm" for i in m.get("loaded_instances") or []]
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None


class LocalClient:
    """Any OpenAI-compatible chat server on this machine: LM Studio (default
    http://localhost:1234/v1), Ollama, llama.cpp. Free, so every call is logged with its
    token counts and a cost of $0. Structured output uses response_format json_schema,
    which LM Studio enforces with grammar sampling (GGUF) or Outlines (MLX).

    The `model` argument callers pass is a Gemini name; it is ignored here in favour of
    LOCAL_LLM_MODEL, or the first chat model the server has loaded."""

    def __init__(self, ledger: Ledger, settings: Settings = SETTINGS, base_url: str | None = None,
                 model: str | None = None, timeout_s: float | None = None):
        import httpx

        self.ledger = ledger
        self.s = settings
        self.base_url = (base_url or settings.local_base_url).rstrip("/")
        self.http = httpx.Client(timeout=timeout_s or float(os.environ.get("LOCAL_LLM_TIMEOUT_S", "900")))
        self.temperature = float(os.environ.get("LOCAL_LLM_TEMPERATURE", "0.2"))
        self.max_tokens = int(os.environ.get("LOCAL_LLM_MAX_TOKENS", "8192"))
        # Thinking models (Qwen4) can spend the whole token budget thinking, and with a JSON
        # schema LM Studio then puts the JSON in reasoning_content. "none" turns thinking off
        # (measured Dec 20 on qwen/qwen4-35b-a3b); set it empty to send nothing.
        self.reasoning_effort = os.environ.get("LOCAL_LLM_REASONING_EFFORT", "none").strip()
        self._model = model or settings.local_model or None
        self.last_usage = Usage()

    @property
    def model(self) -> str:
        if not self._model:
            loaded = loaded_chat_models(self.http, self.base_url)
            if loaded is None:
                chat = [m["id"] for m in self._get("/models").get("data", []) if "embed" not in m["id"].lower()]
            else:
                chat = [i for i, _ in loaded]
            if not chat:
                raise LocalModelError(f"No chat model is loaded in the server at {self.base_url}. "
                                      "Load one in LM Studio (Developer tab), or set LOCAL_LLM_MODEL.")
            self._model = chat[0]
        return self._model

    def _get(self, path: str) -> dict:
        import httpx

        try:
            r = self.http.get(self.base_url + path)
        except httpx.HTTPError as e:
            raise LocalModelError(f"Can't reach a local model server at {self.base_url} ({type(e).__name__}). "
                                  "In LM Studio: Developer tab > Start Server, and load a model.") from e
        r.raise_for_status()
        return r.json()

    def _post(self, path: str, body: dict) -> dict:
        import httpx

        try:
            r = self.http.post(self.base_url + path, json=body)
        except httpx.TimeoutException as e:
            raise LocalModelError(f"The local model took longer than {self.http.timeout.read}s "
                                  "(raise LOCAL_LLM_TIMEOUT_S, or pick a faster model).") from e
        except httpx.HTTPError as e:
            raise LocalModelError(f"Can't reach a local model server at {self.base_url} ({type(e).__name__}). "
                                  "In LM Studio: Developer tab > Start Server, and load a model.") from e
        if r.status_code >= 400:
            msg = r.text[:500]
            if "context" in msg.lower() and ("length" in msg.lower() or "overflow" in msg.lower() or "exceed" in msg.lower()):
                msg += ("\nThe prompt doesn't fit the model's context window. In LM Studio, reload the model "
                        "with a larger Context Length (32768 or more).")
            raise LocalModelError(f"{r.status_code} from {self.base_url}{path}: {msg}")
        return r.json()

    def generate_json(self, prompt: str, schema: dict[str, Any], *, model: str | None = None, purpose: str,
                      artifact: str, thinking: str | None = None) -> dict[str, Any]:
        used_schema = schema
        last_err: Exception | None = None
        for attempt in range(3):
            body = {"model": self.model, "messages": [{"role": "user", "content": prompt}],
                    "temperature": self.temperature, "max_tokens": self.max_tokens, "stream": False,
                    "response_format": {"type": "json_schema",
                                        "json_schema": {"name": "result", "strict": True, "schema": used_schema}}}
            if self.reasoning_effort:
                body["reasoning_effort"] = self.reasoning_effort
            t0 = time.time()
            try:
                resp = self._post("/chat/completions", body)
            except LocalModelError as e:
                if "schema" in str(e).lower() and used_schema is schema:
                    used_schema = no_null_types(schema)
                    last_err = e
                    continue
                raise
            um = resp.get("usage") or {}
            reasoning = int((um.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
            out_tokens = int(um.get("completion_tokens") or 0)
            u = Usage(input_tokens=int(um.get("prompt_tokens") or 0), output_tokens=max(0, out_tokens - reasoning),
                      thinking_tokens=reasoning)
            self.last_usage = u
            self.ledger.record(purpose, artifact, f"local:{self.model}", u, time.time() - t0, cost_usd=0.0)
            choice = (resp.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            text = msg.get("content") or msg.get("reasoning_content") or ""
            try:
                return _parse_json(text)
            except json.JSONDecodeError as e:
                last_err = e
                if choice.get("finish_reason") == "length":
                    raise LocalModelError(f"The local model stopped at max_tokens={self.max_tokens} before finishing "
                                          "the JSON (raise LOCAL_LLM_MAX_TOKENS).") from e
                continue
        raise LocalModelError(f"no valid JSON from the local model after 3 tries: {last_err}")


def make_client(ledger: Ledger, settings: Settings = SETTINGS):
    """The configured model client: LLM_PROVIDER=local -> LocalClient, else GeminiClient."""
    return LocalClient(ledger, settings) if settings.llm_provider == "local" else GeminiClient(ledger, settings)


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def estimate_call_cost(prompt: str, expected_output_tokens: int, s: Settings = SETTINGS,
                       thinking_ratio: float = 0.5) -> float:
    u = Usage(input_tokens=estimate_tokens(prompt), output_tokens=expected_output_tokens,
              thinking_tokens=int(expected_output_tokens * thinking_ratio))
    return u.cost(s)
