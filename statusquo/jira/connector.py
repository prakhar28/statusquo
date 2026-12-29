"""Jira, as the shared part sees it."""
from __future__ import annotations

from ..connectors import cli
from ..connectors.spec import Spec


def add_args(p) -> None:
    p.add_argument("action", choices=["login", "check", "fill", *cli.SHARED])
    p.add_argument("--setup", action="store_true", help="login: store the administrator's token for `fill`, not the app's")
    p.add_argument("--apply", action="store_true", help="fill: do it (default: only say what it would do)")


def main(args) -> int:
    from .cli import main_jira
    return main_jira(args)


SPEC = Spec("jira", "Jira", replaces_sample=True, holds="tickets", changes="ticket changes", add_args=add_args, main=main)
