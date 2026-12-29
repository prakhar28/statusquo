"""The commands every connector has."""
from __future__ import annotations

import json
import sys
from typing import Callable

from .http import ConnectorError
from .spec import ConfigError
from .sync import ensure_schema, forget, sync

SHARED = {"sync": "one complete read", "run": "the background worker", "forget": "drop the local copy"}


def handle(connector: str, label: str, action: str, source: Callable, run: Callable, forget_more: Callable | None = None) -> int:
    """source() builds the Source; run() is the worker."""
    if action == "forget":
        ensure_schema()
        forget(connector)
        if forget_more:
            forget_more()
        print(f"Removed the local copy of what was read from {label}. Nothing in {label} changed.")
        return 0
    if action == "run":
        return run()
    ensure_schema()
    rep = sync(source())
    print(json.dumps(rep), flush=True)
    return 0 if rep["ok"] else 1


def stopped(e: ConfigError | ConnectorError) -> int:
    print(f"Stopped: {e}", file=sys.stderr)
    return 1
