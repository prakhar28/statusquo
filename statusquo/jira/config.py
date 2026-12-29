"""Settings of the Jira connection.

config/connectors.json (committed) says which Jira projects are connected and which team owns
each. What identifies the site comes from the environment, because the repository is public:

    STATUSQUO_JIRA              1: tickets come from Jira, and approving a draft creates one there
    STATUSQUO_JIRA_SITE         https://<name>.atlassian.net
    STATUSQUO_JIRA_TOKEN_FILE   file holding the service account's API token
                                (default ~/.config/statusquo/jira_token; `jira login` writes it)

The fill script uses a second credential, an administrator's own short-lived token
(~/.config/statusquo/jira_setup.json), which the running app never sees.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from synth import config as _config  # noqa: F401  (loads config/.env)

from ..connectors.secrets import SECRETS, save_secret  # noqa: F401
from ..connectors.spec import ConfigError, switched_on

PATH = Path(__file__).resolve().parents[2] / "config" / "connectors.json"
SITE_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.atlassian\.net")
KEY_RE = re.compile(r"[A-Z][A-Z0-9]{1,9}")


@dataclass(frozen=True)
class JiraSource:
    projects: dict[str, str]                # Jira project key -> team id
    owner_field: str = "Owner"              # text field with the owner's name, for owners without a Jira account
    estimate_field: str = "Estimate (days)"
    created_field: str = "Original created"     # date field: when an imported ticket was really first created
    # date field: when an imported ticket was really last worked on. Written once the import is finished with the
    # ticket: every change up to that moment is the import's own.
    last_activity_field: str = "Original last activity"

    @property
    def field_names(self) -> tuple[str, ...]:
        return self.owner_field, self.estimate_field, self.created_field, self.last_activity_field


def enabled() -> bool:
    return switched_on("jira")


def load_source(world: dict, path: Path | None = None) -> JiraSource:
    c = json.loads((path or PATH).read_text()).get("jira") or {}
    s = JiraSource(dict(c.get("projects", {})), c.get("owner_field", "Owner"), c.get("estimate_field", "Estimate (days)"),
                   c.get("created_field", "Original created"), c.get("last_activity_field", "Original last activity"))
    teams = {t["id"] for t in world["teams"]}
    for key, team in s.projects.items():
        if not KEY_RE.fullmatch(key):
            raise ConfigError(f"connectors.json: {key!r} is not a Jira project key")
        if team not in teams:
            raise ConfigError(f"connectors.json: unknown team {team!r}")
    if not s.projects:
        raise ConfigError("connectors.json lists no Jira projects")
    return s


def site() -> str:
    s = os.environ.get("STATUSQUO_JIRA_SITE", "").strip().rstrip("/")
    if not SITE_RE.fullmatch(s):
        raise ConfigError("set STATUSQUO_JIRA_SITE to your Jira address, like https://name.atlassian.net")
    return s


def token_file() -> Path:
    return Path(os.environ.get("STATUSQUO_JIRA_TOKEN_FILE", "").strip() or SECRETS / "jira_token")


def setup_file() -> Path:
    return SECRETS / "jira_setup.json"


def read_token() -> str:
    try:
        t = token_file().read_text().strip()
    except OSError:
        t = ""
    if not t:
        raise ConfigError(f"no Jira token in {token_file()}: run `python -m statusquo jira login`")
    return t


def read_setup() -> tuple[str, str]:
    """(email, token) of the administrator who runs the fill script."""
    try:
        d = json.loads(setup_file().read_text())
        return d["email"], d["token"]
    except (OSError, ValueError, KeyError):
        raise ConfigError(f"no setup credential in {setup_file()}: run `python -m statusquo jira login --setup`") from None
