"""A stand-in for Jira Cloud.

It keeps projects, tickets, numbers, history and links the way Jira does, refuses what Jira
refuses (unknown fields, fields missing from a screen, a reused number), and can be told to
misbehave: lag in search, rate limits, dropped connections, a revoked token. It is written from
Atlassian's documentation, so it proves our code against that, not against the real service.
"""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timedelta, timezone

import httpx

CLOUD = "11111111-2222-3333-4444-555555555555"
ROOT = f"/ex/jira/{CLOUD}/rest/api/3"
SITE = "https://kestrel-test.atlassian.net"
STATUSES = {"1": ("Backlog", "new"), "2": ("Selected for Development", "new"), "3": ("In Progress", "indeterminate"),
            "4": ("In Review", "indeterminate"), "5": ("Done", "done")}
TYPES = {"10": "Epic", "11": "Story", "12": "Task", "13": "Bug"}
SYSTEM = {"summary": "Summary", "description": "Description", "labels": "Labels", "duedate": "Due date", "parent": "Parent",
          "issuetype": "Work type", "project": "Space", "assignee": "Assignee"}


class FakeJira:
    def __init__(self, tokens=("app-token",), admins=("admin-token",), review=True):
        self.tokens, self.admins = set(tokens), set(admins)
        self.projects: dict[str, dict] = {}
        self.issues: dict[str, dict] = {}            # id -> ticket
        self.fields: dict[str, str] = dict(SYSTEM)   # id -> name
        self.screens: dict[str, set] = {}            # project -> field ids on its screen
        self.statuses = {k: v for k, v in STATUSES.items() if review or v[0] != "In Review"}
        self.next_id = 10000
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.lag: set[str] = set()                   # ticket ids search doesn't list yet
        self.hidden: set[str] = set()                # projects the app's account can't see
        self.faults: list = []                       # (method, path regex, what), used once each, in order
        self.seen: list[tuple[str, str]] = []
        self.blocks: list[tuple[str, str]] = []      # (blocker, blocked)

    # ------------------------------------------------------------ plumbing
    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.url.host.endswith(".atlassian.net") and path == "/_edge/tenant_info":
            assert "authorization" not in req.headers
            return httpx.Response(200, json={"cloudId": CLOUD})
        assert req.url.host == "api.atlassian.com" and path.startswith(ROOT), req.url
        sub = path[len(ROOT):]
        self.seen.append((req.method, sub))
        auth = req.headers.get("authorization", "")
        tok = auth[7:] if auth.startswith("Bearer ") else base64.b64decode(auth[6:]).decode().split(":", 1)[1] if auth else ""
        if tok not in self.tokens | self.admins:
            return httpx.Response(401, json={"errorMessages": ["Unauthorized"]})
        self.admin = tok in self.admins
        after = None
        for f in list(self.faults):
            if f[0] == req.method and re.fullmatch(f[1], sub):
                self.faults.remove(f)
                if isinstance(f[2], httpx.Response):
                    return f[2]
                if f[2] == "drop-after":             # it worked, but the answer is lost
                    after = f[2]
                    break
                raise httpx.ReadTimeout("dropped")
        body = json.loads(req.content) if req.content else {}
        for name in dir(self):
            m = re.fullmatch(getattr(self, name).__doc__ or "$^", f"{req.method} {sub}") if name.startswith("do_") else None
            if m:
                res = getattr(self, name)(*m.groups(), q=dict(req.url.params), b=body)
                if after:
                    raise httpx.ReadTimeout("dropped after")
                if isinstance(res, tuple):
                    return httpx.Response(res[0], json={"errorMessages": [res[1]] if isinstance(res[1], str) else [],
                                                        "errors": res[1] if isinstance(res[1], dict) else {}})
                return httpx.Response(204) if res is None else httpx.Response(200, json=res)
        return httpx.Response(404, json={"errorMessages": ["no such path"]})

    def client(self, allow, token="app-token", email=None):
        from statusquo.jira.client import JiraClient
        self.waits: list[float] = []
        return JiraClient(SITE, allow, token, email, transport=httpx.MockTransport(self), sleep=self.waits.append)

    def stamp(self) -> str:
        self.now += timedelta(seconds=1)
        return self.now.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    def find(self, ref: str) -> dict | None:
        i = self.issues.get(ref) or next((i for i in self.issues.values() if i["key"] == ref), None)
        return i if i and self.sees(i["key"].split("-")[0]) else None

    def sees(self, p: str) -> bool:
        return p in self.projects and (self.admin or p not in self.hidden)

    def who(self) -> dict:
        return {"displayName": "Site Admin" if self.admin else "statusquo-app", "accountId": "admin" if self.admin else "app"}

    def status(self, sid: str) -> dict:
        name, cat = self.statuses[sid]
        return {"id": sid, "name": name, "statusCategory": {"key": cat}}

    def shown(self, i: dict, fields: list[str]) -> dict:
        f = {**dict.fromkeys(self.fields), **i["fields"], "status": self.status(i["status"]), "created": i["created"], "updated": i["updated"],
             "issuetype": {"id": i["type"], "name": TYPES[i["type"]]}, "issuelinks": self.links(i["key"]), "reporter": i["by"],
             "comment": {"comments": i["comments"][:5], "total": len(i["comments"])}}
        return {"id": i["id"], "key": i["key"], "fields": {k: f.get(k) for k in fields}}

    def links(self, key: str) -> list[dict]:
        t = {"name": "Blocks", "inward": "is blocked by", "outward": "blocks"}
        return [{"type": t, "outwardIssue": {"key": b}} for a, b in self.blocks if a == key] + \
               [{"type": t, "inwardIssue": {"key": a}} for a, b in self.blocks if b == key]

    # ------------------------------------------------------------ helpers for tests
    def edit(self, key: str, **fields) -> None:
        self.admin = True
        i = self.find(key)
        i["fields"].update(fields)
        i["updated"] = self.stamp()

    def move(self, key: str, status: str, by: str = "Site Admin") -> None:
        self.admin = True
        i = self.find(key)
        sid = next(k for k, v in self.statuses.items() if v[0] == status)
        at = self.stamp()
        i["log"].append({"id": at, "created": at, "author": {"displayName": by}, "items": [
            {"field": "status", "fieldId": "status", "from": i["status"], "fromString": self.statuses[i["status"]][0],
             "to": sid, "toString": status}]})
        i["status"], i["updated"] = sid, at

    def comment(self, key: str, text: str, by: str = "Jae Park") -> None:
        self.admin = True
        i, at = self.find(key), self.stamp()
        i["comments"].append({"created": at, "author": {"displayName": by},
                              "body": {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}})
        i["updated"] = at

    # ------------------------------------------------------------ endpoints
    def do_field(self, q, b):
        "GET /field"
        return [{"id": k, "name": v} for k, v in self.fields.items()]

    def do_status(self, q, b):
        "GET /status"
        return [self.status(s) for s in self.statuses]

    def do_myself(self, q, b):
        "GET /myself"
        return self.who()

    def do_perms(self, q, b):
        "GET /mypermissions"
        return {"permissions": {p: {"havePermission": self.who()["accountId"] in self.projects[q["projectKey"]]["admins"]
                                        if p == "DELETE_ISSUES" else self.admin or p != "ADMINISTER"} for p in q["permissions"].split(",")}}

    def do_project(self, p, q, b):
        "GET /project/(\\w+)"
        return {"key": p, "description": self.projects[p]["description"]} if self.sees(p) else (404, f"No project could be found with key '{p}'.")

    def do_new_project(self, q, b):
        "POST /project"
        if not self.admin:
            return 403, "You must be an administrator"
        if b["key"] in self.projects:
            return 400, {"projectKey": "Project uses this project key."}
        self.projects[b["key"]] = {"description": b["description"], "n": 0, "admins": set()}
        self.screens[b["key"]] = {"summary", "description", "labels", "parent", "issuetype", "project", "assignee"}   # no due date
        return {"key": b["key"]}

    def do_new_field(self, q, b):
        "POST /field"
        fid = f"customfield_{10050 + len(self.fields)}"
        self.fields[fid] = b["name"]
        return {"id": fid, "name": b["name"]}

    def do_types(self, p, q, b):
        "GET /issue/createmeta/(\\w+)/issuetypes"
        return {"issueTypes": [{"id": k, "name": v} for k, v in TYPES.items()], "total": 4} if self.sees(p) else (404, "no project")

    def do_create_fields(self, p, t, q, b):
        "GET /issue/createmeta/(\\w+)/issuetypes/(\\d+)"
        fs = sorted(self.screens[p])[int(q["startAt"]):][:4]            # small pages, to exercise paging
        return {"fields": [{"fieldId": f, "name": self.fields[f]} for f in fs], "total": len(self.screens[p])}

    def do_screens(self, q, b):
        "GET /screens"
        return {"values": [{"id": 100 + n, "name": f"{p}: Kanban Default Screen"} for n, p in enumerate(self.projects)
                           if q["queryString"] in f"{p}: "], "isLast": True}

    def do_tabs(self, s, q, b):
        "GET /screens/(\\d+)/tabs"
        return [{"id": 1, "name": "Field Tab"}]

    def do_tab_fields(self, s, q, b):
        "GET /screens/(\\d+)/tabs/1/fields"
        return [{"id": f} for f in self.screens[list(self.projects)[int(s) - 100]]]

    def do_add_tab_field(self, s, q, b):
        "POST /screens/(\\d+)/tabs/1/fields"
        self.screens[list(self.projects)[int(s) - 100]].add(b["fieldId"])
        return {"id": b["fieldId"]}

    def make(self, f: dict):
        f = dict(f)
        p = f["project"]["key"]
        if not self.sees(p):
            return {"project": "valid project is required"}
        if bad := {k: f"Field '{k}' cannot be set. It is not on the appropriate screen, or unknown." for k in f if k not in self.screens[p]}:
            return bad
        if not isinstance(f.get("description", {}), dict):
            return {"description": "Operation value must be an Atlassian Document"}
        if any(" " in x for x in f.get("labels", [])):
            return {"labels": "The label can't contain spaces."}
        if f.get("parent") and not self.find(f["parent"]["key"]):
            return {"parent": "no such parent"}
        self.projects[p]["n"] += 1
        self.next_id += 1
        at = self.stamp()
        i = {"id": str(self.next_id), "key": f"{p}-{self.projects[p]['n']}", "type": f.pop("issuetype")["id"], "status": "1",
             "fields": f, "created": at, "updated": at, "by": self.who(), "log": [], "comments": []}
        self.issues[i["id"]] = i
        return i

    def do_create(self, q, b):
        "POST /issue"
        i = self.make(b["fields"])
        return {"id": i["id"], "key": i["key"]} if "id" in i else (400, i)

    def do_bulk(self, q, b):
        "POST /issue/bulk"
        assert len(b["issueUpdates"]) <= 50
        got = [self.make(u["fields"]) for u in b["issueUpdates"]]
        return {"issues": [{"id": i["id"], "key": i["key"]} for i in got if "id" in i], "errors": [i for i in got if "id" not in i]}

    def do_get(self, k, q, b):
        "GET /issue/([\\w-]+)"
        i = self.find(k)
        return self.shown(i, q["fields"].split(",")) if i else (404, "Issue does not exist or you do not have permission to see it.")

    def do_comments(self, k, q, b):
        "GET /issue/([\\w-]+)/comment"
        return {"comments": self.find(k)["comments"][::-1][:int(q["maxResults"])]}

    def do_edit(self, k, q, b):
        "PUT /issue/([\\w-]+)"
        i, at = self.find(k), self.stamp()
        for fid, v in b["fields"].items():
            if fid not in self.screens[k.split("-")[0]]:
                return 400, {fid: f"Field '{fid}' cannot be set. It is not on the appropriate screen, or unknown."}
            i["log"].append({"id": at, "created": at, "author": self.who(), "items": [
                {"field": self.fields[fid], "fieldId": fid, "from": None, "fromString": i["fields"].get(fid), "to": None, "toString": v}]})
            i["fields"][fid] = v
        i["updated"] = at

    def do_roles(self, p, q, b):
        "GET /project/(\\w+)/role"
        return {"Administrators": f"{SITE}/rest/api/3/project/10000/role/10002", "Viewers": f"{SITE}/rest/api/3/project/10000/role/10005"}

    def do_join(self, p, role, q, b):
        "POST /project/(\\w+)/role/(\\d+)"
        if not self.admin or role != "10002":
            return 403, "not allowed"
        self.projects[p]["admins"] |= set(b["user"])
        return {"id": 10002}

    def do_delete(self, k, q, b):
        "DELETE /issue/([\\w-]+)"
        if self.who()["accountId"] not in self.projects[k.split("-")[0]]["admins"]:
            return 403, "You do not have permission to delete issues in this project."
        self.issues.pop(self.find(k)["id"])

    def do_ways(self, k, q, b):
        "GET /issue/([\\w-]+)/transitions"
        return {"transitions": [{"id": f"9{s}", "to": self.status(s)} for s in self.statuses]}

    def do_transition(self, k, q, b):
        "POST /issue/([\\w-]+)/transitions"
        self.move(k, self.statuses[b["transition"]["id"][1:]][0], self.who()["displayName"])

    def do_link(self, q, b):
        "POST /issueLink"
        a, c = b["inwardIssue"]["key"], b["outwardIssue"]["key"]
        if not self.find(a) or not self.find(c):
            return 404, "no such issue"
        if (a, c) not in self.blocks:
            self.blocks = [*self.blocks, (a, c)]

    def do_search(self, q, b):
        "POST /search/jql"
        jql, got = b["jql"], [i for i in self.issues.values() if i["id"] not in self.lag and self.sees(i["key"].split("-")[0])]
        assert " ORDER BY " in jql
        for part in jql.split(" ORDER BY ")[0].split(" AND "):
            if m := re.fullmatch(r"project in \(([\w, ]+)\)", part):
                got = [i for i in got if i["key"].split("-")[0] in m.group(1).split(", ")]
            elif m := re.fullmatch(r'updated >= "-(\d+)m"', part):
                since = datetime.now(timezone.utc) - timedelta(minutes=int(m.group(1)))
                got = [i for i in got if datetime.fromisoformat(i["updated"]) >= since]
            elif m := re.fullmatch(r'labels = "([\w-]+)"', part):
                got = [i for i in got if m.group(1) in i["fields"].get("labels", [])]
            else:
                return 400, f"can't parse {part}"
        n = int(b.get("nextPageToken") or 0)
        size = min(b["maxResults"], 25)
        page = {"issues": [self.shown(i, b["fields"]) for i in got[n:n + size]]}
        return {**page, "nextPageToken": str(n + size)} if n + size < len(got) else page

    def do_logs(self, q, b):
        "POST /changelog/bulkfetch"
        assert len(b["issueIdsOrKeys"]) <= 1000 and len(b["fieldIds"]) <= 10
        return {"issueChangeLogs": [{"issueId": i, "changeHistories": [
            {**h, "created": int(datetime.fromisoformat(h["created"]).timestamp() * 1000)} for h in self.issues[i]["log"]]} for i in b["issueIdsOrKeys"]
                                    if self.issues[i]["log"]]}

