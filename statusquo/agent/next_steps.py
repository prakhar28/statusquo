"""\"What should I work on first?\", for anyone. No model calls, and only permitted data.

intent()  is this question asking what to do next, and for whom?
plan()    an ordered list of steps, each with a reason and citations:
            someone with open tickets        their own tickets
            someone without (a director, a manager, a designer, an engineer who is done)
                                             what needs attention in the features they can see

Order for someone's own tickets:
  1 unblock    blocked: nothing on it can finish until this moves, and the wait delays the feature
  2 respond    a reviewer asked for changes, or approved it and it only needs merging
  3 continue   In Progress (first anything that has gone idle)
  4 start      To Do
  5 wait       In Review with no answer yet: someone else has to act
Within a group, the feature furthest behind its Jira due date comes first.
Order for attention: feature by feature, furthest behind first; in each one blockers, then
conflicting dates, then idle tickets, then (engineers only) reviews and unassigned work.
"""
from __future__ import annotations

import re
from datetime import date

from ..corpus import Evidence
from . import checks as C

LEADS = {"director", "em", "pm"}
_DO = (r"(?:work(?:ing)? on|focus|start|begin|tackle|pick up|prioriti[sz]e|finish|take on|get done|"
       r"(?:do|look at) (?:first|next|now|right now|today|tomorrow|this week)|do\s*[?.!]*$)")
_MODAL = r"(?:should|must|shall|need to|needs to|have to|has to|ought to)"
# Status questions that also contain words like these ("anything I should worry about?") don't match.
STATUS = re.compile(r"\bstatus|track|block|stuck|slow|\bdates?\b|\blate\b|delay|risk|slip|\bhit\b|\bmiss|\bship|launch|"
                    r"\bcheck|worr|progress|problem|issue|happening|going|update|behind|ready|\bdone\b|finish|release|"
                    r"deadline|\bschedule|\bstand\b|\bdue\b|overview|summar|health|stale|idle|disagree|contradict|\brepo|pull request|\bhow(?:'s| is| are)\b", re.I)


def intent(question: str, asker: str, names: dict[str, str]) -> dict | None:
    """{"subject": person id, or None for a whole team} when the question asks what to do next."""
    q = " ".join(question.lower().replace("’", "'").split())
    who = "|".join(sorted(map(re.escape, names), key=len, reverse=True))
    subj = rf"(?P<s>i|we|my team|our team|the team|{who})"
    for pat in (rf"\b(?:should|must|shall|do|does)\s+{subj}\s+(?:need to |have to )?(?:\w+ )?{_DO}",
                rf"\b{subj}\s+{_MODAL}\s+(?:\w+ )?{_DO}",
                rf"\b(?:where|what) (?:should|do|does) {subj} start\b",
                rf"\b(?P<s>my|our|(?:{who})'s)\s+(?:\w+ ){{0,2}}(?:priority|priorities|next (?:task|ticket|step)|to-?do)",
                rf"\bneeds? (?P<s>my|our|(?:{who})'s) attention",
                rf"\bon (?P<s>my|our|(?:{who})'s) plate\b",
                rf"\bmost (?:important|urgent|pressing)\b.*\bfor (?P<s>me|us|my team|our team|{who})\b",
                rf"\bnext for (?P<s>me|us|my team|our team|{who})\b",
                r"\bhelp (?P<s>me|us) (?:to )?prioriti[sz]e\b"):
        m = re.search(pat, q)
        if m:
            s = m.group("s").removesuffix("'s")
            return {"subject": asker if s in ("i", "my", "me") else names.get(s)}
    return None


def is_status_question(question: str) -> bool:
    return bool(STATUS.search(question))


# ------------------------------------------------------------------ facts

_SENTENCE = C.SENTENCE


def blocked_now(evidence: list[Evidence], keys: set[str]) -> set[str]:
    """Tickets whose latest blocked/unblocked statement says blocked. A sentence counts only if it
    names that one ticket: "starting MOB-108. MOB-103 is still blocked" says nothing about MOB-108."""
    state: dict[str, bool] = {}
    for e in sorted(evidence, key=lambda e: e.at or ""):
        if e.source not in ("meeting", "slack"):
            continue
        for line in e.text.splitlines():
            for sent in _SENTENCE.split(line):
                named = set(C.TICKET.findall(sent)) & keys
                if len(named) != 1:
                    continue
                if C.RESOLVED.search(sent) or C.NO_BLOCK.search(sent):
                    state[named.pop()] = False
                elif C.BLOCK.search(sent):
                    state[named.pop()] = True
    return {k for k, v in state.items() if v}


def _quote(b: dict, evidence: list[Evidence], limit: int = 260) -> str:
    """What was said when the blocker was first raised: from the sentence that says blocked, whole sentences."""
    e = next((e for e in evidence if e.id == b["citations"][0]), None)
    line = next((x for x in (e.text.splitlines() if e else []) if x.strip().startswith(b["first_quote"])), b["first_quote"])
    sents = _SENTENCE.split(C.SPEAKER.sub("", line.strip()).strip())
    start = next((i for i, x in enumerate(sents) if C.BLOCK.search(x)), 0)
    out = sents[start]
    for x in sents[start + 1:]:
        if len(out) + len(x) + 1 > limit:
            break
        out += " " + x
    return out


def _review(acts: list[dict]) -> str | None:
    """The last thing that happened in review: "review_approved", "review_changes_requested", or None."""
    last = None
    for a in acts:
        if a["what"].startswith("review_"):
            last = a["what"]
        elif a["what"] in ("commit", "pr_opened") and last != "review_approved":
            last = None      # the author has answered; it's the reviewer's turn again
    return last


# ------------------------------------------------------------------ the plan

def plan(subject: str | None, asker: str, tickets: list[dict], evidence: list[Evidence], checks: dict,
         wanted: set[str], as_of: date, people: dict[str, dict], features: dict[str, str]) -> dict:
    """`tickets` and `evidence` are what the access-filtered read released to the asker, so when
    they ask about somebody else, only the tickets the asker may see are listed."""
    proj = {p["feature"]: p for p in checks["projections"]}
    work = [t for t in tickets if t["issuetype"] != "Epic" and len(t["scope"]) == 1 and t["scope"][0] in wanted
            and C.d(t["created"]) <= as_of and C.status_at(t, as_of) != "Done"]
    mine = [t for t in work if subject and t["assignee"] == subject]
    dev = subject is not None and people.get(subject, {}).get("role") == "dev"
    if mine:
        steps = _own(mine, evidence, checks, proj, as_of, features)
    else:
        steps = _attention(work if dev else [], evidence, checks, proj, as_of, people, features)
    because = [s.pop("because") for s in steps]
    return {"subject": subject, "because": because[0] if because else "", "basis": "own_tickets" if mine else "attention", "steps": steps}


def _behind(f: str, proj: dict) -> tuple:
    p = proj.get(f, {})
    slack = p.get("slack_working_days")
    # No projection means nobody is working on it: as bad as being behind.
    return ({"off_track": 0, "at_risk": 1}.get(p.get("verdict"), 2), slack if slack is not None else -99, f)


def _standing(f: str, proj: dict, features: dict) -> str:
    p = proj.get(f)
    name = features.get(f, f)
    if not p or not p.get("jira_due"):
        return f"Part of {name}."
    if not p.get("projected_date"):
        return f"{name} is due {p['jira_due']} and nobody has worked on it in the last {C.STALE_DAYS} working days."
    return f"{name} is {p['verdict'].replace('_', ' ')}: due {p['jira_due']}, projected {p['projected_date']}."


def _step(id_, kind, feature, action, why, citations, ticket=None, because=None) -> dict:
    """`because` is a shorter reason for the summary line; plan() takes it out of the step."""
    return {"step": id_, "kind": kind, "feature": feature, "ticket": ticket, "action": action, "why": why,
            "because": because or why,
            "citations": list(dict.fromkeys(c for c in citations if c))}


def _own(mine, evidence, checks, proj, as_of, features) -> list[dict]:
    blocked = blocked_now(evidence, {t["key"] for t in mine})
    idle = {s["ticket"]: s["idle_working_days"] for s in checks["stale_tickets"]}
    rows = []
    for t in mine:
        k, f, st = t["key"], t["scope"][0], C.status_at(t, as_of)
        acts = C.activity_until(t, as_of)
        name, because = _named(t), None
        cites = [f"jira:{k}"] + ([acts[-1]["evidence_id"]] if acts else []) + proj.get(f, {}).get("citations", [])
        b = next((b for b in checks["blockers"] if b["status"] == "active" and k in b["blocked_tickets"]), None)
        size = f" Estimated at {t['estimate_days']:g} days." if t["estimate_days"] else ""
        rank, why = 0, ""
        if b and k in blocked:
            kind, action = "unblock", f"Get {name} unblocked"
            why = f"Reported as blocked since {b['first_raised']}, last on {b['last_mentioned']}. " + (
                f"{b['tracking_ticket']} tracks the blocker. " if b["tracked_in_jira"] else "No ticket tracks the blocker, so file one. ")
            because = why + _standing(f, proj, features)
            why += f"First report: \"{_quote(b, evidence)}\" "
            cites = [f"jira:{k}"] + b["citations"] + proj.get(f, {}).get("citations", [])
        elif st == "In Review":
            review = _review(acts)
            if review == "review_changes_requested":
                rank, kind, action, why = 1, "respond", f"Answer the review on {name}", "The reviewer asked for changes. "
            elif review == "review_approved":
                rank, kind, action, why = 1, "respond", f"Merge {name}", "It's approved. "
            else:
                rank, kind, action, why = 4, "wait", f"Check that {name} has a reviewer", "It's waiting for review, so someone else has to act. "
        elif st == "In Progress":
            rank, kind, action = 2, "continue", f"Continue {name}"
            if k in idle:
                action, why = f"Pick {name} back up", f"In Progress, but no activity for {idle[k]} working days. "
            else:
                why = "Already in progress. "
        else:
            rank, kind, action, why = 3, "start", f"Start {name}", f"Not started.{size} "
        rows.append(((rank, *_behind(f, proj), k not in idle, k),
                     _step(k, kind, f, action, why + _standing(f, proj, features), cites, k, because)))
    return [s for _, s in sorted(rows, key=lambda r: r[0])]


def _named(t: dict) -> str:
    return f"{t['key']} \"{t['summary']}\""


def _attention(others, evidence, checks, proj, as_of, people, features) -> list[dict]:
    def first(pid):
        return people[pid]["name"].split()[0] if pid in people else (pid or "nobody")

    out = []
    for f in sorted(proj, key=lambda f: _behind(f, proj)):
        p, name = proj[f], features.get(f, f)
        if p["verdict"] in ("shipped", "shipped_late"):
            continue
        stands, n = _standing(f, proj, features), len(out)
        for i, b in enumerate(b for b in checks["blockers"] if b["feature"] == f and b["status"] == "active"):
            said = f"{first(b['raised_by'])} raised it on {b['first_raised']}: \"{_quote(b, evidence)}\" "
            because = f"{first(b['raised_by'])} raised it on {b['first_raised']}. {stands}"
            if b["tracked_in_jira"]:
                out.append(_step(f"blocker:{f}:{i + 1}", "blocker", f, f"Chase the {name} blocker, {b['tracking_ticket']}",
                                 said + stands, b["citations"] + p["citations"], b["tracking_ticket"], because))
            else:
                out.append(_step(f"blocker:{f}:{i + 1}", "blocker", f, f"Get an owner and a ticket for the {name} blocker",
                                 f"No ticket tracks it. {said}" + stands, b["citations"] + p["citations"],
                                 because=f"No ticket tracks it. {because}"))
        for c in checks["date_conflicts"]:
            if c["feature"] == f:
                said = "; ".join(f"{x['date']} ({first(x['said_by'])}, {x['source']}, {x['said_on']})" for x in c["claims"])
                out.append(_step(f"date:{f}", "date", f, f"Settle the {name} date", f"People have given different dates: {said}. {stands}",
                                 [x["citation"] for x in c["claims"]] + p["citations"],
                                 because=f"People have given {len(c['dates'])} different dates. {stands}"))
        for s in checks["stale_tickets"]:
            if s["feature"] == f:
                now = f" {first(s['owner'])} has been on {', '.join(s['owner_recently_active_on'])}." if s["owner_recently_active_on"] else ""
                out.append(_step(f"idle:{s['ticket']}", "idle", f, f"Ask {first(s['owner'])} about {s['ticket']} \"{s['summary']}\"",
                                 f"In Progress, but no activity for {s['idle_working_days']} working days.{now} {stands}",
                                 s["citations"] + p["citations"], s["ticket"]))
        for t in others:
            if t["scope"][0] != f:
                continue
            st, acts = C.status_at(t, as_of), C.activity_until(t, as_of)
            cites = [f"jira:{t['key']}"] + ([acts[-1]["evidence_id"]] if acts else [])
            if st == "In Review" and _review(acts) is None:
                out.append(_step(f"review:{t['key']}", "review", f, f"Review {_named(t)} for {first(t['assignee'])}",
                                 f"It's waiting for a reviewer. {stands}", cites, t["key"]))
            elif st == "To Do" and not t["assignee"]:
                out.append(_step(f"start:{t['key']}", "start", f, f"Pick up {_named(t)}",
                                 f"Nobody is assigned. {stands}", cites, t["key"]))
        if len(out) == n and p["verdict"] in ("off_track", "at_risk"):
            out.append(_step(f"behind:{f}", "behind", f, f"Decide what to cut or move on {name}", stands, p["citations"]))
    return out


# ------------------------------------------------------------------ wording and comparison

def summary(plan_: dict, asker: str, people: dict[str, dict], where: str = "the features you can see") -> str:
    """The rules answer: the first step, then the next two. `where` is what the question covered."""
    subject, steps = plan_["subject"], plan_["steps"]
    name = people[subject]["name"].split()[0] if subject in people else None
    you = subject == asker
    lead = people.get(subject or asker, {}).get("role") in LEADS
    if plan_["basis"] == "attention":
        intro = "" if subject is None or lead else (
            f"You have no open tickets in {where}. " if you else f"{name} has no open tickets in {where}. ")
        if not steps:
            return intro + "Nothing needs attention right now: no open blockers, idle tickets, date conflicts or late features."
    else:
        intro = "" if you else f"This covers {name}'s tickets in {where}. "
    text = f"{intro}First, {_low(steps[0]['action'])}. {plan_['because']}"
    if len(steps) > 1:
        text += " After that, " + ", then ".join(_low(s["action"]) for s in steps[1:3]) + "."
    return text


def _low(s: str) -> str:
    return s[0].lower() + s[1:]


def disagreements(answer: dict, plan_: dict) -> list[dict]:
    """Where a model's order departs from the computed one: another first step, a step left out,
    or one the code doesn't know. Shown next to the answer, like checks.disagreements."""
    steps = {s["step"]: s for s in plan_["steps"]}
    got = [s.get("step") for s in answer.get("next_steps", [])]
    out = []

    def add(s, kind, what):
        out.append({"feature": s["feature"], "kind": kind, "what": what, "citations": s["citations"]})

    first = plan_["steps"][0] if plan_["steps"] else None
    if first and got and got[0] != first["step"] and first["step"] in got:
        add(first, "order", f"The calculation puts this first: {_low(first['action'])}.")
    for k, s in steps.items():
        if k not in got:
            add(s, "step", f"The answer leaves this out: {_low(s['action'])}.")
    for s in answer.get("next_steps", []):
        if s.get("step") not in steps:
            out.append({"feature": s.get("feature"), "kind": "step", "citations": s.get("citations") or [],
                        "what": f"This step isn't in the calculation: {_low(s.get('action') or 'unnamed')}."})
    return out
