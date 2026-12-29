"""A Slack workspace in memory, behaving as docs.slack.dev says, for the calls the connector makes."""
from __future__ import annotations

import html
import itertools
import json
import re
import time

import httpx

from statusquo.slack.client import READ, READ_SCOPES, SETUP_SCOPES, SlackClient
from statusquo.slack.config import Credential

URL = "https://kestrel-test.slack.com/"
READER = Credential("xoxb-reader", "T1", URL, "UREADER")
APPS = {"xoxb-reader": ("UREADER", "BREADER", READ_SCOPES), "xoxb-setup": ("USETUP", "BSETUP", SETUP_SCOPES),
        "xoxb-other": ("UOTHER", "BOTHER", SETUP_SCOPES)}


class FakeSlack:
    page = 7                    # small, so every list takes several pages

    def __init__(self):
        self.channels: dict[str, dict] = {}
        self.messages: dict[str, list[dict]] = {}
        self.members: dict[str, set[str]] = {}
        self.users = {"U1": "Omar Haddad", "U2": "Prakhar Jain"}
        self.revoked: set[str] = set()
        self.faults: list[tuple[str, object]] = []
        self.seen: list[tuple[str, str]] = []
        self.waits: list[float] = []
        self.team = "T1"
        self._n = itertools.count(1)
        self._t = time.time() - 3600

    def client(self, token="xoxb-reader", allow=READ) -> SlackClient:
        return SlackClient(token, allow, transport=httpx.MockTransport(self), sleep=self.waits.append)

    # ------------------------------------------------------------ what people do
    def channel(self, name: str, *members: str) -> str:
        cid = f"C{next(self._n):03}"
        self.channels[cid] = {"id": cid, "name": name, "is_channel": True, "is_private": False, "is_archived": False, "is_ext_shared": False}
        self.messages[cid], self.members[cid] = [], set(members)
        return cid

    def find(self, name: str) -> str:
        return next(c["id"] for c in self.channels.values() if c["name"] == name)

    def say(self, name: str, user: str, text: str, thread: str | None = None, at: float | None = None, **more) -> str:
        self._t = max(self._t + 1, at or 0) if at is None else at
        ts = f"{self._t:.0f}.{next(self._n):06}"
        text = re.sub(r"(?<![<|])(https?://[^\s<>]+)", r"<\1>", text)
        m = {"type": "message", "ts": ts, "text": text, **({"user": user} if user else {}), **({"thread_ts": thread} if thread else {}), **more}
        self.messages[self.find(name)].append(m)
        return ts

    def message(self, ts: str) -> dict:
        return next(m for ms in self.messages.values() for m in ms if m["ts"] == ts)

    def delete(self, ts: str) -> None:
        for ms in self.messages.values():
            ms[:] = [m for m in ms if m["ts"] != ts]

    # ------------------------------------------------------------ the API
    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.removeprefix("/api")
        assert req.url.host == "slack.com" and req.url.path.startswith("/api/")
        self.seen.append((req.method, path))
        if self.faults and self.faults[0][0] == path:
            f = self.faults.pop(0)[1]
            if isinstance(f, Exception):
                raise f
            return f
        token = req.headers["authorization"].removeprefix("Bearer ")
        if token not in APPS or token in self.revoked:
            return httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
        user, bot, scopes = APPS[token]
        p = json.loads(req.content or b"{}") if req.method == "POST" else dict(req.url.params)
        out = getattr(self, path[1:].replace(".", "_"))(p, user, bot)
        if isinstance(out, str):
            out = {"ok": False, "error": out}
        return httpx.Response(200, json={"ok": True, **out}, headers={"x-oauth-scopes": ",".join(sorted(scopes))})

    def _page(self, key: str, rows: list, p: dict) -> dict:
        n = int(p.get("cursor", 0))
        more = n + self.page < len(rows)
        return {key: rows[n:n + self.page], "has_more": more, "response_metadata": {"next_cursor": str(n + self.page) if more else ""}}

    def auth_test(self, p, user, bot):
        return {"url": URL, "team_id": self.team, "user_id": user, "bot_id": bot}

    def conversations_list(self, p, user, bot):
        assert p["types"] == "public_channel" and p["exclude_archived"] == "true"
        rows = [{**c, "is_member": user in self.members[c["id"]]} for c in self.channels.values() if not c["is_private"] and not c["is_archived"]]
        return self._page("channels", rows, p)

    def _shown(self, m: dict, replies: list[dict]) -> dict:
        return {**m, **({"thread_ts": m["ts"], "reply_count": len(replies), "latest_reply": replies[-1]["ts"]} if replies else {})}

    def _threads(self, cid: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for m in self.messages[cid]:
            if m.get("thread_ts"):
                out.setdefault(m["thread_ts"], []).append(m)
        return out

    def conversations_history(self, p, user, bot):
        if user not in self.members[p["channel"]]:
            return "not_in_channel"
        kids = self._threads(p["channel"])
        rows = [self._shown(m, kids.get(m["ts"], [])) for m in self.messages[p["channel"]]
                if not m.get("thread_ts") and float(m["ts"]) > float(p.get("oldest", 0))]
        return self._page("messages", sorted(rows, key=lambda m: -float(m["ts"])), p)

    def conversations_replies(self, p, user, bot):
        if user not in self.members[p["channel"]]:
            return "not_in_channel"
        kids = self._threads(p["channel"]).get(p["ts"], [])
        root = [self._shown(m, kids) for m in self.messages[p["channel"]] if m["ts"] == p["ts"]]
        return self._page("messages", root + kids, p) if root else "thread_not_found"

    def users_info(self, p, user, bot):
        name = self.users.get(p["user"])
        return {"user": {"id": p["user"], "name": "handle", "real_name": name, "profile": {"real_name": name}}} if name else "user_not_found"

    def conversations_create(self, p, user, bot):
        if any(c["name"] == p["name"] for c in self.channels.values()):
            return "name_taken"
        return {"channel": self.channels[self.channel(p["name"], user)]}

    def conversations_invite(self, p, user, bot):
        if p["users"] in self.members[p["channel"]]:
            return "already_in_channel"
        self.members[p["channel"]].add(p["users"])
        return {"channel": {"id": p["channel"]}}

    def chat_postMessage(self, p, user, bot):
        assert html.escape(html.unescape(re.sub(r"<https?://[^<>\s]+>", "", p["text"])), quote=False) == re.sub(r"<https?://[^<>\s]+>", "", p["text"])
        name = self.channels[p["channel"]]["name"]
        ts = self.say(name, "", p["text"], p.get("thread_ts"), subtype="bot_message", bot_id=bot, username=p["username"], metadata=p["metadata"])
        return {"ts": ts, "channel": p["channel"]}
