"""Layer 4: validation. Gemini checks Gemini; Python makes the call.

Free deterministic checks run first (speakers, invented ticket keys, shape). Then a
second Gemini pass reports which required facts the text contains, which forbidden
things it says, and any unplanned blockers, dates, status claims or ticket keys.
Python compares that report against the brief and decides pass/fail.
"""
from __future__ import annotations

import re
from typing import Any

TICKET_RE = re.compile(r"\b(PLAT|BILL|MOB)-\d{2,4}\b")
# 'ticket' from the checker is a warning: invented keys are already caught deterministically.
FAIL_UNPLANNED = {"blocker", "date", "work"}  # 'risk' and 'status' are warnings only

VALIDATION_SCHEMA = {
    "type": "object",
    "properties": {
        "required": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "present": {"type": "boolean"}, "evidence": {"type": "string"}},
            "required": ["id", "present", "evidence"]}},
        "forbidden": {"type": "array", "items": {"type": "object", "properties": {
            "id": {"type": "string"}, "violated": {"type": "boolean"}, "evidence": {"type": "string"}},
            "required": ["id", "violated", "evidence"]}},
        "unplanned": {"type": "array", "items": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["blocker", "risk", "date", "status", "ticket", "work"]},
            "quote": {"type": "string"}}, "required": ["kind", "quote"]}},
    },
    "required": ["required", "forbidden", "unplanned"],
}


def all_facts(kind: str, item: dict[str, Any]) -> list[dict[str, Any]]:
    if kind == "figma":
        return [f for t in item["threads"] for f in t["facts"]]
    return item["facts"]


def to_text(kind: str, out: dict[str, Any]) -> str:
    if kind == "transcript":
        return "\n".join(f"[{l['t']}] {l['speaker']}: {l['text']}" for l in out["lines"])
    if kind == "slack":
        return "\n".join(f"(+{m['minute']}m) {m['user']}: {m['text']}" for m in out["messages"])
    return "\n\n".join(f"Thread {t['index']}:\n" + "\n".join(f"  {c['user']}: {c['text']}" for c in t["comments"])
                       for t in out["threads"])


def deterministic_checks(kind: str, item: dict[str, Any], out: dict[str, Any], world: dict[str, Any],
                         known_tickets: set[str]) -> list[str]:
    names = {p["id"]: p["name"] for p in world["people"]}
    allowed = {names[p] for p in item.get("attendees", item.get("participants", []))}
    problems: list[str] = []
    if kind == "transcript":
        rows = out.get("lines") or []
        if len(rows) < 8:
            problems.append(f"too short: {len(rows)} lines")
        speakers = {r["speaker"] for r in rows}
        bad = {s for s in speakers if s not in allowed and not s.lower().startswith("unknown")}
        if bad:
            problems.append(f"speakers not in the attendee list: {sorted(bad)}")
        silent = allowed - speakers
        if silent and item["kind"] != "director_review":
            problems.append(f"attendees who never speak: {sorted(silent)}")
    elif kind == "slack":
        rows = out.get("messages") or []
        if not rows:
            problems.append("no messages")
        bad = {m["user"] for m in rows if m["user"] not in allowed}
        if bad:
            problems.append(f"users not in the participant list: {sorted(bad)}")
    else:
        got = {t["index"] for t in out.get("threads", [])}
        want = set(range(len(item["threads"])))
        if got != want:
            problems.append(f"thread indexes {sorted(got)} != expected {sorted(want)}")
        bad = {c["user"] for t in out.get("threads", []) for c in t["comments"] if c["user"] not in allowed}
        if bad:
            problems.append(f"users not in the participant list: {sorted(bad)}")
    try:
        text = to_text(kind, out)
    except (KeyError, TypeError) as e:
        return problems + [f"malformed output: {e}"]
    planned = {m.group(0) for f in all_facts(kind, item) for m in TICKET_RE.finditer(f["text"])}
    for m in TICKET_RE.finditer(text):
        key = m.group(0)
        if key not in known_tickets:
            problems.append(f"invented ticket key {key}")
        elif key not in planned and item.get("kind") == "kickoff":
            problems.append(f"ticket key {key} read out in a kickoff (tickets don't exist yet)")
    return problems


def validation_prompt(kind: str, item: dict[str, Any], text: str) -> str:
    facts = "\n".join(f"[{f['id']}] {f['text']}" for f in all_facts(kind, item)) or "(none)"
    negs = "\n".join(f"[{n['id']}] {n['text']}" for n in item["must_not"]) or "(none)"
    label = {"transcript": "meeting transcript", "slack": "Slack thread", "figma": "set of Figma comment threads"}[kind]
    return f"""You are a strict checker for a synthetic dataset. Below is a generated {label} and its spec.

REQUIRED FACTS (each must be clearly conveyed; paraphrase is fine; if a person is named, that person must be the one who says it):
{facts}

FORBIDDEN (the text must not do these):
{negs}

TEXT:
<<<
{text}
>>>

Answer:
1. For every required fact id: present true/false, with the shortest quote that shows it (or "" if absent).
2. For every forbidden id: violated true/false, with a quote if violated.
3. List UNPLANNED claims that are NOT covered by any required fact, each with a kind:
   - blocker: a concrete problem that is stopping or breaking work right now (an error, an outage, a missing access/key, a dependency that isn't delivered).
   - risk: a vague worry or possibility ("timeline is tight", "might get pulled in", "vendors have quirks").
   - date: a specific calendar date or deadline for work, not one already in a required fact. The meeting's own date ({item.get('date', 'n/a')}) and relative days ("yesterday", "next week") don't count.
   - status: a claim about a feature's or task's progress.
   - work: a person claims to be building a specific engineering task, feature or component that no required fact gives them (e.g. "I'm on the invoice PDF templates"). Follow-up actions do NOT count: writing notes, updating a doc or Figma file, reviewing, pairing or helping a teammate, asking someone, reaching out to another team, setup, meetings.
   - ticket: a Jira ticket key.
   Ignore small talk, filler and pleasantries.

Return JSON with keys required, forbidden, unplanned."""


def judge(kind: str, item: dict[str, Any], report: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    problems, warnings = [], []
    want = {f["id"]: f for f in all_facts(kind, item)}
    got = {r["id"]: r for r in report.get("required", [])}
    for fid, f in want.items():
        if fid in ("",):
            continue
        if f["kind"] == "chatter" and kind == "slack" and len(want) == 1:
            continue  # casual chat: any topic-appropriate thread is fine
        if not got.get(fid, {}).get("present"):
            problems.append(f"missing {fid}: {f['text']}")
    for r in report.get("forbidden", []):
        if r.get("violated"):
            problems.append(f"violated {r['id']}: {r.get('evidence', '')[:160]}")
    for u in report.get("unplanned", []):
        msg = f"unplanned {u['kind']}: {u['quote'][:160]}"
        (problems if u["kind"] in FAIL_UNPLANNED else warnings).append(msg)
    return not problems, problems, warnings
