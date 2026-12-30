"""Slack, as the shared part sees it."""
from __future__ import annotations

from ..connectors import cli
from ..connectors.spec import Spec


def add_args(p) -> None:
    p.add_argument("action", choices=["login", "check", "fill", *cli.SHARED])
    p.add_argument("--setup", action="store_true", help="login: store the setup app's token for `fill`, not the reading app's")
    p.add_argument("--live", action="store_true", help="login: add the reading app's app-level token (xapp-), so new messages arrive at once")
    p.add_argument("--apply", action="store_true", help="fill: do it (default: only say what it would do)")


def main(args) -> int:
    from .cli import main_slack
    return main_slack(args)


SPEC = Spec("slack", "Slack", replaces_sample=True, holds="Slack messages", changes="newer messages", add_args=add_args, main=main,
            needs="jira")
