"""Reads the connected channels. What happens to the result is the shared part's job
(statusquo/connectors/sync.py).

    python -m statusquo slack sync      one complete read
    python -m statusquo slack run       the background worker (docker-compose.slack.yml)

Every minute the worker lists the last 14 days of each channel and reads the threads that changed;
every hour it reads everything. So a new message, a reply, an edit or a deletion in those 14 days
shows within about a minute. An edited reply, or anything in an older thread, can take an hour.

A channel that is no longer in the config, is archived or made private, or that the app was taken out
of, is removed from the database at the next read.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from ..connectors import sync as shared
from ..connectors.base import Batch, Known, Source
from ..corpus import Tagger
from ..store import IndexStore
from .client import SlackClient, SlackError
from .config import Credential, load_channels, read_credential, sample_bot
from .items import Builder, version

log = logging.getLogger("statusquo.slack")
WINDOW = timedelta(days=14)
CHANGED_EVERY_S, FULL_EVERY_S = 60, 3600
HISTORY_PER_MIN = 45


class Workspace(Source):
    connector, searchable = "slack", True

    def __init__(self, client: SlackClient, credential: Credential, channels: dict[str, frozenset[str]],
                 store: IndexStore | None = None, sample: str | None = None):
        self.client, self.cred, self.channels, self.sample = client, credential, channels, sample
        self.account = credential.account
        store = store or IndexStore()
        self.world, self.ticket_feature = store.world, store.ticket_feature
        self.names: dict[str, str] = {}
        self.build = Builder(store.world, Tagger(store.world, store.ticket_feature), credential.url, self.name_of, sample)

    @classmethod
    def from_env(cls) -> "Workspace":
        store, cred = IndexStore(), read_credential()
        return cls(SlackClient(cred.token), cred, load_channels(store.world), store, sample_bot())

    @property
    def requests(self) -> int:
        return self.client.requests

    def rules(self) -> str:
        from ..corpus import ALIASES
        return json.dumps([{k: sorted(v) for k, v in self.channels.items()}, self.sample, self.ticket_feature, ALIASES,
                           self.world["features"], [(p["id"], p["name"]) for p in self.world["people"]]], sort_keys=True)

    def name_of(self, user: str) -> str:
        if user not in self.names:
            try:
                u = self.client.call("GET", "/users.info", {"user": user})["user"]
                p = u.get("profile") or {}
                self.names[user] = p.get("real_name") or u.get("real_name") or p.get("display_name") or u.get("name") or user
            except SlackError as e:
                if e.temporary or e.code not in ("user_not_found", "user_not_visible", "users_not_found"):
                    raise
                self.names[user] = "someone"
        return self.names[user]

    def readable(self) -> tuple[list[dict], list[str]]:
        """The connected channels the app may read now, and what stands in the way of the others."""
        who = self.client.call("POST", "/auth.test")
        if who.get("team_id") != self.cred.team:
            raise SlackError("the token belongs to another workspace: run `python -m statusquo slack login`", 400)
        there = {c["name"]: c for c in self.client.public_channels()}
        ok, notes = [], []
        for name in self.channels:
            c = there.get(name)
            if c is None or c.get("is_private"):
                notes.append(f"#{name}: no public channel with that name")
            elif c.get("is_ext_shared") or c.get("is_pending_ext_shared"):
                notes.append(f"#{name}: shared with another organization, so it isn't read")
            elif not c.get("is_member"):
                notes.append(f"#{name}: the app isn't in it")
            else:
                ok.append(c)
        return ok, notes

    def read(self, since: datetime | None, known: dict[str, Known]) -> Batch:
        now = datetime.now(timezone.utc)
        if since is None:
            self.names.clear()              # people change their names
        channels, notes = self.readable()
        if not channels:                    # looks just like everything having been deleted
            for n in notes:                 # in the log only: everyone signed in may read the error, and a channel's name can say too much
                log.error("%s", n)
            raise SlackError("the app can't read any of the connected channels: run `python -m statusquo slack check`", 400)
        held: dict[str, dict[str, Known]] = {}
        for i, k in known.items():
            held.setdefault(k.facts["channel"], {})[i] = k
        items, gone = [], set()
        for c in channels:
            mine = held.pop(c["id"], {})
            oldest = None if since is None or not mine else str((min(now, since) - WINDOW).timestamp())
            seen = set()
            for m in self.client.history(c["id"], oldest):
                if m.get("thread_ts") and m["thread_ts"] != m["ts"]:
                    continue                # a reply also sent to the channel: it is in its thread
                i, v = f"slack:{c['id']}:{m['ts']}", version(m)
                if since is not None and i in mine and mine[i].facts["v"] == v:
                    seen.add(i)
                    continue
                thread = self.client.replies(c["id"], m["ts"]) if m.get("reply_count") else [m]
                if item := self.build.thread(c, self.channels[c["name"]], thread, now.isoformat(), v):
                    items.append(item)
                    seen.add(i)
            gone |= {i for i, k in mine.items() if i not in seen and (oldest is None or float(k.facts["ts"]) >= float(oldest))}
        for rest in held.values():          # channels that may no longer be read
            gone |= set(rest)
        return Batch(items, gone, {"channels": len(channels)}, notes)


def run() -> int:
    ws, news = Workspace.from_env(), None
    if ws.cred.live:
        from .live import Listener
        news = threading.Event()
        Listener(ws.cred.live, ws.cred.team, news).start()
    # A read asks for each channel's history once, and Slack allows 50 of those a minute.
    return shared.run([ws], FULL_EVERY_S, CHANGED_EVERY_S, news=news, news_gap_s=len(ws.channels) * 60 / HISTORY_PER_MIN)
