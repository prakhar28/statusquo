"""GitHub, as the shared part sees it."""
from __future__ import annotations

import json

from ..connectors import cli
from ..connectors.http import ConnectorError
from ..connectors.spec import ConfigError, Spec


def add_args(p) -> None:
    p.add_argument("action", choices=list(cli.SHARED))
    p.add_argument("--every", type=int, default=None, help="seconds between reads, 60 or more (run: default 1800)")


def main(args) -> int:
    from ..connectors.sync import run
    from .sync import connected, sync
    if args.every is not None and args.every < 60:
        return cli.stopped(ConfigError("--every must be 60 or more"))
    try:
        if args.action == "sync" and args.every is None:
            rep = sync()
            print(json.dumps(rep), flush=True)
            return 0 if all(r["ok"] for r in rep) else 1
        return cli.handle("github", "GitHub", "run" if args.action == "sync" else args.action, lambda: None,
                          lambda: run(connected(), full_every_s=args.every or 1800))
    except (ConfigError, ConnectorError) as e:
        return cli.stopped(e)


# Its repositories are features of their own, next to the sample company's. Read every 30 minutes, and
# each answer about one shows when, so there is no separate warning.
SPEC = Spec("github", "GitHub", replaces_sample=False, holds="repositories", changes="changes", add_args=add_args, main=main, late_after_s=2 * 3600)
