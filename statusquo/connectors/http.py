"""How a connector talks to its tool. A client is made for one job and can send only the requests
that job needs, to one host, without following redirects.

Retries: a 429 means nothing happened, so any request may be repeated after the wait it asks for.
A timeout or a 5xx on a write may have worked, so that raises Uncertain and the caller has to look
before it tries again.
"""
from __future__ import annotations

import random
import re
import time

import httpx

TRIES = 5
MAX_WAIT_S = 60


class ConnectorError(RuntimeError):
    """The tool said no, or couldn't be reached. Nothing was changed. Never contains a credential."""

    def __init__(self, msg: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(msg)
        self.status, self.retry_after = status, retry_after

    @property
    def temporary(self) -> bool:
        """Worth trying again without anyone changing anything."""
        return self.status is None or self.status in (408, 429) or self.status >= 500


class Client:
    """Subclasses set `tool`, `Error` and `Uncertain`, and turn a refusal into words in error()."""

    tool = "the tool"
    Error: type[ConnectorError] = ConnectorError
    Uncertain: type[ConnectorError] = ConnectorError
    safe_posts: frozenset[str] = frozenset()      # reads that happen to be POSTs

    def __init__(self, base: str, allow: list[tuple[str, str]], headers: dict | None = None, auth=None,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep, timeout: float = 30):
        self._base_url = base
        self._allow = [(m, re.compile(p)) for m, p in allow]
        self._http = httpx.Client(auth=auth, timeout=timeout, transport=transport, follow_redirects=False,
                                  headers={"Accept": "application/json", "User-Agent": "statusquo-connector", **(headers or {})})
        self._sleep = sleep
        self.requests = 0

    def close(self) -> None:
        self._http.close()

    def pause(self, seconds: float) -> None:
        self._sleep(seconds)

    def root(self) -> str:
        return self._base_url

    def error(self, r: httpx.Response, method: str, path: str) -> ConnectorError:
        return self.Error(f"{self.tool} returned {r.status_code} for {method} {path}", r.status_code, retry_after(r))

    def refused(self, r: httpx.Response) -> bool:
        """Some tools say no with a 200."""
        return r.status_code >= 300

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        if not any(m == method and p.fullmatch(path) for m, p in self._allow):
            raise ValueError(f"not a request this client may send: {method} {path!r}")
        url = self.root() + path
        repeatable = method == "GET" or path in self.safe_posts
        for attempt in range(1, TRIES + 1):
            self.requests += 1
            wait = min(MAX_WAIT_S, 2 ** attempt) * random.uniform(0.7, 1.3)
            try:
                r = self._http.request(method, url, params=params, json=body)
            except httpx.ConnectError as e:            # nothing was sent
                err = self.Error(f"couldn't reach {self.tool} ({type(e).__name__})")
            except httpx.HTTPError as e:
                if not repeatable:
                    raise self.Uncertain(f"no answer from {self.tool} ({type(e).__name__})") from None
                err = self.Error(f"couldn't reach {self.tool} ({type(e).__name__})")
            else:
                if not self.refused(r):
                    if not r.content:
                        return None
                    try:
                        return r.json()
                    except ValueError:
                        raise (self.Error if repeatable else self.Uncertain)(f"{self.tool}'s answer wasn't JSON") from None
                if r.status_code >= 500 and not repeatable:
                    raise self.Uncertain(f"{self.tool} returned {r.status_code}", r.status_code)
                err = self.error(r, method, path)
                if not err.temporary:
                    raise err
                if err.retry_after is not None:
                    if err.retry_after > MAX_WAIT_S:
                        raise err                      # too long to hold: the caller's next run picks it up
                    wait = err.retry_after * random.uniform(1.0, 1.3)
            if attempt == TRIES:
                raise err
            self._sleep(wait)


def retry_after(r: httpx.Response) -> float | None:
    after = r.headers.get("retry-after", "")
    return float(after) if after.isdigit() else None
