"""Slack's live connection (Socket Mode): Slack says that something was posted, and the worker reads.

An event is only a signal to read now. What is read, who may see it and what gets deleted is decided
in sync.py alone, as for the read every minute. That one goes on as before, so an event that never
arrives costs a minute, not a message.

The connection is opened from here, so it needs no public address. It uses its own token (xapp-...),
which can open connections and nothing else.
"""
from __future__ import annotations

import logging
import threading
import time

from .client import LIVE, SlackClient

log = logging.getLogger("statusquo.slack")
RETRY_S = 60


def works(token: str, transport=None) -> None:
    """Raises SlackError when Slack wouldn't open a connection with this token."""
    c = SlackClient(token, LIVE, transport=transport)
    try:
        c.call("POST", "/apps.connections.open")
    finally:
        c.close()


class Listener:
    def __init__(self, token: str, team: str, news: threading.Event, base_url: str | None = None):
        """news: set whenever something was said, changed or deleted in a channel the app is in."""
        from slack_sdk.socket_mode import SocketModeClient
        from slack_sdk.web import WebClient

        self.team, self.news = team, news
        web = WebClient(token=token, **({"base_url": base_url} if base_url else {}))
        self.client = SocketModeClient(app_token=token, web_client=web, logger=logging.getLogger("statusquo.slack.live"))
        self.client.socket_mode_request_listeners.append(self.heard)

    def heard(self, client, req) -> None:
        from slack_sdk.socket_mode.response import SocketModeResponse

        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))      # or Slack sends it again
        p = req.payload or {}
        if req.type == "events_api" and p.get("team_id") == self.team and (p.get("event") or {}).get("type") == "message":
            self.news.set()

    def start(self) -> None:
        """In the background. Slack renews the connection every few hours, and the library follows."""
        threading.Thread(target=self._open, name="slack-live", daemon=True).start()

    def _open(self) -> None:
        said = None
        while True:
            try:
                self.client.connect()
                log.info("live connection open: new messages are read as they are posted")
                return
            except Exception as e:                  # reading every minute goes on without it
                answer = getattr(e, "response", None)
                why = (answer.get("error") if answer is not None else None) or type(e).__name__
                if why != said:
                    log.warning("no live connection (%s): Slack is read every minute instead", why)
                    said = why
                time.sleep(RETRY_S)

    def close(self) -> None:
        self.client.close()
