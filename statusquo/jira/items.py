"""Jira JSON -> tickets, tagged like every other source.

Scope is the features in the ticket's labels plus any feature its text names (corpus.Tagger). A
ticket with neither belongs to all of its team's features, so only people who can see all of
them see it. Over-tagging hides; it never leaks. A label can only add a feature, so editing
labels in Jira can't show anyone text that names a feature outside their access.

Statuses are mapped to the four the checks know, by name and else by Jira's own category, so a
board may call its columns anything.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..corpus import Evidence, Tagger
from ..github.items import _body, _clean
from .adf import to_text
from .config import JiraSource

FIELDS = ["summary", "description", "status", "issuetype", "labels", "assignee", "reporter", "duedate", "created", "updated",
          "parent", "issuelinks", "comment", "project"]
DRAFT_LABEL = "statusquo-"           # + the draft's id: which approval a ticket came from
MAX_COMMENTS = 100
BEFORE_IMPORT = "last activity before the import into Jira"
_EST = re.compile(r"Estimate:\s*([\d.]+)d")
_NAMED = {s.lower(): s for s in ("To Do", "In Progress", "In Review", "Done")}


@dataclass(frozen=True)
class Ticket:
    issue_id: str
    evidence: Evidence
    project: str
    issuetype: str
    summary: str
    description: str
    status: str                 # To Do | In Progress | In Review | Done
    assignee: str | None        # person id, else the name Jira shows
    reporter: str | None
    labels: tuple[str, ...]
    duedate: str | None
    estimate_days: float | None
    epic: str | None
    created: str
    updated: str
    activity: list[dict]        # [{at, what, by, evidence_id}], oldest first
    blocks: list[str]
    draft_id: str | None
    url: str

    @property
    def key(self) -> str:
        return self.evidence.id.removeprefix("jira:")

    @property
    def scope(self) -> frozenset[str]:
        return self.evidence.scope


def utc(at: str | int | float) -> str:
    """Tickets and comments say 2026-12-27T14:05:09.123-0500. The change history from the bulk
    request gives a number: milliseconds on the real site, seconds in Atlassian's example."""
    if isinstance(at, (int, float)):
        t = datetime.fromtimestamp(at / 1000 if at > 1e11 else at, timezone.utc)
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")
    return datetime.fromisoformat(at).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_names(statuses: list[dict]) -> dict[str, str]:
    """Status id -> one of the four."""
    return {str(s["id"]): normal_status(s) for s in statuses}


def normal_status(s: dict) -> str:
    name = s["name"].strip().lower()
    if name in _NAMED:
        return _NAMED[name]
    cat = (s.get("statusCategory") or {}).get("key")
    if cat == "done":
        return "Done"
    if cat == "indeterminate":
        return "In Review" if "review" in name else "In Progress"
    return "To Do"


class Builder:
    def __init__(self, source: JiraSource, world: dict, tagger: Tagger, site: str, field_ids: dict[str, str],
                 statuses: dict[str, str]):
        """field_ids: name -> id of every field on the site."""
        self.s, self.tag, self.site, self.statuses = source, tagger, site, statuses
        self.features = {f["id"] for f in world["features"] if not f.get("connected")}
        self.owner, self.estimate, self.first_made, self.last_worked = (field_ids.get(n) for n in source.field_names)
        self.people = {p["name"].lower(): p["id"] for p in world["people"]}
        self.ids = {p["id"] for p in world["people"]}

    @property
    def fields(self) -> list[str]:
        return FIELDS + [f for f in (self.owner, self.estimate, self.first_made, self.last_worked) if f]

    @property
    def history_fields(self) -> list[str]:
        return ["status", "assignee", "duedate"] + [f for f in (self.owner, self.last_worked) if f]

    def person(self, name: str | None) -> str | None:
        name = _clean(name)
        return self.people.get(name.lower(), name) if name else None

    def _user(self, u: dict | None) -> str | None:
        return self.person((u or {}).get("displayName"))

    def ticket(self, i: dict, histories: list[dict], comments: list[dict]) -> Ticket:
        f, key = i["fields"], i["key"]
        eid = f"jira:{key}"
        project = key.rsplit("-", 1)[0]
        description = _body(to_text(f.get("description")))
        summary = _clean(f.get("summary")).replace("\n", " ")
        assignee = self.person(f.get(self.owner)) if self.owner and f.get(self.owner) else self._user(f.get("assignee"))
        est = f.get(self.estimate) if self.estimate else None
        if est is None and (m := _EST.search(description)):
            est = m.group(1)
        status = self.statuses.get(str(f["status"]["id"])) or normal_status(f["status"])
        labels = tuple(f.get("labels") or [])
        created, updated = utc(f["created"]), utc(f["updated"])
        # Jira can't be told when an imported ticket was first created, so an import says so in a field.
        if self.first_made and (day := f.get(self.first_made)):
            created = min(created, f"{day[:10]}T12:00:00Z")
        epic = (f.get("parent") or {}).get("key")

        # The same goes for work done before the import: a ticket finished in October and imported in
        # December would look finished in December, and one nobody has touched for weeks would look busy.
        acts, before = [], (f.get(self.last_worked) or "")[:10] if self.last_worked else ""
        imported = min((utc(h["created"]) for h in histories if any(self._marks_import(c) for c in h.get("items", []))),
                       default=utc(f["created"])) if before else ""
        for h in histories:
            at = utc(h["created"])
            for c in h.get("items", []):
                if not self._marks_import(c):
                    acts.append({"at": min(at, f"{before}T12:00:00Z") if at <= imported else at,
                                 "by": self._user(h.get("author")), "evidence_id": eid, "what": self._change(c)})
        if before:
            acts.append({"at": f"{before}T12:00:00Z", "by": None, "evidence_id": eid, "what": BEFORE_IMPORT})
        said = [(utc(c["created"]), self._user(c.get("author")), _body(to_text(c.get("body")))) for c in comments]
        acts += [{"at": at, "what": "comment", "by": by, "evidence_id": eid} for at, by, _ in said]
        acts.sort(key=lambda a: a["at"])

        blocks, links = [], []
        for x in f.get("issuelinks") or []:
            side = "outwardIssue" if x.get("outwardIssue") else "inwardIssue"
            other = (x.get(side) or {}).get("key")
            if other:
                links.append(f"{x['type']['outward' if side == 'outwardIssue' else 'inward']} {other}")
                if side == "outwardIssue" and x["type"]["name"] == "Blocks":
                    blocks.append(other)

        text = "\n".join([
            f"{key} [{f['issuetype']['name']}] {summary}",
            f"Status: {status} | Assignee: {assignee} | Due: {f.get('duedate')} | Epic: {epic} | "
            f"Created: {created} | Updated: {updated}",
            f"Description: {description}",
            *([f"Links: {', '.join(links)}"] if links else []),
            *(f"{a['at']} {a['what']}" if a["what"] == BEFORE_IMPORT else f"{a['at']} {a['by']} changed {a['what']}"
              for a in acts if a["what"] != "comment"),
            *(f"{at} comment by {by}: {body}" for at, by, body in said)])
        scope = (set(labels) & self.features) | self.tag.features(f"{summary}\n{text}")
        if not scope:
            scope = set(self.tag.team_features[self.s.projects[project]])
        reporter = self._user(f.get("reporter"))
        people = {assignee, reporter, *(a["by"] for a in acts)} & self.ids
        ev = Evidence(eid, "jira", "issue", updated, frozenset(scope), frozenset(people), summary, text)
        draft = next((x[len(DRAFT_LABEL):] for x in labels if x.startswith(DRAFT_LABEL + "R-")), None)
        return Ticket(str(i["id"]), ev, project, f["issuetype"]["name"], summary, description, status, assignee, reporter,
                      labels, f.get("duedate"), float(est) if est is not None else None, epic, created, updated, acts, blocks,
                      draft, f"{self.site}/browse/{key}")

    def _marks_import(self, c: dict) -> bool:
        return self.last_worked is not None and c.get("fieldId") == self.last_worked

    def _change(self, c: dict) -> str:
        if c.get("fieldId") == "status" or c.get("field") == "status":
            frm, to = (self.statuses.get(str(c.get(side))) or normal_status({"name": c.get(f"{side}String") or ""})
                       for side in ("from", "to"))
            return f"status: {frm} -> {to}"
        name = "assignee" if c.get("fieldId") == self.owner and self.owner else c.get("field")
        return f"{name}: {self.person(c.get('fromString'))} -> {self.person(c.get('toString'))}"
