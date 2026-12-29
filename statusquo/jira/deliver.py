"""Create the tickets people approved.

An approval is a row in jira.outbox. For each due row:
  1. mark it `sending` and commit, so a crash from here on is known to be uncertain
  2. if any earlier attempt could have reached Jira, look for the ticket first, by its label
  3. create it, link what it blocks, read it back into jira.issues, and mark it `created`

Every ticket carries the label statusquo-<draft id>, which is how step 2 finds it. Jira's search
can lag behind a write, so an uncertain attempt waits UNSURE_S before it is looked at again.
Temporary failures are tried again for as long as it takes, further and further apart. A refusal
that needs a person (a missing permission, a field Jira insists on) stops as `failed` with
Jira's reason, and the reviewer can press Try again.
"""
from __future__ import annotations

import logging

from ..db import OWNER_URL, connect
from .adf import from_text
from .client import JiraError, Uncertain
from .items import DRAFT_LABEL
from .sync import Connection, store_tickets

log = logging.getLogger("statusquo.jira")
UNSURE_S = 180
MAX_BACKOFF_S = 900


def _claim(url: str) -> tuple | None:
    """The next due row, now ours. A row left in `sending` belongs to a worker that died."""
    with connect(url) as db, db.cursor() as cur:
        cur.execute(
            "UPDATE jira.outbox SET state = 'sending', sending_at = now(), attempts = attempts + 1 WHERE draft_id = ("
            "  SELECT draft_id FROM jira.outbox WHERE (state = 'pending' AND next_at <= now())"
            "     OR (state = 'sending' AND sending_at < now() - make_interval(secs => %s))"
            "  ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED) "
            "RETURNING draft_id, payload, attempts, approved_by", (UNSURE_S,))
        return cur.fetchone()


def deliver_due(conn: Connection, url: str | None = None, limit: int = 20) -> list[dict]:
    url = url or OWNER_URL
    out = []
    while len(out) < limit and (row := _claim(url)):
        draft_id, p, attempts, by = row
        try:
            out.append(_deliver(conn, url, draft_id, p, attempts, by))
        except JiraError as e:
            wait = UNSURE_S if isinstance(e, Uncertain) else max(e.retry_after or 0, min(MAX_BACKOFF_S, 5 * 2 ** min(attempts, 10)))
            # 401 isn't about this ticket: the token needs replacing, and then every row can go.
            state = "pending" if e.temporary or isinstance(e, Uncertain) or e.status == 401 else "failed"
            with connect(url) as db, db.cursor() as cur:
                cur.execute("UPDATE jira.outbox SET state = %s, error = %s, next_at = now() + make_interval(secs => %s) "
                            "WHERE draft_id = %s", (state, str(e), wait, draft_id))
            out.append({"draft": draft_id, "state": state, "error": str(e)})
            if state == "pending":
                break                     # Jira is having trouble: the others can wait too
    return out


def _deliver(conn: Connection, url: str, draft_id: str, p: dict, attempts: int, by: str) -> dict:
    b = conn.builder or conn.learn()
    label = DRAFT_LABEL + draft_id
    key = _find(conn, url, draft_id, label) if attempts > 1 else None
    found = key is not None
    if not found:
        key = conn.client.call("POST", "/issue", body={"fields": fields_for(conn, p, label, by)})["key"]
    # From here on the ticket exists, so nothing below may lead to another create.
    warnings = []
    for other in p.get("blocks") or []:
        try:
            conn.client.call("POST", "/issueLink", body={"type": {"name": "Blocks"}, "inwardIssue": {"key": key},
                                                         "outwardIssue": {"key": other}})
        except JiraError as e:
            warnings.append(f"couldn't link {key} to {other}: {e}")
    ticket = None
    try:
        ticket = conn.fetch_one(key)
    except JiraError as e:                # the next sync brings it in
        log.warning("created %s but couldn't read it back: %s", key, e)
    with connect(url) as db, db.cursor() as cur:
        if ticket:
            store_tickets(cur, [ticket], conn)
        cur.execute("UPDATE jira.outbox SET state = 'created', issue_key = %s, error = NULL, warning = %s WHERE draft_id = %s",
                    (key, "; ".join(warnings) or None, draft_id))
        cur.execute("UPDATE tix.drafts SET issue_key = %s WHERE id = %s", (key, draft_id))
    return {"draft": draft_id, "state": "created", "key": key, "found": found, "warnings": warnings, "person": by}


def _find(conn: Connection, url: str, draft_id: str, label: str) -> str | None:
    with connect(url) as db, db.cursor() as cur:
        cur.execute("SELECT key FROM jira.issues WHERE draft_id = %s ORDER BY created LIMIT 1", (draft_id,))
        row = cur.fetchone()
    if row:
        return row[0]
    got = conn.client.search(f'labels = "{label}" ORDER BY created ASC', ["labels"])
    return got[0]["key"] if got else None


def fields_for(conn: Connection, p: dict, label: str, by: str) -> dict:
    """The create request. A field this project doesn't offer goes into the description instead of
    failing the ticket."""
    b, c, project = conn.builder, conn.client, p["project"]
    names = {q["id"]: q["name"] for q in conn.store.world["people"]}
    types = c.call("GET", f"/issue/createmeta/{project}/issuetypes", {"maxResults": 100})
    types = {t["name"]: t["id"] for t in types.get("issueTypes") or types.get("createMetaIssueType") or []}
    if p["issuetype"] not in types:
        raise JiraError(f"project {project} has no {p['issuetype']} type (it has {', '.join(sorted(types)) or 'none'})", 400)
    can = c.create_fields(project, types[p["issuetype"]])
    f = {"project": {"key": project}, "issuetype": {"id": types[p["issuetype"]]}, "summary": p["summary"]}
    extra = []

    def put(field_id: str | None, value, line: str) -> None:
        if value in (None, "", []):
            return
        if field_id and field_id in can:
            f[field_id] = value
        else:
            extra.append(line)

    if "labels" not in can:       # the label is what makes a retry safe, so don't go ahead without it
        raise JiraError(f"tickets in {project} can't be given labels when they are created: add Labels to its create screen", 400)
    f["labels"] = [p["feature"], label]
    put("duedate", p.get("due_date"), f"Due: {p.get('due_date')}")
    owner = names.get(p.get("assignee") or "")
    put(b.owner, owner, f"Owner: {owner}")
    put(b.estimate, p.get("estimate_days"), f"Estimate: {p.get('estimate_days')}d")
    text = [p.get("description") or "", "\n".join(extra)]
    if p.get("quote"):
        text.append(f"From meeting {p['meeting_id']}: \"{p['quote']}\"")
    text.append(f"Approved in StatusQuo by {names.get(by, by)}.")
    f["description"] = from_text("\n\n".join(t for t in text if t.strip()))
    return f
