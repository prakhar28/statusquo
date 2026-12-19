"""Layer 3a: structured artifacts rendered by Python from the truth timeline. No AI.

These are the timeline converted to each tool's shape (Jira, GitHub, calendar), so
they're exact. Notably absent, on purpose: any Jira issue for an untracked blocker,
and any update to a drifting epic's due date.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

EMAIL_DOMAIN = "kestrel.example"


def email(world: dict[str, Any], pid: str) -> str:
    first = next(p for p in world["people"] if p["id"] == pid)["name"].split()[0].lower()
    return f"{first}@{EMAIL_DOMAIN}"


def render_jira(world: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    events = truth["events"]
    st = truth["state"]
    feats = {f["id"]: f for f in world["features"]}
    by_ticket: dict[str, list[dict[str, Any]]] = {}
    for e in events:
        if "ticket" in e and e["type"] in ("ticket_created", "ticket_status", "ticket_reassigned", "pr_opened",
                                           "pr_merged", "issue_link", "commit"):
            by_ticket.setdefault(e["ticket"], []).append(e)

    issues = []
    for f in world["features"]:
        created = next(e for e in events if e["type"] == "epic_created" and e["feature"] == f["id"])
        children = [t for t in st["tickets"] if t["feature"] == f["id"]]
        epic_status = "Done" if all(t["status"] == "Done" for t in children) else "In Progress"
        issues.append({
            "key": f["epic_key"], "issuetype": "Epic", "summary": f["name"], "description": f["summary"],
            "status": epic_status, "assignee": f["pm"], "reporter": f["pm"], "project": f["epic_key"].split("-")[0],
            "labels": [f["id"]], "duedate": f["target_date"],  # never updated: that's the date-drift trap
            "created": created["at"], "updated": created["at"], "epic": None, "changelog": [], "comments": [],
            "links": [],
        })

    for t in st["tickets"]:
        evs = by_ticket.get(t["key"], [])
        created = next(e for e in evs if e["type"] == "ticket_created")
        changelog, comments, links = [], [], []
        assignee = created["owner"]
        for e in evs:
            if e["type"] == "ticket_status":
                changelog.append({"at": e["at"], "author": e["by"], "field": "status", "from": e["frm"], "to": e["to"]})
            elif e["type"] == "ticket_reassigned":
                changelog.append({"at": e["at"], "author": e["by"], "field": "assignee", "from": e["frm"], "to": e["to"]})
                assignee = e["to"]
            elif e["type"] == "pr_opened":
                comments.append({"at": e["at"], "author": "github-bot",
                                 "body": f"Pull request {e['repo']}#{e['number']} opened by {e['author']}: {e['title']}"})
            elif e["type"] == "pr_merged":
                comments.append({"at": e["at"], "author": "github-bot", "body": f"Pull request {e['repo']}#{e['number']} merged"})
            elif e["type"] == "issue_link":
                links.append({"type": e["link"], "key": e["other"]})
        touched = [e["at"] for e in evs if e["type"] != "commit"]  # commits don't bump Jira's `updated`
        f = feats[t["feature"]]
        issues.append({
            "key": t["key"], "issuetype": t["type"], "summary": t["summary"],
            "description": f"Part of {f['name']}. Estimate: {t['estimate_days']}d.",
            "status": t["status"], "assignee": assignee, "reporter": created["by"],
            "project": t["key"].split("-")[0], "labels": [t["feature"]], "duedate": None,
            "story_points": t["estimate_days"], "created": created["at"], "updated": max(touched),
            "epic": f["epic_key"], "changelog": changelog, "comments": comments, "links": links,
        })
    return {"site": world["company"]["jira_site"], "issues": issues}


def render_github(world: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    events = truth["events"]
    commits = [{"repo": e["repo"], "sha": e["sha"], "author": e["author"], "at": e["at"], "message": e["message"],
                "branch": e["branch"], "ticket": e["ticket"]} for e in events if e["type"] == "commit"]
    prs = []
    for pr in truth["state"]["pull_requests"]:
        evs = [e for e in events if e.get("repo") == pr["repo"] and e.get("number") == pr["number"]]
        opened = next(e for e in evs if e["type"] == "pr_opened")
        reviews = [{"at": e["at"], "reviewer": e["reviewer"], "state": e["state"]} for e in evs if e["type"] == "pr_review"]
        merged = next((e for e in evs if e["type"] == "pr_merged"), None)
        prs.append({
            "repo": pr["repo"], "number": pr["number"], "title": pr["title"], "author": pr["author"],
            "branch": pr["branch"], "base": "main", "state": "merged" if merged else "open",
            "created_at": opened["at"], "merged_at": merged["at"] if merged else None,
            "requested_reviewers": [pr["reviewer"]], "reviews": reviews,
            "body": f"Closes {pr['ticket']}", "ticket": pr["ticket"],
        })
    return {"org": world["company"]["github_org"], "commits": commits, "pull_requests": prs}


def render_calendar(world: dict[str, Any], truth: dict[str, Any]) -> dict[str, Any]:
    events = []
    for m in truth["comms"]["meetings"]:
        start = datetime.fromisoformat(m["start"])
        events.append({
            "id": f"cal-{m['id'].lower()}", "title": m["title"], "kind": m["kind"],
            "start": m["start"], "end": (start + timedelta(minutes=m["minutes"])).isoformat(),
            "organizer": email(world, m["organizer"]),
            "attendees": [{"email": email(world, p), "person": p, "response": "accepted"} for p in m["attendees"]],
            "transcript": m["id"], "feature": m.get("feature"), "team": m.get("team"),
        })
    return {"calendar": "kestrel-eng", "events": events}
