"""Jira Cloud REST v3, through the api.atlassian.com gateway that scoped tokens require.

A client is made for one job and can only send the requests that job needs:
    READ      the sync
    DELIVER   READ, plus creating a ticket and linking it
    SETUP     DELIVER, plus creating projects, fields and transitions (the fill script)

Retries: a 429 means Jira did nothing, so any request may be repeated after the wait it asks
for. A timeout or a 5xx on a create may have worked, so that raises Uncertain and the caller has
to look before it tries again.
"""
from __future__ import annotations

import random
import re
import time

import httpx

GATEWAY = "https://api.atlassian.com"
TRIES = 5
MAX_WAIT_S = 60
_ID = r"[A-Za-z0-9_-]+"

READ = [("GET", rf"/project/{_ID}"), ("GET", "/field"), ("GET", "/status"), ("GET", "/mypermissions"),
        ("GET", rf"/issue/{_ID}"), ("GET", rf"/issue/{_ID}/comment"), ("GET", rf"/issue/createmeta/{_ID}/issuetypes(/\d+)?"),
        ("POST", "/search/jql"), ("POST", "/changelog/bulkfetch")]
DELIVER = READ + [("POST", "/issue"), ("POST", "/issueLink")]
SETUP = DELIVER + [("GET", "/myself"), ("GET", rf"/project/{_ID}/role"), ("POST", rf"/project/{_ID}/role/\d+"),
                   ("POST", "/project"), ("POST", "/field"), ("GET", "/screens"),
                   ("GET", r"/screens/\d+/tabs(/\d+/fields)?"), ("POST", r"/screens/\d+/tabs/\d+/fields"),
                   ("POST", "/issue/bulk"), ("GET", rf"/issue/{_ID}/transitions"), ("POST", rf"/issue/{_ID}/transitions"),
                   ("PUT", rf"/issue/{_ID}"), ("DELETE", rf"/issue/{_ID}")]
_SAFE_POSTS = {"/search/jql", "/changelog/bulkfetch"}      # reads that happen to be POSTs


class JiraError(RuntimeError):
    """Jira said no, or couldn't be reached. Nothing was changed."""

    def __init__(self, msg: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(msg)
        self.status, self.retry_after = status, retry_after

    @property
    def temporary(self) -> bool:
        """Worth trying again without anyone changing anything."""
        return self.status is None or self.status in (408, 429) or self.status >= 500


class Uncertain(JiraError):
    """The connection failed after a write was sent: it may have worked."""


class JiraClient:
    def __init__(self, site: str, allow: list, token: str, email: str | None = None,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        """email: set for a person's token (Basic), left out for a service account's (Bearer)."""
        self.site = site
        self._allow = [(m, re.compile(p)) for m, p in allow]
        self._http = httpx.Client(auth=(email, token) if email else None, timeout=30, transport=transport,
                                  headers={"Accept": "application/json", "User-Agent": "statusquo-connector",
                                           **({} if email else {"Authorization": f"Bearer {token}"})},
                                  follow_redirects=False)
        self._anon = httpx.Client(timeout=30, transport=transport, follow_redirects=False)   # no credential
        self._base: str | None = None
        self._sleep = sleep
        self.requests = 0

    def close(self) -> None:
        self._http.close()
        self._anon.close()

    def _root(self) -> str:
        if self._base is None:
            try:
                r = self._anon.get(f"{self.site}/_edge/tenant_info")
                cloud = r.json()["cloudId"] if r.status_code == 200 else ""
            except (httpx.HTTPError, ValueError, KeyError) as e:
                raise JiraError(f"couldn't look up {self.site} ({type(e).__name__})") from None
            if not re.fullmatch(r"[0-9a-f-]{36}", cloud):
                raise JiraError(f"no Jira site at {self.site}", 404)
            self._base = f"{GATEWAY}/ex/jira/{cloud}/rest/api/3"
        return self._base

    def call(self, method: str, path: str, params: dict | None = None, body: dict | None = None):
        if not any(m == method and p.fullmatch(path) for m, p in self._allow):
            raise ValueError(f"not a request this client may send: {method} {path!r}")
        url = self._root() + path
        repeatable = method == "GET" or path in _SAFE_POSTS
        for attempt in range(1, TRIES + 1):
            self.requests += 1
            wait = min(MAX_WAIT_S, 2 ** attempt) * random.uniform(0.7, 1.3)
            try:
                r = self._http.request(method, url, params=params, json=body)
            except httpx.ConnectError as e:            # nothing was sent
                err: JiraError = JiraError(f"couldn't reach Jira ({type(e).__name__})")
            except httpx.HTTPError as e:
                if not repeatable:
                    raise Uncertain(f"no answer from Jira ({type(e).__name__})") from None
                err = JiraError(f"couldn't reach Jira ({type(e).__name__})")
            else:
                if r.status_code < 300:
                    if not r.content:
                        return None
                    try:
                        return r.json()
                    except ValueError:
                        raise (JiraError if repeatable else Uncertain)("Jira's answer wasn't JSON") from None
                if r.status_code >= 500 and not repeatable:
                    raise Uncertain(f"Jira returned {r.status_code}", r.status_code)
                err = self._error(r, method, path)
                if not err.temporary:
                    raise err
                if err.retry_after is not None:
                    if err.retry_after > MAX_WAIT_S:
                        raise err                      # too long to hold: the caller's next run picks it up
                    wait = err.retry_after * random.uniform(1.0, 1.3)
            if attempt == TRIES:
                raise err
            self._sleep(wait)

    def _error(self, r: httpx.Response, method: str, path: str) -> JiraError:
        try:
            d = r.json()
            said = "; ".join([*d.get("errorMessages", []), *([d["message"]] if d.get("message") else []),
                              *(f"{k}: {v}" for k, v in (d.get("errors") or {}).items())])
        except (ValueError, AttributeError, TypeError):
            said = ""
        scope = r.status_code == 401 and "scope" in said.lower()       # Atlassian's gateway knew the token
        why = {401: "the token is valid but lacks a scope this needs" if scope else
                    "the token was rejected: it may be mistyped, expired, or made without scopes",
               403: "the account isn't allowed to do this",
               404: "not found, or the account can't see it",
               429: "rate limit reached"}.get(r.status_code, "")
        after = r.headers.get("retry-after", "")
        return JiraError(f"Jira returned {r.status_code} for {method} {path}" + "".join(f": {x}" for x in (why, said[:300]) if x),
                         r.status_code, float(after) if after.isdigit() else None)

    def pause(self, seconds: float) -> None:
        self._sleep(seconds)

    def works_without_scopes(self) -> bool:
        """After a rejection: is this a person's plain API token? Those work only at the site's own
        address, and this client uses Atlassian's gateway, where a token needs scopes."""
        try:
            return self._http.get(f"{self.site}/rest/api/3/myself").status_code == 200
        except httpx.HTTPError:
            return False

    # ------------------------------------------------------------ paging
    def search(self, jql: str, fields: list[str], limit: int = 20000) -> list[dict]:
        out, token = [], None
        while True:
            page = self.call("POST", "/search/jql", body={"jql": jql, "fields": fields, "maxResults": 100,
                                                          **({"nextPageToken": token} if token else {})})
            out += page.get("issues", [])
            token = page.get("nextPageToken")
            if not token:
                return out
            if len(out) >= limit:       # stop loudly: a partial list must never look complete
                raise JiraError(f"more than {limit} tickets matched", 400)

    def changelogs(self, ids: list[str], field_ids: list[str]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {i: [] for i in ids}
        for n in range(0, len(ids), 500):
            token = None
            while True:
                page = self.call("POST", "/changelog/bulkfetch", body={
                    "issueIdsOrKeys": ids[n:n + 500], "fieldIds": field_ids, "maxResults": 1000,
                    **({"nextPageToken": token} if token else {})})
                for x in page.get("issueChangeLogs", []):
                    out.setdefault(str(x["issueId"]), []).extend(x.get("changeHistories", []))
                token = page.get("nextPageToken")
                if not token:
                    break
        return out

    def create_fields(self, project: str, type_id: str) -> dict[str, dict]:
        """What may be set when creating this type of ticket: {field id: its metadata}."""
        out, start = {}, 0
        while True:
            page = self.call("GET", f"/issue/createmeta/{project}/issuetypes/{type_id}", {"startAt": start, "maxResults": 100})
            got = page.get("fields") or page.get("results") or []
            out.update({f["fieldId"]: f for f in got})
            start += len(got)
            if not got or start >= page.get("total", 0):
                return out
