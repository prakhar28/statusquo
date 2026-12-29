"""What a connector says about itself, and the list of connectors.

A connector is off unless STATUSQUO_<NAME>=1. Off, the app is exactly the sample data, which is
what the committed evals measure.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from importlib import import_module
from typing import Callable

MODULES = ("github", "jira", "slack")      # statusquo/<name>/connector.py defines SPEC


class ConfigError(RuntimeError):
    """Something a person has to set or fix. The message says what."""


@dataclass(frozen=True)
class Spec:
    name: str                       # also the source in evidence ids: slack:...
    label: str
    replaces_sample: bool           # its items stand in for the sample data of the same name
    holds: str                      # what an answer lacks before the first read: "tickets"
    changes: str                    # and what it lacks when the last read is old: "ticket changes"
    add_args: Callable              # (argparse parser) -> None
    main: Callable                  # (args) -> exit code
    late_after_s: int = 15 * 60     # an answer says so when the last read is older than this
    needs: str | None = None        # another connector that has to be on too

    def enabled(self) -> bool:
        if not switched_on(self.name):
            return False
        if self.needs and not switched_on(self.needs):
            raise ConfigError(f"STATUSQUO_{self.name.upper()}=1 needs STATUSQUO_{self.needs.upper()}=1: "
                              "the sample data next to them has to be on the same dates")
        return True


def switched_on(name: str) -> bool:
    return os.environ.get(f"STATUSQUO_{name.upper()}", "0").strip().lower() in {"1", "true", "yes", "on"}


def registered() -> list[Spec]:
    return [import_module(f"statusquo.{m}.connector").SPEC for m in MODULES]


def live() -> list[Spec]:
    return [s for s in registered() if s.enabled()]
