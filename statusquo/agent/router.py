"""Does this question need AI? Decided from the question, after the access check and before
any data is read. No model call, so deciding is free and the same every time.

    next_steps   "what should I work on first?"          code: it works out the order itself
    status       status, blockers, dates, idle work      code: it computes every part of the answer
    open         everything else: why, compare, who,     AI: it has to read what people wrote
                 what someone is doing, how to fix it...

Code gets a question only if it understands all of it: once feature and team names are taken out,
every word left must be one the status report covers. One unknown word and the question goes to
AI, because a slow answer is better than a canned one that misses the point.

Whether a model can be reached is a separate, later question (api/engine.py). If an open question
can't get one, the status report is given instead, and says so.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from ..corpus import Tagger
from ..retrieval import TEAM_WORD
from . import next_steps as N


@dataclass(frozen=True)
class Route:
    kind: str       # next_steps | status | open
    focus: str      # for status: what to lead with: status | blockers | dates | idle
    needs_ai: bool
    why: str        # plain words, shown with the answer

    def public(self) -> dict:
        return asdict(self)


# Asks for reasoning, or for something the report doesn't hold, even when all the words are familiar.
_OPEN = re.compile(
    r"\b(?:why|how come|who|whose|whom|when did|when was|how many|how much|how long|how do|how can|how should|how did|how would|"
    r"what if|what happened|what changed|what caused|instead of|of (?:launching|shipping|releasing|missing|slipping)|compared?|versus|vs|difference|explain|because)\b|"
    r"\b(?:should|could|can|would|must|do|did|does|has|have) (?:we|i|they|you|it|he|she|the team|my team) "
    r"(?!give|tell|show|stand|know|worry|be worried|see|miss|hit|have (?:any )?(?:block|risk|problem|issue|delay)|still|going|on track)", re.I)
# "Elena asked me: status of Mobile approvals?" is about the approvals, not about Elena.
_ON_BEHALF = re.compile(r"^[^:?.!]{0,40}\b(?:asked|wants|told|asks)\b[^:?.!]{0,30}:\s*", re.I)
_BARE_WHY = re.compile(r"[,\s]*\b(?:and )?why\s*[?.!]*\s*$", re.I)     # "what first, and why?": every step has its reason

_WORDS = frozenset("""
a an and any all am are do when as at be been but by for from given give get going has have i if in into is it its just me my of on or
our out so that the their them there these they this those to up us was we were what what's whats where where's which will with
you your please can could tell show need want hi hey hello thanks quick quickly
now right currently today yet still already week month sprint latest current recent recently real actual actually really overall
know should worry worried about anything something everything concerned aware
status check update updates report overview summary summarize summarise progress health healthy look looking stand stands state
how how's hows doing things thing happening
track off behind ahead schedule time ready done finished complete completed finish
block blocks blocked blocking blocker blockers stuck slow slowing slowed down waiting holding held hold
risk risks risky problem problems issue issues trouble delay delays delayed
date dates deadline deadlines due hit hits make miss misses missing missed slip slips slipping slipped late later on-time
ship ships shipping launch launching release releasing land landing
stale idle inactive activity untouched disagree disagrees conflict conflicts conflicting contradict contradictions sources
feature features project projects ticket tickets team teams work open active untracked jira
repo repository pull request requests prs merged
""".split())
_DATE = re.compile(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+\d{1,2}(?:st|nd|rd|th)?\b|\b\d{4}-\d{2}-\d{2}\b", re.I)
_FOCUS = (("dates", re.compile(r"\bdates?\b|deadline|\bslip|\bmiss|\blate\b|\bhit\b|\bdue\b|\bship|launch|releas|on time", re.I)),
          ("idle", re.compile(r"\bstale\b|\bidle\b|inactive|untouched", re.I)),
          ("blockers", re.compile(r"\bblock|\bstuck\b|\bslow|\bhold|\bheld\b|waiting", re.I)))


def route(question: str, asker: str, tagger: Tagger, names: dict[str, str]) -> Route:
    """names: lower-case full and first names -> person id."""
    q = _ON_BEHALF.sub("", " ".join(question.replace("’", "'").split()))
    todo = N.intent(q, asker, names)
    if todo and not N_EXTRA.search(_BARE_WHY.sub("", q)):
        return Route("next_steps", "status", False, "The order is worked out from the tickets, so no AI is needed.")

    low = q.lower()
    for marker, f in sorted(set(tagger.matches(q)), key=lambda m: -len(m[0])):
        # "SSO" is the feature. "APNs", "Kafka" or a ticket key is one thing inside it, which the report
        # doesn't single out, so those words stay and count as unknown.
        name = _feature_words(tagger, f)
        if set(re.findall(r"[a-z0-9]+", marker.lower())) & name and not re.fullmatch(r"[A-Z]+-\d+", marker):
            low = low.replace(marker.lower(), " ")
    low = _DATE.sub(" ", TEAM_WORD.sub(" ", low))
    if any(re.search(rf"\b{re.escape(n)}\b", low) for n, pid in names.items() if pid != asker):
        return Route("open", "status", True, "It is about a person, which the status report doesn't cover.")
    if _OPEN.search(low):
        return Route("open", "status", True, "It asks for an explanation or a detail, which takes reading what people wrote.")
    unknown = [w for w in re.findall(r"[a-z0-9][a-z0-9'-]*", low) if w not in _WORDS and w.removesuffix("'s") not in _WORDS]
    if unknown or not N.is_status_question(q):
        return Route("open", "status", True, "It asks for more than the status report covers.")
    focus = next((f for f, pat in _FOCUS if pat.search(q)), "status")
    return Route("status", focus, False, "Status, blockers and dates are computed from the sources, so no AI is needed.")


def _feature_words(tagger: Tagger, fid: str) -> set[str]:
    f = next(x for x in tagger.world["features"] if x["id"] == fid)
    names = [f["name"], fid] + (f.get("aliases") or [] if f.get("connected") else [])
    return {w for n in names for w in re.findall(r"[a-z0-9]+", n.lower())}


# "What should I work on first" with a second question attached needs more than the list.
N_EXTRA = re.compile(r"\b(?:why|how|who|explain|compare|because|instead)\b", re.I)


# ------------------------------------------------------------------ the code's own answer, to the point

def headline(focus: str, checks: dict, names: dict[str, str]) -> str | None:
    """The first sentence for a question about one part of the report, so that "what's blocking us?"
    and "are any dates slipping?" don't both open with the same list of verdicts."""
    if focus == "blockers":
        open_ = [b for b in checks["blockers"] if b["status"] == "active"]
        if not open_:
            return "Nothing is blocked right now, as far as the sources you can see show."
        parts = []
        for f in dict.fromkeys(b["feature"] for b in open_):
            mine = [b for b in open_ if b["feature"] == f]
            loose = sum(not b["tracked_in_jira"] for b in mine)
            parts.append(f"{names.get(f, f)} has {_n(len(mine), 'open blocker')}" +
                         ("" if not loose else ", with no Jira ticket" if loose == len(mine) else f", {loose} with no Jira ticket"))
        return "; ".join(parts) + "."
    if focus == "idle":
        idle = checks["stale_tickets"]
        return ("Idle for 5 or more working days while In Progress: " + ", ".join(f"{t['ticket']} ({names.get(t['feature'], t['feature'])})"
                for t in idle) + ".") if idle else "No ticket in progress has gone idle."
    if focus == "dates":
        groups: dict[str, list[str]] = {"Projected to miss the Jira date": [], "No date can be projected": [],
                                        "Projected to make it": [], "Already shipped": []}
        for p in checks["projections"]:
            n, due, proj = names.get(p["feature"], p["feature"]), p.get("jira_due"), p.get("projected_date")
            if p["verdict"] in ("shipped", "shipped_late"):
                groups["Already shipped"].append(n + (" (late)" if p["verdict"] == "shipped_late" else ""))
            elif not proj or not due:
                groups["No date can be projected"].append(n)
            else:
                groups["Projected to miss the Jira date" if proj > due else "Projected to make it"].append(f"{n} ({proj}, due {due})")
        out = [f"{k}: {', '.join(v)}." for k, v in groups.items() if v]
        return " ".join(out) or None
    return None


def facts(checks: dict, names: dict[str, str]) -> list[dict]:
    """What the code computed for each feature in scope, shown under every AI answer to an open
    question. The model has no part in it, so an answer swayed by a planted message is
    contradicted on the same screen."""
    out = []
    for p in checks["projections"]:
        f = p["feature"]
        bits = [p["verdict"].replace("_", " ")]
        if p.get("projected_date") and not p["verdict"].startswith("shipped"):
            bits.append(f"projected {p['projected_date']}" + (f", due {p['jira_due']}" if p.get("jira_due") else ""))
        cites = list(p["citations"])
        for b in checks["blockers"]:
            if b["feature"] == f and b["status"] == "active":
                bits.append("open blocker" + ("" if b["tracked_in_jira"] else " with no ticket"))
                cites += b["citations"][:2]
        idle = [t for t in checks["stale_tickets"] if t["feature"] == f]
        if idle:
            bits.append("idle: " + ", ".join(t["ticket"] for t in idle))
            cites += [c for t in idle for c in t["citations"][:1]]
        for c in checks["date_conflicts"]:
            if c["feature"] == f:
                bits.append(f"{len(c['dates'])} different dates stated")
                cites += [x["citation"] for x in c["claims"][:2]]
        out.append({"feature": f, "text": f"{names.get(f, f)}: {'; '.join(bits)}", "citations": list(dict.fromkeys(cites))})
    return out


def _n(n: int, one: str) -> str:
    return f"{n} {one}" + ("" if n == 1 else "s")
