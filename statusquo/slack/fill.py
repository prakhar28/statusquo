"""Put the fictional company's Slack into an empty workspace.

    python -m statusquo slack fill              says what it would do
    python -m statusquo slack fill --apply      does it, about one message a second

It uses a second app (`slack login --setup`), which can create channels and post under any name.
Remove that app from the workspace afterwards: the running app never needs it.

Slack stamps a message with the time it was posted. So each one carries who said it and when in its
metadata, and the reader believes that from this one bot only (STATUSQUO_SLACK_SAMPLE_BOT). Dates
move by the same weeks as the Jira tickets. Running it again posts only what is missing.
"""
from __future__ import annotations

import html
import json
import re
from datetime import date

from ..connectors.spec import ConfigError
from ..corpus import DATA
from ..store import IndexStore
from ..story_dates import move_stamp, move_text, shift_from_env
from .client import SETUP, SlackClient, SlackError
from .config import SETUP_FILE, load_channels, read_credential
from .items import SAMPLE

GAP_S = 1.1                 # Slack allows about one message a second in a channel


def escaped(text: str) -> str:
    """As Slack wants it: &, < and > escaped, except around a link."""
    return re.sub(r"&lt;(https?://[^\s<>]+?)&gt;", r"<\1>", html.escape(text, quote=False))


def _marks(messages: list[dict]) -> list[tuple[dict, dict]]:
    """(message, its payload) for the sample's own messages."""
    return [(m, m["metadata"]["event_payload"]) for m in messages if (m.get("metadata") or {}).get("event_type") == SAMPLE]


def posted_shift(c: SlackClient, channels: list[dict]) -> tuple[str, int] | None:
    """(the bot that posted the sample, how many days it was moved). None: there is no sample."""
    for ch in channels:
        for m, p in _marks(c.history(ch["id"])):
            if m.get("bot_id"):
                return m["bot_id"], int(p.get("shift", 0))
    return None


class Fill:
    def __init__(self, client: SlackClient, channels: dict, world: dict, reader: str, shift_days: int, store: IndexStore, say=print):
        """reader: the reading app's user id, which is added to every channel."""
        from datetime import timedelta
        self.c, self.channels, self.reader, self.say = client, list(channels), reader, say
        self.shift = timedelta(days=shift_days)
        self.names = {p["id"]: p["name"] for p in world["people"]}
        self.ids = {n: i for i, n in self.names.items()}
        targets = {f["id"]: date.fromisoformat(f["target_date"]) for f in world["features"] if f.get("target_date")}
        scope = {e.id: e.scope for k in store.manifest["partitions"] for e in store.load(k) if e.source == "slack"}
        self.threads = []
        for p in sorted((DATA / "artifacts" / "slack").glob("*.json")):
            s = json.loads(p.read_text())
            mine = [targets[f] for f in scope.get(f"slack:{s['id']}", ()) if f in targets]
            said = date.fromisoformat(s["start"][:10])
            self.threads.append({"id": s["id"], "channel": s["channel"].lstrip("#"), "start": s["start"], "messages": [
                {"person": self._id(m["user"]), "at": move_stamp(m["ts"], self.shift), "text": move_text(m["text"], said, self.shift, mine)}
                for m in s["content"]["messages"]]})
        self.threads.sort(key=lambda t: t["start"])
        if other := {t["channel"] for t in self.threads} - set(self.channels):
            raise ConfigError(f"connectors.json doesn't list {', '.join(sorted(other))}, which the sample posts in")

    def _id(self, who: str) -> str:
        return who if who in self.names else self.ids[who]

    def look(self) -> tuple[dict[str, dict], dict[str, dict[tuple[str, int], str]]]:
        """(channels that exist, what is already posted: channel -> (thread, number) -> ts). Raises if a
        channel holds something that isn't ours."""
        there = {c["name"]: c for c in self.c.public_channels()}
        have, done = {}, {}
        for name in self.channels:
            if not (ch := there.get(name)):
                continue
            if not ch.get("is_member"):
                raise ConfigError(f"#{name} already exists and wasn't made by this script. Use an empty workspace, or rename it.")
            have[name], done[name] = ch, {}
            for m in self.c.history(ch["id"]):
                for x, p in _marks(self.c.replies(ch["id"], m["ts"]) if m.get("reply_count") else [m]):
                    if int(p["shift"]) != self.shift.days:
                        raise ConfigError(f"#{name} was filled with dates moved by {p['shift']} days, and now it is {self.shift.days}")
                    done[name][p["thread"], int(p["n"])] = x["ts"]
        return have, done

    def plan(self) -> list[str]:
        have, done = self.look()
        new = [n for n in self.channels if n not in have]
        todo = sum(len(t["messages"]) for t in self.threads) - sum(map(len, done.values()))
        return [f"create {len(new)} channels: {', '.join('#' + n for n in new) or 'none'}", f"add the reading app to all {len(self.channels)}",
                f"post {todo} messages in {len(self.threads)} threads, dates moved by {self.shift.days} days (about {todo * GAP_S / 60:.0f} minutes)"]

    def apply(self) -> dict:
        me = self.c.call("POST", "/auth.test")
        have, done = self.look()
        for n in self.channels:
            if n not in have:
                have[n] = self.c.call("POST", "/conversations.create", body={"name": n})["channel"]
                done[n] = {}
            try:
                self.c.call("POST", "/conversations.invite", body={"channel": have[n]["id"], "users": self.reader})
            except SlackError as e:
                if e.code != "already_in_channel":
                    raise
        self.say(f"{len(self.channels)} channels ready")
        posted = 0
        for t in self.threads:
            ch, mine = have[t["channel"]]["id"], done[t["channel"]]
            for n, m in enumerate(t["messages"]):
                if (t["id"], n) in mine:
                    continue
                r = self.c.call("POST", "/chat.postMessage", body={
                    "channel": ch, "text": escaped(m["text"]), "username": self.names[m["person"]], "unfurl_links": False, "unfurl_media": False,
                    **({"thread_ts": mine[t["id"], 0]} if n else {}),
                    "metadata": {"event_type": SAMPLE, "event_payload": {
                        "thread": t["id"], "n": n, "person": m["person"], "at": m["at"], "shift": self.shift.days}}})
                mine[t["id"], n] = r["ts"]
                posted += 1
                if posted % 25 == 0:
                    self.say(f"  {posted} messages posted")
                self.c.pause(GAP_S)
        return {"channels": len(self.channels), "threads": len(self.threads), "posted": posted, "shift_days": self.shift.days, "bot": me["bot_id"]}


def main_fill(apply: bool) -> int:
    store = IndexStore(sources=[])
    reader, cred = read_credential(), read_credential(SETUP_FILE)
    if reader.team != cred.team:
        raise ConfigError("the two apps are in different workspaces")
    c = SlackClient(cred.token, SETUP)
    try:
        fill = Fill(c, load_channels(store.world), store.world, reader.user, shift_from_env(jira=True).days, store)
        if not apply:
            print(f"On {cred.url} this would:")
            print("\n".join(f"  - {x}" for x in fill.plan()))
            print("Nothing was changed. Add --apply to do it.")
            return 0
        rep = fill.apply()
        print(json.dumps(rep, indent=2))
        print(f"Put this line in config/.env, then remove the setup app from the workspace:\n    STATUSQUO_SLACK_SAMPLE_BOT={rep['bot']}")
        return 0
    finally:
        c.close()
