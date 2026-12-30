"""Settings of the Slack connection.

config/connectors.json (committed) says which channels are connected and what each is about:

    "feature:<id>"   every thread is about that feature, plus any other it names
    "team:<id>"      about all of that team's features, plus any other it names
    "named"          only threads that name a feature are kept, tagged with the ones they name

What identifies the workspace is kept with the credential, because the repository is public:

    STATUSQUO_SLACK              1: Slack threads come from the workspace, not from the sample data
    STATUSQUO_SLACK_FILE         the reading app's credential (default ~/.config/statusquo/slack.json;
                                 `slack login` writes it, `slack login --live` adds to it)
    STATUSQUO_SLACK_SAMPLE_BOT   the bot that `slack fill` posted as. Only its messages may say who
                                 wrote them and when. Leave empty when there is no sample data.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

from synth import config as _config  # noqa: F401  (loads config/.env)

from ..connectors.secrets import SECRETS
from ..connectors.spec import ConfigError

PATH = Path(__file__).resolve().parents[2] / "config" / "connectors.json"
CHANNEL_RE = re.compile(r"[a-z0-9_-]{1,80}")
URL_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*(?:\.enterprise)?\.slack\.com/")
SETUP_FILE = SECRETS / "slack_setup.json"


@dataclass(frozen=True)
class Credential:
    token: str
    team: str           # the workspace's id
    url: str            # https://<name>.slack.com/
    user: str           # the bot's user id: who to add to a channel
    live: str = ""      # the app-level token, for the live connection; "": read every minute only

    @property
    def account(self) -> str:
        return self.url.removeprefix("https://").rstrip("/")


def load_channels(world: dict, path: Path | None = None) -> dict[str, frozenset[str]]:
    """Channel name -> the features every thread in it is about; empty for "named"."""
    c = (json.loads((path or PATH).read_text()).get("slack") or {}).get("channels") or {}
    if not c:
        raise ConfigError("connectors.json lists no Slack channels")
    features = {f["id"]: f for f in world["features"]}
    out = {}
    for name, about in c.items():
        kind, _, what = str(about).partition(":")
        if not CHANNEL_RE.fullmatch(name):
            raise ConfigError(f"connectors.json: {name!r} is not a Slack channel name (leave out the #)")
        if kind == "feature" and what in features:
            out[name] = frozenset({what})
        elif kind == "team" and (fs := {i for i, f in features.items() if f["team"] == what and not f.get("connected")}):
            out[name] = frozenset(fs)
        elif about == "named":
            out[name] = frozenset()
        else:
            raise ConfigError(f"connectors.json: #{name} is about {about!r}: use feature:<id>, team:<id> or named")
    return out


def credential_file() -> Path:
    return Path(os.environ.get("STATUSQUO_SLACK_FILE", "").strip() or SECRETS / "slack.json")


def read_credential(path: Path | None = None) -> Credential:
    path = path or credential_file()
    try:
        d = json.loads(path.read_text())
        c = Credential(d["token"], d["team"], d["url"], d["user"], d.get("live") or "")
    except (OSError, ValueError, KeyError, TypeError):
        raise ConfigError(f"no Slack credential in {path}: run `python -m statusquo slack login"
                          f"{' --setup' if path == SETUP_FILE else ''}`") from None
    if not URL_RE.fullmatch(c.url):
        raise ConfigError(f"{path} doesn't hold a Slack workspace's address")
    return c


def sample_bot() -> str | None:
    return os.environ.get("STATUSQUO_SLACK_SAMPLE_BOT", "").strip() or None
