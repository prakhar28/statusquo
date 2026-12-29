"""Jira Cloud REST v3, through the api.atlassian.com gateway that scoped tokens require.

A client is made for one job and can only send the requests that job needs:
    READ      the sync
    DELIVER   READ, plus creating a ticket and linking it
    SETUP     DELIVER, plus creating projects, fields and transitions (the fill script)

Retries and what may be repeated: connectors/http.py.
"""
from __future__ import annotations

import re
import time

import httpx

from ..connectors.http import Client, ConnectorError, retry_after

GATEWAY = "https://api.atlassian.com"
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
_SAFE_POSTS = frozenset({"/search/jql", "/changelog/bulkfetch"})      # reads that happen to be POSTs


class JiraError(ConnectorError):
    """Jira said no, or couldn't be reached. Nothing was changed."""


class Uncertain(JiraError):
    """The connection failed after a write was sent: it may have worked."""


class JiraClient(Client):
    tool, Error, Uncertain, safe_posts = "Jira", JiraError, Uncertain, _SAFE_POSTS

    def __init__(self, site: str, allow: list, token: str, email: str | None = None,
                 transport: httpx.BaseTransport | None = None, sleep=time.sleep):
        """email: set for a person's token (Basic), left out for a service account's (Bearer)."""
        self.site = site
        super().__init__("", allow, {} if email else {"Authorization": f"Bearer {token}"}, (email, token) if email else None,
                         transport, sleep)
        self._anon = httpx.Client(timeout=30, transport=transport, follow_redirects=False)   # no credential
        self._base: str | None = None

    def close(self) -> None:
        super().close()
        self._anon.close()

    def root(self) -> str:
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

    def error(self, r: httpx.Response, method: str, path: str) -> JiraError:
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
        return JiraError(f"Jira returned {r.status_code} for {method} {path}" + "".join(f": {x}" for x in (why, said[:300]) if x),
                         r.status_code, retry_after(r))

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
