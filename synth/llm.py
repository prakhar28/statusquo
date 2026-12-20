"""Gemini client with a token and cost ledger.

Every call is appended to data/generation_log.jsonl with its token counts and cost,
and each run's totals go to data/cost_runs.json. A run refuses to start a call
that would take it past MAX_COST_USD.
"""
from __future__ import annotations

import json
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
        if self.calls and not self.dry_run:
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


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def estimate_call_cost(prompt: str, expected_output_tokens: int, s: Settings = SETTINGS,
                       thinking_ratio: float = 0.5) -> float:
    u = Usage(input_tokens=estimate_tokens(prompt), output_tokens=expected_output_tokens,
              thinking_tokens=int(expected_output_tokens * thinking_ratio))
    return u.cost(s)
