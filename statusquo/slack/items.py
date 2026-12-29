"""Slack JSON -> threads, tagged like every other source.

Scope is what the channel is about (config.py) plus any feature the thread names (corpus.Tagger).
A thread with neither isn't kept. Over-tagging hides; it never leaks.

A thread is one item, as in the sample data, with one line for each message:
    2026-12-28T10:03:00-05:00 Omar Haddad: still blocked on the APNs key
"""
from __future__ import annotations

import hashlib
import html
import json
import re
from datetime import datetime
from typing import Callable
from zoneinfo import ZoneInfo

from ..connectors.base import Item
from ..corpus import Evidence, Tagger
from ..github.items import _body

HOME = ZoneInfo("America/New_York")         # the company's clock, as in the other sources
SAMPLE = "statusquo_sample"                 # the metadata `slack fill` puts on its messages
SAID = {None, "", "bot_message", "file_share", "me_message", "thread_broadcast"}    # the rest is "x joined the channel" and so on
_LINK = re.compile(r"<([^<>|]+)(?:\|([^<>]*))?>")


def local(ts: str) -> str:
    return datetime.fromtimestamp(int(float(ts)), HOME).isoformat(timespec="seconds")


def plain(text: str | None, name_of: Callable[[str], str]) -> str:
    """Slack's markup as one line of text."""
    def one(m: re.Match) -> str:
        to, label = m[1], m[2]
        if to.startswith("@"):
            return "@" + name_of(to[1:])
        if to.startswith("#"):
            return "#" + (label or to[1:])
        if to.startswith("!"):
            return label or "@" + to[1:].split("^")[0]
        return label or to.removeprefix("mailto:")
    return " ".join(_body(html.unescape(_LINK.sub(one, text or ""))).split())


def version(m: dict) -> str:
    """Changes when a message is edited or its thread grows or shrinks."""
    parts = [m.get("text"), (m.get("edited") or {}).get("ts"), m.get("reply_count", 0), m.get("latest_reply"), m.get("subtype")]
    return hashlib.sha1(json.dumps(parts).encode()).hexdigest()


class Builder:
    def __init__(self, world: dict, tagger: Tagger, url: str, name_of: Callable[[str], str], sample_bot: str | None = None):
        """name_of: a Slack user id -> the name Slack shows."""
        self.tag, self.url, self.name_of, self.sample_bot = tagger, url, name_of, sample_bot
        self.people = {p["name"].lower(): p["id"] for p in world["people"]}
        self.names = {p["id"]: p["name"] for p in world["people"]}

    def _message(self, m: dict) -> tuple[str, str, str] | None:
        """(when, who, what). None: nobody said anything."""
        if m.get("subtype") not in SAID:
            return None
        text = plain(m.get("text"), self.name_of)
        files = ", ".join(plain(f.get("title") or f.get("name"), self.name_of) for f in m.get("files") or [] if f.get("title") or f.get("name"))
        text = f"{text} [attached: {files}]".strip() if files else text
        if not text:
            return None
        meta = m.get("metadata") or {}
        # Anyone who can add an app to the workspace can post any metadata, so only one bot is believed.
        if self.sample_bot and m.get("bot_id") == self.sample_bot and meta.get("event_type") == SAMPLE:
            p = meta.get("event_payload") or {}
            if p.get("person") in self.names and p.get("at"):
                return datetime.fromisoformat(p["at"]).astimezone(HOME).isoformat(timespec="seconds"), self.names[p["person"]], text
        who = self.name_of(m["user"]) if m.get("user") else (m.get("username") or "a bot")
        return local(m["ts"]), " ".join(who.replace(":", " ").split()), text

    def thread(self, channel: dict, about: frozenset[str], messages: list[dict], read_at: str, v: str) -> Item | None:
        """messages: the whole thread, oldest first."""
        said = [x for m in messages if (x := self._message(m))]
        if not said:
            return None
        root, start, name = messages[0]["ts"], said[0][0], f"#{channel['name']}"
        text = f"{name} thread started {start}\n" + "\n".join(f"{at} {who}: {what}" for at, who, what in said)
        scope = about | self.tag.features(text)
        if not scope:
            return None
        people = {self.people[who.lower()] for _, who, _ in said if who.lower() in self.people}
        ev = Evidence(f"slack:{channel['id']}:{root}", "slack", "thread", start, frozenset(scope), frozenset(people),
                      f"{name} ({start[:10]})", text)
        return Item(ev, read_at, f"{self.url}archives/{channel['id']}/p{root.replace('.', '')}",
                    {"channel": channel["id"], "ts": root, "v": v})
