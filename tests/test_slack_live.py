"""Slack's live connection, against a local server that speaks Socket Mode. No test calls the network."""
from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from statusquo.connectors import sync as shared
from statusquo.connectors.spec import ConfigError
from statusquo.slack import cli, live
from statusquo.slack.client import SlackError
from statusquo.slack.config import read_credential


class FakeSocketMode:
    """apps.connections.open over HTTP, then a WebSocket that sends what a test puts in it."""

    def __init__(self):
        from websockets.sync.server import serve
        self.acks, self.conns, self.tokens, self.refuse = [], [], [], None
        fake = self

        def talk(ws):
            ws.send(json.dumps({"type": "hello", "num_connections": 1}))
            fake.conns.append(ws)
            for m in ws:
                fake.acks.append(json.loads(m))

        class Api(BaseHTTPRequestHandler):
            def do_POST(self):
                fake.tokens.append(self.headers["Authorization"])
                out = {"ok": False, "error": fake.refuse} if fake.refuse else {"ok": True, "url": f"ws://127.0.0.1:{fake.port}/?ticket=t1cket"}
                body = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        self.ws = serve(talk, "127.0.0.1", 0)
        self.port = self.ws.socket.getsockname()[1]
        self.http = HTTPServer(("127.0.0.1", 0), Api)
        self.url = f"http://127.0.0.1:{self.http.server_port}/api/"
        for s in (self.ws, self.http):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def send(self, n: str, event: dict, team="T1"):
        self.conns[-1].send(json.dumps({"envelope_id": n, "type": "events_api", "accepts_response_payload": False,
                                        "payload": {"team_id": team, "type": "event_callback", "event": event}}))

    def close(self):
        self.ws.shutdown()
        self.http.shutdown()


def until(what, seconds=10.0):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "waited too long"
        time.sleep(0.02)


@pytest.fixture()
def slack(monkeypatch):
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(v, raising=False)
    f = FakeSocketMode()
    yield f
    f.close()


def test_a_message_is_announced_acknowledged_and_never_logged(slack, caplog):
    caplog.set_level(logging.INFO)
    news = threading.Event()
    x = live.Listener("xapp-s3cret", "T1", news, slack.url)
    try:
        x.start()
        until(lambda: slack.conns)
        slack.send("e1", {"type": "message", "channel": "C1", "text": "the keychain review"}, team="T-other")
        slack.send("e2", {"type": "reaction_added"})
        until(lambda: len(slack.acks) == 2)
        assert not news.is_set()                        # another workspace, and not a message
        slack.send("e3", {"type": "message", "subtype": "message_deleted", "channel": "C1"})
        assert news.wait(10)
        until(lambda: len(slack.acks) == 3)
        assert {a["envelope_id"] for a in slack.acks} == {"e1", "e2", "e3"} and slack.tokens == ["Bearer xapp-s3cret"]
        assert not [w for w in ("keychain", "s3cret", "t1cket") if w in caplog.text]
    finally:
        x.close()


def test_a_dropped_connection_is_opened_again(slack):
    news = threading.Event()
    x = live.Listener("xapp-1", "T1", news, slack.url)
    try:
        x.start()
        until(lambda: slack.conns)
        slack.conns[0].close()
        until(lambda: len(slack.conns) == 2, 30)
        slack.send("e1", {"type": "message"})
        assert news.wait(10)
    finally:
        x.close()


def test_a_refused_connection_is_reported_and_tried_again(slack, monkeypatch, caplog):
    monkeypatch.setattr(live, "RETRY_S", 0.05)
    slack.refuse = "invalid_auth"
    x = live.Listener("xapp-1", "T1", threading.Event(), slack.url)
    try:
        x.start()
        until(lambda: len(slack.tokens) >= 3)
        assert caplog.text.count("no live connection (invalid_auth)") == 1
        slack.refuse = None
        until(lambda: slack.conns)
    finally:
        x.close()


# ---------------------------------------------------------------- the worker

class Stop(BaseException):
    pass


@pytest.fixture()
def worker(monkeypatch):
    """run() with a source that only notes when it was read."""
    at: list[float] = []
    monkeypatch.setattr(shared, "ensure_schema", lambda url: None)
    monkeypatch.setattr(shared, "SETTLE_S", 0.01)

    def go(news, gap, reads, meanwhile=lambda n: None):
        def sync(s, full, url):
            at.append(time.monotonic())
            meanwhile(len(at))
            if len(at) == reads:
                raise Stop
            return {"ok": True, "full": full}
        monkeypatch.setattr(shared, "sync", sync)
        with pytest.raises(Stop):
            shared.run([object()], 3600, 60, news=news, news_gap_s=gap)
        return at
    return go


def test_news_is_read_at_once_not_at_the_next_minute(worker):
    news = threading.Event()
    threading.Timer(0.3, news.set).start()
    at = worker(news, 0, 2)
    assert 0.2 < at[1] - at[0] < 2


def test_a_busy_channel_cant_make_it_read_more_often_than_slack_allows(worker):
    news = threading.Event()
    at = worker(news, 0.5, 4, lambda n: news.set())         # something new during every read
    assert all(b - a >= 0.5 for a, b in zip(at, at[1:]))


# ---------------------------------------------------------------- the token

def test_the_second_token_is_checked_kept_and_not_lost_at_a_new_login(tmp_path, monkeypatch, capsys):
    p = tmp_path / "slack.json"
    monkeypatch.setenv("STATUSQUO_SLACK_FILE", str(p))
    p.write_text(json.dumps({"token": "xoxb-1", "team": "T1", "url": "https://k.slack.com/", "user": "U1"}))
    assert read_credential().live == ""                                 # a file from before this existed
    said = {"ok": True, "url": "wss://x"}

    def works(token):
        return live.works(token, httpx.MockTransport(lambda r: httpx.Response(200, json=said)))
    monkeypatch.setattr(cli, "works", works)
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "xoxb-wrong")
    with pytest.raises(ConfigError, match="xapp-"):
        cli.login_live()
    monkeypatch.setattr(cli.getpass, "getpass", lambda _: "xapp-s3cret")
    said = {"ok": False, "error": "socket_mode_not_enabled"}
    with pytest.raises(SlackError, match="turn on Socket Mode"):
        cli.login_live()
    assert read_credential().live == ""
    said = {"ok": True, "url": "wss://x"}
    assert cli.login_live() == 0 and "s3cret" not in capsys.readouterr().out
    c = read_credential()
    assert (c.live, c.token) == ("xapp-s3cret", "xoxb-1") and p.stat().st_mode & 0o777 == 0o600
    assert cli._live_token("T1", "U1") == "xapp-s3cret" and cli._live_token("T1", "U-another-app") == ""
