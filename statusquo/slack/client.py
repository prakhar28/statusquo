"""Slack's Web API. Two clients, for two apps, and one for the reading app's other token:

    READ    the running app: lists public channels, reads the ones it was added to, looks up names
    SETUP   `slack fill` only: creates channels and posts the sample company's messages
    LIVE    asks for a live connection (live.py)

Slack answers 200 with {"ok": false, "error": "..."} when it refuses.
"""
from __future__ import annotations

import time

import httpx

from ..connectors.http import Client, ConnectorError, retry_after

API = "https://slack.com/api"
PAGE = 200                      # what Slack recommends

READ = [("POST", "/auth.test"), ("GET", "/conversations.list"), ("GET", "/conversations.history"),
        ("GET", "/conversations.replies"), ("GET", "/users.info")]
SETUP = [("POST", "/auth.test"), ("GET", "/conversations.list"), ("GET", "/conversations.history"), ("GET", "/conversations.replies"),
         ("POST", "/conversations.create"), ("POST", "/conversations.invite"), ("POST", "/chat.postMessage")]
LIVE = [("POST", "/apps.connections.open")]
READ_SCOPES = {"channels:read", "channels:history", "users:read"}
SETUP_SCOPES = {"channels:read", "channels:history", "channels:manage", "chat:write", "chat:write.customize"}

WHY = {"invalid_auth": "the token was rejected: it may be mistyped", "not_authed": "no token was sent",
       "token_revoked": "the token was revoked", "token_expired": "the token expired",
       "account_inactive": "the app was removed from the workspace",
       "missing_scope": "the app lacks a permission: compare its scopes with config/slack/reading-app.json, then install it again",
       "not_in_channel": "the app isn't in that channel: add it there", "channel_not_found": "no such channel, or it is private",
       "not_allowed_token_type": "that is another kind of token",
       "socket_mode_not_enabled": "turn on Socket Mode in the app's settings", "ratelimited": "rate limit reached"}
AGAIN = {"internal_error", "fatal_error", "service_unavailable", "request_timeout", "team_added_to_org"}


class SlackError(ConnectorError):
    """`code` is Slack's own word for it."""

    def __init__(self, msg: str, status: int | None = None, retry_after: float | None = None, code: str = ""):
        super().__init__(msg, status, retry_after)
        self.code = code


class Uncertain(SlackError):
    """The connection failed after a message was sent: it may have been posted."""


class SlackClient(Client):
    tool, Error, Uncertain = "Slack", SlackError, Uncertain
    safe_posts = frozenset({"/auth.test", "/apps.connections.open"})

    def __init__(self, token: str, allow: list = READ, transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        super().__init__(API, allow, {"Authorization": f"Bearer {token}"}, transport=transport, sleep=sleep)
        self.scopes: set[str] = set()       # what the token may do, once auth.test has answered

    def refused(self, r: httpx.Response) -> bool:
        if r.status_code >= 300:
            return True
        if "x-oauth-scopes" in r.headers:
            self.scopes = {s.strip() for s in r.headers["x-oauth-scopes"].split(",") if s.strip()}
        try:
            return r.json().get("ok") is not True
        except (ValueError, AttributeError):
            return False                    # call() says that it wasn't JSON

    def error(self, r: httpx.Response, method: str, path: str) -> SlackError:
        try:
            code = str(r.json().get("error") or "")[:80]
        except (ValueError, AttributeError):
            code = ""
        said = f"Slack said {code or r.status_code} for {path[1:]}" + (f": {WHY[code]}" if code in WHY else "")
        if r.status_code == 429 or code == "ratelimited":
            return SlackError(said, 429, retry_after(r), "ratelimited")
        if code in AGAIN:                   # a write may have gone through all the same
            return SlackError(said, 500, None, code) if method == "GET" or path in self.safe_posts else Uncertain(said, 400, None, code)
        return SlackError(said, r.status_code if r.status_code >= 300 else 400, None, code)

    def pages(self, path: str, key: str, **params) -> list[dict]:
        out, cursor = [], None
        while True:
            page = self.call("GET", path, {**params, "limit": PAGE, **({"cursor": cursor} if cursor else {})})
            out += page.get(key) or []
            cursor = (page.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return out

    def public_channels(self) -> list[dict]:
        return self.pages("/conversations.list", "channels", types="public_channel", exclude_archived="true")

    def history(self, channel: str, oldest: str | None = None) -> list[dict]:
        """Newest first: every message that isn't a reply."""
        return self.pages("/conversations.history", "messages", channel=channel, include_all_metadata="true",
                          **({"oldest": oldest} if oldest else {}))

    def replies(self, channel: str, ts: str) -> list[dict]:
        """Oldest first, starting with the message that opened the thread."""
        return self.pages("/conversations.replies", "messages", channel=channel, ts=ts, include_all_metadata="true")
