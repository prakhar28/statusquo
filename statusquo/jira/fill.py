"""Put Kestrel, the fictional company, into an empty Jira site, so testers have work to ask about.

    python -m statusquo jira fill            say what it would do; changes nothing
    python -m statusquo jira fill --apply    do it (safe to run again: it finishes what is missing)

What it makes: three projects (PLAT, BILL, MOB), four fields (Owner, Estimate (days), Original
created, Original last activity), and the 59 tickets of data/artifacts/jira.json with their status, owner, estimate, epic,
due date and link.

  Same keys     The meetings and Slack threads say MOB-103, so Jira's ticket has to be MOB-103. Jira
                numbers tickets itself, from 1, so numbers 1-100 are used up by placeholders, which
                are deleted once the real tickets exist.
  Shifted dates The story's last day, Fri Oct 30 2026, becomes the last Friday up to the day of
                loading. Due dates move by the same whole number of weeks. Jira stamps everything
                with the time of loading, so when a ticket was really created and last worked on
                go in two fields, which the sync reads. The meetings and Slack move by the same
                weeks when `db load` runs with STATUSQUO_STORY_SHIFT_DAYS (story_dates.py).
  Owners        Names in the Owner field. The 20 people don't exist, and a free site allows 10 users.

It touches a project only if it created it (the description says so), and stops otherwise.
Runs with an administrator's own short-lived token, never the app's.
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from ..corpus import DATA
from ..loader import ticket_activity
from ..store import IndexStore
from .adf import from_text
from .client import SETUP, JiraClient, JiraError
from .config import ConfigError, JiraSource, load_source, read_setup, site
from .items import normal_status

MARK = "Sample work of Kestrel, a fictional company, made by StatusQuo's fill script."
STORY_END = date(2026, 10, 30)          # a Friday
TEMPLATE = "com.pyxis.greenhopper.jira:gh-simplified-kanban-classic"
BURN_LABEL = "statusquo-placeholder"
TYPES = {"Epic", "Story", "Bug", "Task"}
FIELD_TYPES = {"owner": ("com.atlassian.jira.plugin.system.customfieldtypes:textfield",
                         "com.atlassian.jira.plugin.system.customfieldtypes:textsearcher"),
               "estimate": ("com.atlassian.jira.plugin.system.customfieldtypes:float",
                            "com.atlassian.jira.plugin.system.customfieldtypes:exactnumber"),
               "created": ("com.atlassian.jira.plugin.system.customfieldtypes:datepicker",
                           "com.atlassian.jira.plugin.system.customfieldtypes:daterange")}
FIELD_TYPES["worked"] = FIELD_TYPES["created"]


def shift_for(today: date) -> timedelta:
    """Whole weeks, so weekdays stay weekdays."""
    return timedelta(weeks=max(0, (today - STORY_END).days // 7))


def _num(key: str) -> int:
    return int(key.split("-")[1])


class Fill:
    def __init__(self, client: JiraClient, source: JiraSource, world: dict, today: date | None = None, say=print):
        self.c, self.s, self.world, self.say = client, source, world, say
        self.today = today or date.today()
        self.names = {p["id"]: p["name"] for p in world["people"]}
        self.team = {t["id"]: t for t in world["teams"]}
        issues = json.loads((DATA / "artifacts" / "jira.json").read_text())["issues"]
        self.activity = ticket_activity(issues)
        self.story = {p: sorted((i for i in issues if i["project"] == p), key=lambda i: _num(i["key"])) for p in source.projects}

    # ------------------------------------------------------------ look
    def look(self) -> dict:
        """What is there already. Raises if anything isn't ours."""
        perms = self.c.call("GET", "/mypermissions", {"permissions": "ADMINISTER"})["permissions"]
        if not perms.get("ADMINISTER", {}).get("havePermission"):
            raise JiraError("this account isn't a Jira administrator, so it can't create projects and fields", 403)
        found = {}
        for p in self.s.projects:
            try:
                proj = self.c.call("GET", f"/project/{p}")
            except JiraError as e:
                if e.status != 404:
                    raise
                found[p] = None
                continue
            if MARK not in (proj.get("description") or ""):
                raise JiraError(f"the site already has a project {p} that this script didn't make, so nothing was changed", 400)
            # Asked for one by one: a search may not list tickets made a moment ago.
            found[p] = {i["key"]: got for i in self.story[p] if (got := self._get(i["key"], "duedate"))}
        return found

    def _get(self, key: str, fields: str) -> dict | None:
        try:
            i = self.c.call("GET", f"/issue/{key}", {"fields": fields})
        except JiraError as e:
            if e.status == 404:
                return None
            raise
        return i if i["key"] == key else None      # a moved ticket answers under its new key

    def plan(self) -> list[str]:
        found = self.look()
        out = []
        for p, team in self.s.projects.items():
            have = found[p] or {}
            todo = [i for i in self.story[p] if i["key"] not in have]
            if found[p] is None:
                out.append(f"create project {p} ({self.team[team]['name']})")
            if todo:
                out.append(f"create {len(todo)} tickets in {p}: {todo[0]['key']} to {todo[-1]['key']}")
        s = self._shift(found)
        out.append(f"dates move by {s.days} days: the story's Oct 30 becomes {STORY_END + s:%b %d}")
        return out

    # ------------------------------------------------------------ do
    def apply(self) -> dict:
        found = self.look()
        me = self.c.call("GET", "/myself")["accountId"]
        for p, team in self.s.projects.items():
            if found[p] is None:
                self.c.call("POST", "/project", body={
                    "key": p, "name": f"Kestrel {self.team[team]['name']}", "description": MARK, "leadAccountId": me,
                    "projectTypeKey": "software", "projectTemplateKey": TEMPLATE, "assigneeType": "UNASSIGNED"})
                self.say(f"created project {p}")
                found[p] = {}
            self._may_delete(p, me)      # before any placeholder is made
        fields = self._fields()
        shift = self._shift(found)
        report = {"site": self.c.site, "shift_days": shift.days, "created": 0, "moved": 0, "notes": []}
        for p in self.s.projects:
            types = self._types(p)
            self._offer_fields(p, types, fields)
            report["created"] += self._tickets(p, found[p], types, fields, shift)
            self._clear_placeholders(p)
            self._statuses(p, report)
        self._links(report)
        self._last_worked(fields["worked"], shift)      # last: it marks where the import ends
        report["problems"] = self.check(fields, shift)
        return report

    def _may_delete(self, p: str, me: str) -> None:
        """Only a project's Administrators may delete its tickets. A new project has none, and being
        the site's administrator doesn't count, so this account joins them."""
        def allowed() -> bool:
            got = self.c.call("GET", "/mypermissions", {"projectKey": p, "permissions": "DELETE_ISSUES"})["permissions"]
            return bool(got.get("DELETE_ISSUES", {}).get("havePermission"))
        if allowed():
            return
        role = self.c.call("GET", f"/project/{p}/role").get("Administrators", "").rsplit("/", 1)[-1]
        if role.isdigit():
            self.c.call("POST", f"/project/{p}/role/{role}", body={"user": [me]})
            self.say(f"made you an administrator of {p}")
            for _ in range(10):         # a new role takes a few seconds to count
                if allowed():
                    return
                self.c.pause(3)
        if not allowed():
            raise JiraError(f"this account can't delete tickets in {p}, which the placeholders need: add it to the project's "
                            "Administrators role, then run this again", 403)

    def _fields(self) -> dict[str, str]:
        have: dict[str, list[str]] = {}
        for f in self.c.call("GET", "/field"):
            have.setdefault(f["name"], []).append(f["id"])
        out = {}
        for kind, name in zip(("owner", "estimate", "created", "worked"), self.s.field_names):
            ids = have.get(name, [])
            if len(ids) > 1:
                raise JiraError(f"the site has {len(ids)} fields named {name!r}: rename or delete the extra ones", 400)
            if not ids:
                t, searcher = FIELD_TYPES[kind]
                ids = [self.c.call("POST", "/field", body={"name": name, "type": t, "searcherKey": searcher,
                                                           "description": "Used by StatusQuo."})["id"]]
                self.say(f"created field {name}")
            out[kind] = ids[0]
        return out

    def _types(self, p: str) -> dict[str, str]:
        d = self.c.call("GET", f"/issue/createmeta/{p}/issuetypes", {"maxResults": 100})
        types = {t["name"]: t["id"] for t in d.get("issueTypes") or d.get("createMetaIssueType") or []}
        if missing := TYPES - set(types):
            raise JiraError(f"project {p} has no {', '.join(sorted(missing))} type", 400)
        return types

    def _offer_fields(self, p: str, types: dict[str, str], fields: dict[str, str]) -> None:
        """A field can be set only if it is on the project's screens."""
        if all(set(fields.values()) <= set(self.c.create_fields(p, types[t])) for t in sorted(TYPES)):
            return
        start = 0
        while True:
            page = self.c.call("GET", "/screens", {"queryString": f"{p}:", "startAt": start, "maxResults": 100})
            for s in page["values"]:
                if not s["name"].startswith(f"{p}:"):     # the search matches anywhere in the name
                    continue
                tab = self.c.call("GET", f"/screens/{s['id']}/tabs")[0]["id"]
                on = {f["id"] for f in self.c.call("GET", f"/screens/{s['id']}/tabs/{tab}/fields")}
                for fid in (*fields.values(), "duedate", "labels"):
                    if fid not in on:
                        self.c.call("POST", f"/screens/{s['id']}/tabs/{tab}/fields", body={"fieldId": fid})
            start += len(page["values"])
            if page.get("isLast", True) or not page["values"]:
                break
        for t in sorted(TYPES):
            missing = {*fields.values(), "duedate", "labels"} - set(self.c.create_fields(p, types[t]))
            if missing:
                raise JiraError(f"{t} tickets in {p} can't be given {', '.join(sorted(missing))} when they are created: "
                                "add them to the project's create screen, then run this again", 400)

    def _shift(self, found: dict) -> timedelta:
        """The first run decides; a later one keeps to it, so finishing a load doesn't split its dates."""
        for p, issues in self.story.items():
            for i in issues:
                there = (found[p] or {}).get(i["key"])
                if i["duedate"] and there and there["fields"].get("duedate"):
                    d = date.fromisoformat(there["fields"]["duedate"]) - date.fromisoformat(i["duedate"])
                    if d.days % 7 == 0 and d.days >= 0:       # otherwise someone has changed that date
                        return d
        return shift_for(self.today)

    def _bulk(self, updates: list[dict]) -> list[str]:
        got = self.c.call("POST", "/issue/bulk", body={"issueUpdates": updates})
        if got.get("errors"):
            raise JiraError(f"Jira refused {len(got['errors'])} tickets: {json.dumps(got['errors'][0])[:300]}", 400)
        return [i["key"] for i in got["issues"]]

    def _tickets(self, p: str, have: dict, types: dict, fields: dict, shift: timedelta) -> int:
        todo = [i for i in self.story[p] if i["key"] not in have]
        if not todo:
            return 0
        top = max([_num(k) for k in have], default=0)
        want = _num(todo[0]["key"])
        if top == 0:
            # Nothing visible doesn't mean no number is used: deleted ones are never given out again.
            probe = self._bulk([self._placeholder(p, types)])
            top = _num(probe[0])
        if top >= want:
            raise JiraError(f"{p} has already used number {top}, so {todo[0]['key']} can't be made. Delete the project "
                            f"{p} in Jira (and empty the trash), then run this again", 400)
        while top < want - 1:
            n = min(50, want - 1 - top)
            top = max(_num(k) for k in self._bulk([self._placeholder(p, types)] * n))
        self.say(f"creating {len(todo)} tickets in {p}")
        for i in todo:            # one at a time: the number each one gets depends on the order
            f = {"project": {"key": p}, "issuetype": {"id": types[i["issuetype"]]}, "summary": i["summary"],
                 "description": from_text(i["description"]), "labels": i["labels"]}
            if i["assignee"]:
                f[fields["owner"]] = self.names[i["assignee"]]
            if m := re.search(r"Estimate:\s*([\d.]+)d", i["description"]):
                f[fields["estimate"]] = float(m.group(1))
            f[fields["created"]] = self._first_made(i, shift)
            if i["duedate"]:
                f["duedate"] = (date.fromisoformat(i["duedate"]) + shift).isoformat()
            if i["epic"]:
                f["parent"] = {"key": i["epic"]}
            got = self.c.call("POST", "/issue", body={"fields": f})["key"]
            if got != i["key"]:
                raise JiraError(f"Jira numbered {i['key']} as {got}: someone else is creating tickets in {p}. Delete the project "
                                f"{p} and run this again", 400)
        return len(todo)

    @staticmethod
    def _first_made(i: dict, shift: timedelta) -> str:
        return (date.fromisoformat(i["created"][:10]) + shift).isoformat()

    def _worked(self, i: dict, shift: timedelta) -> str | None:
        """The day a finished ticket was finished, or an open one last touched. None: never."""
        acts = self.activity.get(i["key"], [])
        if i["status"] == "Done":
            acts = [a for a in acts if a["what"].endswith("-> Done")]
        return (date.fromisoformat(acts[-1]["at"][:10]) + shift).isoformat() if acts else None

    def _last_worked(self, field: str, shift: timedelta) -> None:
        for issues in self.story.values():
            for i in issues:
                day = self._worked(i, shift)
                if day and not self.c.call("GET", f"/issue/{i['key']}", {"fields": field})["fields"].get(field):
                    self.c.call("PUT", f"/issue/{i['key']}", body={"fields": {field: day}})

    def _placeholder(self, p: str, types: dict) -> dict:
        return {"fields": {"project": {"key": p}, "issuetype": {"id": types["Task"]}, "labels": [BURN_LABEL],
                           "summary": "Placeholder: uses up a number, about to be deleted"}}

    def _clear_placeholders(self, p: str) -> None:
        """By number, not by search, which may not list tickets made a moment ago. Each is checked first."""
        first = _num(self.story[p][0]["key"])
        n = 0
        for x in range(1, first):
            i = self._get(f"{p}-{x}", "labels")
            if i and i["fields"]["labels"] == [BURN_LABEL]:
                self.c.call("DELETE", f"/issue/{p}-{x}")
                n += 1
        if n:
            self.say(f"deleted {n} placeholders in {p}")

    def _statuses(self, p: str, report: dict) -> None:
        for i in self.story[p]:
            if i["status"] == "To Do":
                continue
            now = self.c.call("GET", f"/issue/{i['key']}", {"fields": "status"})["fields"]["status"]
            if normal_status(now) != "To Do":        # already moved: by an earlier run, or by a person since
                continue
            ways = self.c.call("GET", f"/issue/{i['key']}/transitions")["transitions"]
            to = {normal_status(t["to"]): t["id"] for t in reversed(ways)}
            want = i["status"]
            if want == "In Review" and want not in to:
                want = "In Progress"
                report["notes"].append(f"{i['key']} is In Progress, because this board has no In Review status")
            if want not in to:
                raise JiraError(f"{i['key']} can't be moved to {want}: the board offers {', '.join(sorted(to)) or 'nothing'}", 400)
            self.c.call("POST", f"/issue/{i['key']}/transitions", body={"transition": {"id": to[want]}})
            report["moved"] += 1

    def _links(self, report: dict) -> None:
        for issues in self.story.values():
            for i in issues:
                for x in i["links"]:
                    if x["type"] != "is blocked by":
                        raise ConfigError(f"unknown link {x['type']!r}")
                    if x["key"] not in self._blockers(i["key"]):
                        self.c.call("POST", "/issueLink", body={"type": {"name": "Blocks"}, "inwardIssue": {"key": x["key"]},
                                                                "outwardIssue": {"key": i["key"]}})

    def _blockers(self, key: str) -> set[str]:
        links = self.c.call("GET", f"/issue/{key}", {"fields": "issuelinks"})["fields"]["issuelinks"]
        return {x["inwardIssue"]["key"] for x in links if x.get("inwardIssue") and x["type"]["name"] == "Blocks"}

    # ------------------------------------------------------------ check
    def check(self, fields: dict, shift: timedelta) -> list[str]:
        """Read every ticket back and compare it with the story."""
        bad = []
        for p, issues in self.story.items():
            for i in issues:
                f = self.c.call("GET", f"/issue/{i['key']}", {"fields": ",".join(
                    ["summary", "labels", "status", "duedate", "parent", *fields.values()])})["fields"]
                due = (date.fromisoformat(i["duedate"]) + shift).isoformat() if i["duedate"] else None
                for what, got, want in (("summary", f["summary"], i["summary"]), ("labels", f["labels"], i["labels"]),
                                        ("owner", f.get(fields["owner"]), self.names.get(i["assignee"])),
                                        ("due date", f["duedate"], due),
                                        ("original created", f.get(fields["created"]), self._first_made(i, shift)),
                                        ("original last activity", f.get(fields["worked"]), self._worked(i, shift)),
                                        ("epic", (f.get("parent") or {}).get("key"), i["epic"])):
                    if got != want:
                        bad.append(f"{i['key']}: {what} is {got!r}, the story says {want!r}")
                status = normal_status(f["status"])
                if status != i["status"] and (status, i["status"]) != ("In Progress", "In Review"):
                    bad.append(f"{i['key']}: status is {status}, the story says {i['status']}")
                for x in i["links"]:
                    if x["key"] not in self._blockers(i["key"]):
                        bad.append(f"{i['key']} isn't shown as blocked by {x['key']}")
        return bad


def filled_shift(c: JiraClient, source: JiraSource) -> int | None:
    """How many days the sample tickets on this site were moved. None: it holds no sample tickets."""
    for i in json.loads((DATA / "artifacts" / "jira.json").read_text())["issues"]:
        if i["issuetype"] == "Epic" and i["duedate"] and i["project"] in source.projects:
            try:
                f = c.call("GET", f"/issue/{i['key']}", {"fields": "summary,duedate"})["fields"]
            except JiraError as e:
                if e.status != 404:
                    raise
                continue
            if f["summary"] == i["summary"] and f["duedate"]:
                days = (date.fromisoformat(f["duedate"]) - date.fromisoformat(i["duedate"])).days
                if days % 7 == 0:             # otherwise someone has changed that date
                    return days
    return None


def main_fill(apply: bool) -> int:
    world = IndexStore(sources=[]).world
    email, token = read_setup()
    c = JiraClient(site(), SETUP, token, email)
    try:
        fill = Fill(c, load_source(world), world)
        if not apply:
            print(f"On {c.site} this would:")
            print("\n".join(f"  - {x}" for x in fill.plan()))
            print("Nothing was changed. Add --apply to do it.")
            return 0
        rep = fill.apply()
        print(json.dumps(rep, indent=2))
        print("The meetings and Slack threads have to move by the same amount. Put this line in config/.env:\n"
              f"    STATUSQUO_STORY_SHIFT_DAYS={rep['shift_days']}")
        return 1 if rep["problems"] else 0
    finally:
        c.close()
