"""Settings, read from config/.env (git-ignored) with defaults from .env.example."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"

try:  # python-dotenv is optional for the offline layers
    from dotenv import load_dotenv

    load_dotenv(ROOT / "config" / ".env")
except ImportError:  # pragma: no cover
    pass


def _f(name: str, default: str) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    project: str = os.environ.get("GOOGLE_CLOUD_PROJECT", "statusquo-518219")
    location: str = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
    model: str = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
    validator_model: str = os.environ.get(
        "GEMINI_VALIDATOR_MODEL", os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
    )
    # Thinking tokens bill as output. Writing dialogue needs almost none; the checker needs a little.
    generation_thinking: str = os.environ.get("GEMINI_GENERATION_THINKING", "minimal")
    validator_thinking: str = os.environ.get("GEMINI_VALIDATOR_THINKING", "low")
    price_input_per_m: float = _f("PRICE_INPUT_PER_M", "1.50")
    price_output_per_m: float = _f("PRICE_OUTPUT_PER_M", "9.00")
    max_cost_usd: float = _f("MAX_COST_USD", "6.00")
    seed: int = int(os.environ.get("SYNTH_SEED", "20261005"))
    # Which model answers: "gemini" (Vertex, costs money) or "local" (any OpenAI-compatible
    # server on this machine, e.g. LM Studio; free, logged with $0 cost).
    llm_provider: str = os.environ.get("LLM_PROVIDER", "gemini").strip().lower()
    local_base_url: str = os.environ.get("LOCAL_LLM_BASE_URL", "http://localhost:1234/v1").rstrip("/")
    local_model: str = os.environ.get("LOCAL_LLM_MODEL", "")   # empty: the first chat model the server has loaded


SETTINGS = Settings()
