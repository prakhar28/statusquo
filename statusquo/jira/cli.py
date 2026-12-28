"""`python -m statusquo jira ...`. Tokens are typed at a hidden prompt, so they are never in a
chat, a command line or the shell history."""
from __future__ import annotations

import getpass
import json
import sys

from ..db import OWNER_URL, connect
from ..store import IndexStore
from ..story_dates import shift_from_env
from .client import DELIVER, SETUP, JiraClient, JiraError
from .config import ConfigError, load_source, read_token, save_secret, setup_file, site, token_file

NEEDS = {"BROWSE_PROJECTS": "see tickets", "CREATE_ISSUES": "create tickets", "LINK_ISSUES": "link tickets"}


def main_jira(args) -> int:
    try:
        if args.action == "login":
            return login(args.setup)
        if args.action == "check":
            return check()
        if args.action == "fill":
            from .fill import main_fill
            return main_fill(args.apply)
        from . import sync as S
        if args.action == "forget":
            with connect(OWNER_URL) as db:
                S.ensure_schema(db)
            S.forget()
            print("Removed the local copy of Jira's tickets. Nothing in Jira changed.")
            return 0
        return S.run() if args.action == "run" else S.main_sync()
    except (ConfigError, JiraError) as e:
        print(f"Stopped: {e}", file=sys.stderr)
        return 1


def login(setup: bool) -> int:
    where = site()
    email = input("Email of your own Atlassian account: ").strip() if setup else None
    token = getpass.getpass("Paste the token (it won't show): ").strip()
    if not token or (setup and not email):
        raise ConfigError("nothing was entered, so nothing was saved")
    c = JiraClient(where, SETUP if setup else DELIVER, token, email)
    try:
        c.call("GET", "/field")           # a wrong token stops here, before it is saved
    except JiraError as e:
        if e.status == 401:
            raise ConfigError(f"{e}\n{_why_rejected(c, token, email)}") from None
        raise
    finally:
        c.close()
    path = setup_file() if setup else token_file()
    save_secret(path, json.dumps({"email": email, "token": token}) if setup else token)
    # Atlassian answers that request even for a made-up service account token, so only `check` proves one.
    print(f"Works on {where}. Saved to {path}, readable only by you." if setup else
          f"Saved to {path}, readable only by you. Run `python -m statusquo jira check` to see whether it works.")
    return 0


def _why_rejected(c: JiraClient, token: str, email: str | None) -> str:
    """What to do next, without showing any of the token."""
    odd = " It has a space or line break inside, so the copy went wrong." if len(token.split()) > 1 else ""
    got = f"Received {len(token)} characters.{odd}"
    if email and c.works_without_scopes():
        return (f"{got} This is a plain token, made with \"Create API token\". Make one with \"Create API token with "
                "scopes\" instead, choose Jira, and tick the scopes in the README.")
    if email:
        return (f"{got} The email must be the account that made the token. A token of a service account goes in "
                "`jira login` without --setup.")
    return f"{got} This must be the service account's token. Your own goes in `jira login --setup`."


def check() -> int:
    """The app's credential: can it do its job, and can it do more than it should?"""
    from .fill import filled_shift
    source = load_source(IndexStore(sources=[]).world)
    c = JiraClient(site(), DELIVER, read_token())
    ok = True
    try:
        names = [f["name"] for f in c.call("GET", "/field")]
        for want in source.field_names[:2]:
            if want not in names:
                print(f"  - no field named {want!r}: that detail will go into the description")
        for p in source.projects:
            try:
                c.call("GET", f"/project/{p}")
                have = c.call("GET", "/mypermissions", {"projectKey": p, "permissions": ",".join(NEEDS)})["permissions"]
            except JiraError as e:
                ok = False
                print(f"  ✗ {p}: {e}")
                continue
            missing = [v for k, v in NEEDS.items() if not have.get(k, {}).get("havePermission")]
            ok &= not missing
            print(f"  ✗ {p}: the account can't {', '.join(missing)}" if missing else f"  ✓ {p}: can {', '.join(NEEDS.values())}")
        moved = filled_shift(c, source) if ok else None
        if moved is not None and moved != (here := shift_from_env(jira=True).days):
            ok = False
            print(f"  ✗ the sample tickets were moved by {moved} days and the meetings by {here}: "
                  f"put STATUSQUO_STORY_SHIFT_DAYS={moved} in config/.env")
        glob = c.call("GET", "/mypermissions", {"permissions": "ADMINISTER"})["permissions"]
        if glob.get("ADMINISTER", {}).get("havePermission"):
            print("  - the account is a Jira administrator, which the app doesn't need: set its Jira Administration role to None")
    finally:
        c.close()
    print("Ready." if ok else "Not ready.")
    return 0 if ok else 1
