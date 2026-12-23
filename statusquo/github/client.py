"""Read-only GitHub REST client for one repository.

There is one request method, it sends GET, and it can only build paths under
/repos/<that repository>. A token is optional for public repositories (60 requests an hour
without one). Use a fine-grained token with read-only access to that repository.
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timezone

import httpx

API = "https://api.github.com"
SUBPATH = re.compile(r"(?:|/(?:commits|pulls|issues)|/pulls/\d+/(?:reviews|commits))")


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, repo: str, token: str | None = None, transport: httpx.BaseTransport | None = None):
        self.repo = repo
        token = token if token is not None else os.environ.get("STATUSQUO_GITHUB_TOKEN", "")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "statusquo-connector"}
        if token.strip():
            headers["Authorization"] = f"Bearer {token.strip()}"
        # No redirects: a renamed repository should be fixed in the config, not followed.
        self._http = httpx.Client(base_url=API, headers=headers, timeout=20, transport=transport,
                                  follow_redirects=False)
        self.requests = 0

    def close(self) -> None:
        self._http.close()

    def get(self, sub: str = "", **params):
        if not SUBPATH.fullmatch(sub):
            raise ValueError(f"not a path this connector reads: {sub!r}")
        self.requests += 1
        try:
            r = self._http.get(f"/repos/{self.repo}{sub}", params=params)
        except httpx.HTTPError as e:
            raise GitHubError(f"couldn't reach GitHub ({type(e).__name__})") from None
        if r.status_code == 200:
            return r.json()
        if r.status_code in (403, 429) and (r.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in r.headers):
            reset = r.headers.get("x-ratelimit-reset", "")
            when = f" until {datetime.fromtimestamp(int(reset), timezone.utc):%H:%M} UTC" if reset.isdigit() else ""
            raise GitHubError(f"GitHub rate limit reached{when}")
        why = {301: "the repository was renamed or moved: update config/connectors.json",
               401: "the token was rejected",
               403: "the token can't read this",
               404: "not found, or the token can't see it"}.get(r.status_code, "unexpected response")
        raise GitHubError(f"GitHub returned {r.status_code} for {self.repo}{sub}: {why}")

    def pages(self, sub: str, limit: int, **params) -> tuple[list[dict], bool]:
        """Up to `limit` items, and whether there were more."""
        out: list[dict] = []
        page = 1
        while True:
            batch = self.get(sub, per_page=100, page=page, **params)
            out += batch
            if len(out) > limit or len(batch) < 100:
                return out[:limit], len(out) > limit
            page += 1
