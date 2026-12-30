"""API settings, from the environment (config/.env locally, docker-compose.yml in Docker).

    FIREBASE_PROJECT_ID              Firebase project the ID tokens must be issued for.
                                     Locally "demo-statusquo": the demo- prefix means the
                                     emulator never touches a real Google project.
    FIREBASE_AUTH_EMULATOR_HOST      host:port of the Auth emulator, as the API reaches it.
                                     When set, firebase-admin accepts the emulator's unsigned
                                     tokens, so it is only allowed with a demo- project.
    FIREBASE_AUTH_PUBLIC_URL         the emulator as the browser reaches it (http://localhost:9099).
    FIREBASE_API_KEY                 web API key. Any string works against the emulator.
    STATUSQUO_DEMO                   1: seed the 20 demo users and show the "sign in as" list on the sign-in page.
    DEMO_PASSWORD                    the demo users' shared password (local only).
    LLM_PROVIDER                     gemini (default) or local (LM Studio etc., see synth/config.py).
    STATUSQUO_ALLOW_MODEL            1: answers are written by that model whenever it can be used, and by
                                     the rules when it can't (engine.py). 0: always the rules. Unset: 1 for
                                     local, which is free, and 0 for gemini, which costs money.
    STATUSQUO_ALLOW_GEMINI           older name for STATUSQUO_ALLOW_MODEL=1.
    API_MAX_COST_USD                 Gemini spend allowed per API process, then it refuses.
    API_POOL_SIZE                    database connections. One is held only while a query runs, never
                                     while a model is writing.
    API_MAX_MODEL_CALLS              answers a model may be writing at once; above that, the rules
                                     answer. Keep it well under the server's 40 request threads.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from synth import config as _config  # also loads config/.env


def _allow_model() -> bool:
    if os.environ.get("STATUSQUO_ALLOW_MODEL", "").strip():
        return _b("STATUSQUO_ALLOW_MODEL")
    return _b("STATUSQUO_ALLOW_GEMINI") or _config.SETTINGS.llm_provider == "local"


def _b(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class ApiSettings:
    firebase_project: str = field(default_factory=lambda: os.environ.get("FIREBASE_PROJECT_ID", "demo-statusquo"))
    emulator_host: str | None = field(default_factory=lambda: os.environ.get("FIREBASE_AUTH_EMULATOR_HOST") or None)
    public_auth_url: str = field(default_factory=lambda: os.environ.get("FIREBASE_AUTH_PUBLIC_URL", "http://localhost:9099"))
    firebase_api_key: str = field(default_factory=lambda: os.environ.get("FIREBASE_API_KEY", "demo-key"))
    demo: bool = field(default_factory=lambda: _b("STATUSQUO_DEMO", "1"))
    demo_password: str = field(default_factory=lambda: os.environ.get("DEMO_PASSWORD", "kestrel-demo"))
    allow_model: bool = field(default_factory=_allow_model)
    max_cost_usd: float = field(default_factory=lambda: float(os.environ.get("API_MAX_COST_USD", "1.00")))
    pool_size: int = field(default_factory=lambda: int(os.environ.get("API_POOL_SIZE", "4")))
    max_model_calls: int = field(default_factory=lambda: int(os.environ.get("API_MAX_MODEL_CALLS", "16")))
    as_of_default: str = "2026-10-30"
    as_of_min: str = "2026-10-05"

    def check(self) -> None:
        """Refuse configurations that would accept forged tokens or expose demo shortcuts
        outside the local emulator."""
        if self.emulator_host and not self.firebase_project.startswith("demo-"):
            raise RuntimeError("FIREBASE_AUTH_EMULATOR_HOST is set, which accepts unsigned tokens. "
                               "It is only allowed with a demo- project id (e.g. demo-statusquo).")
        if self.demo and not self.emulator_host:
            raise RuntimeError("STATUSQUO_DEMO=1 (shared demo password, 'sign in as' list) needs the Auth emulator.")
