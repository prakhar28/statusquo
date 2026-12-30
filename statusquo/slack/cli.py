"""`python -m statusquo slack ...`. Tokens are typed at a hidden prompt, so they are never in a
chat, a command line or the shell history."""
from __future__ import annotations

import getpass
import json

from ..connectors import cli
from ..connectors.secrets import save_secret
from ..connectors.spec import ConfigError
from ..store import IndexStore
from .client import READ, READ_SCOPES, SETUP, SETUP_SCOPES, SlackClient, SlackError
from .config import SETUP_FILE, URL_RE, credential_file, load_channels, read_credential, sample_bot
from .live import works


def main_slack(args) -> int:
    try:
        if args.action == "login":
            if args.setup and args.live:
                raise ConfigError("--live is for the reading app: leave out --setup")
            return login_live() if args.live else login(args.setup)
        if args.action == "check":
            return check()
        if args.action == "fill":
            from .fill import main_fill
            return main_fill(args.apply)
        from . import sync as S
        return cli.handle("slack", "Slack", args.action, S.Workspace.from_env, S.run)
    except (ConfigError, SlackError) as e:
        return cli.stopped(e)


def login(setup: bool) -> int:
    token = getpass.getpass("Paste the app's Bot User OAuth Token (it won't show): ").strip()
    if not token.startswith("xoxb-"):
        raise ConfigError(f"received {len(token)} characters that don't start with xoxb-, so nothing was saved. "
                          "The Bot User OAuth Token is on the app's OAuth & Permissions page.")
    c = SlackClient(token, SETUP if setup else READ)
    try:
        who = c.call("POST", "/auth.test")
    finally:
        c.close()
    if not URL_RE.fullmatch(who.get("url", "")):
        raise ConfigError("Slack named a workspace address this doesn't recognise, so nothing was saved")
    want = SETUP_SCOPES if setup else READ_SCOPES
    if missing := want - c.scopes:
        raise ConfigError(f"the app lacks {', '.join(sorted(missing))}, so nothing was saved: add them, install it again, "
                          "and paste the new token")
    path = SETUP_FILE if setup else credential_file()
    d = {"token": token, "team": who["team_id"], "url": who["url"], "user": who["user_id"]}
    if not setup and (live := _live_token(who["team_id"], who["user_id"])):      # the same app: keep its other token
        d["live"] = live
    save_secret(path, json.dumps(d))
    print(f"Works on {who['url']}. Saved to {path}, readable only by you.")
    if extra := c.scopes - want:
        print(f"  - the app can also {', '.join(sorted(extra))}, which this doesn't need: remove those")
    return 0


def _live_token(team: str, user: str) -> str:
    try:
        c = read_credential()
    except ConfigError:
        return ""
    return c.live if (c.team, c.user) == (team, user) else ""


def login_live() -> int:
    c = read_credential()
    token = getpass.getpass("Paste the app-level token (it won't show): ").strip()
    if not token.startswith("xapp-"):
        raise ConfigError(f"received {len(token)} characters that don't start with xapp-, so nothing was saved. "
                          "The app-level token is on the app's Basic Information page.")
    works(token)
    save_secret(credential_file(), json.dumps({"token": c.token, "team": c.team, "url": c.url, "user": c.user, "live": token}))
    print(f"Slack accepted it. Saved to {credential_file()}, readable only by you. Restart the slack-sync worker to use it.")
    return 0


def check() -> int:
    """Can the reading app do its job, and can it do more than it should?"""
    from ..story_dates import shift_from_env
    from .fill import posted_shift
    from .sync import Workspace
    store, cred = IndexStore(sources=[]), read_credential()
    channels = load_channels(store.world)
    c = SlackClient(cred.token)
    try:
        ws = Workspace(c, cred, channels, store, sample_bot())
        can, notes = ws.readable()
        ok = not notes
        for x in can:
            print(f"  ✓ #{x['name']}")
        for n in notes:
            print(f"  ✗ {n}")
        if extra := c.scopes - READ_SCOPES:
            print(f"  - the app can also {', '.join(sorted(extra))}, which it doesn't need")
        if cred.live:
            try:
                works(cred.live)
                print("  ✓ live connection: new messages are read as they are posted")
            except SlackError as e:
                ok = False
                print(f"  ✗ live connection: {e}")
        else:
            print("  - no live connection: new messages are read within a minute (`slack login --live` changes that)")
        found = posted_shift(c, can) if can else None
        if found:
            bot, moved = found
            if bot != sample_bot():
                ok = False
                print(f"  ✗ the sample messages were posted by {bot}: put STATUSQUO_SLACK_SAMPLE_BOT={bot} in config/.env")
            if moved != (here := shift_from_env(jira=True).days):
                ok = False
                print(f"  ✗ the sample messages were moved by {moved} days and the meetings by {here}: "
                      "fill an empty workspace again, or change STATUSQUO_STORY_SHIFT_DAYS back")
    finally:
        c.close()
    print("Ready." if ok else "Not ready.")
    return 0 if ok else 1
