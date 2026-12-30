"""Deterministic cross-checks. No model calls, and they only ever see permitted data
(the agent hands them the evidence and tickets it already fetched for the asker).

  stale_tickets   Jira says In Progress, but nothing happened on the ticket (status
                  change, comment, commit, PR, review) for >= 5 working days
  date_claims     every delivery date someone stated, with who, where and when, plus
                  the Jira due date; more than one distinct date is a contradiction
  blockers        blocker language in meetings and Slack, grouped into issues, with
                  whether a Jira ticket tracks it and whether it was resolved
  projection      remaining estimate / people actively working + 1 day QA (+5 if an
                  open blocker), compared with the Jira due date
The model gets these as tool output and decides what they mean; the rules answerer
(the offline baseline) uses them directly.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from ..corpus import Evidence, Tagger

STALE_DAYS = 5
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
DATE_RE = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b"
                     r"|\b(\d{1,2})/(\d{1,2})\b", re.I)
DELIVERY = re.compile(r"on track|launch|ship|land|release|date|target|deadline|deliver|go live|go-live|\bga\b|beta|"
                      r"timeline|\bhit\b|realistic|slip|push|move|finish|complete|ready|done by|eta", re.I)
NOT_DELIVERY = re.compile(r"design review|mocks|mockups|kickoff|\bsync\b|standup|retro|\bdemo\b|1:1|offsite|"
                          r"meeting|vacation|out of office|\bpto\b", re.I)
BLOCK = re.compile(r"\bblock(?:er|ers|ed|ing)?\b|\bwaiting on\b|\bstuck\b|\bunblock", re.I)
NO_BLOCK = re.compile(r"\bno blockers?\b|\bany blockers\b|don'?t have any blockers|nothing blocking|"
                      r"no blockers on|not blocked", re.I)
DOWNPLAY = re.compile(r"not (?:really )?a blocker|definitely not a blocker|isn'?t a blocker", re.I)
RESOLVED = re.compile(r"\bunblocked\b|\bresolved\b|\bfixed\b|no longer blocked|is enabled|got enabled|sorted out", re.I)
SENTENCE = re.compile(r"(?<=[.?!])\s+")
TRACKED_AS = re.compile(r"\btrack\w*\b[^.?!]*?\b(?:as|under|in|by)\s+[A-Z]{2,6}-\d{1,5}\b", re.I)
# "Priya is on BILL-106, with the Kafka thing blocking BILL-102": only the second is blocked.
BLOCKS_IT = re.compile(r"\b(?:block(?:s|ing)|block(?:er)? on)\s+[A-Z]{2,6}-\d{1,5}(?:(?:,? and |, )[A-Z]{2,6}-\d{1,5})*")
IF_STUCK = re.compile(r"\b(?:if|in case|unless) (?:i|we) (?:get|run|am|are) ", re.I)
TICKET = re.compile(r"\b([A-Z]{2,6}-\d{1,5})\b")
SPEAKER = re.compile(r"^(?:\[\d\d:\d\d\]|\d{4}-\d\d-\d\dT[\d:]+[-+]\d\d:\d\d)\s+([A-Z][\w'’-]+(?: [A-Z][\w'’-]+)?):")
STOP = set("""the a an and or but so to of in on for with at by from is are was were be been it its this that
these those we our you your they them i me my he she his her not no yes yeah um uh like just really still
also about into than then there here what when where which who how all any some can cant can't could would
should will wont won't have has had do does did done get got going go know think mean right okay ok well
team today yesterday tomorrow working work week day days issue issues problem thing things blocker blockers
blocked blocking waiting stuck unblock side update updates looking look need needs want same more much
because since after before until while being doing been make made keep sure""".split())


def d(s: str | None) -> date | None:
    return date.fromisoformat(s[:10]) if s else None


def working_days_between(a: date, b: date) -> int:
    """Weekdays strictly after a, up to and including b."""
    if b <= a:
        return 0
    n, x = 0, a
    while x < b:
        x += timedelta(days=1)
        if x.weekday() < 5:
            n += 1
    return n


def add_working_days(a: date, n: int) -> date:
    x = a
    while n > 0:
        x += timedelta(days=1)
        if x.weekday() < 5:
            n -= 1
    return x


# ------------------------------------------------------------------ tickets

def status_at(t: dict, as_of: date) -> str:
    st = None
    first = None
    for a in t["activity"]:
        if a["what"].startswith("status: "):
            frm, to = a["what"][8:].split(" -> ")
            if first is None:
                first = frm
            if d(a["at"]) <= as_of:
                st = to
    return st or first or t["status"]


def activity_until(t: dict, as_of: date) -> list[dict]:
    return [a for a in t["activity"] if d(a["at"]) <= as_of]


def stale_tickets(tickets: list[dict], as_of: date) -> list[dict]:
    out = []
    by_owner_recent: dict[str, set[str]] = defaultdict(set)
    for t in tickets:
        for a in activity_until(t, as_of):
            if working_days_between(d(a["at"]), as_of) < STALE_DAYS and a.get("by"):
                by_owner_recent[a["by"]].add(t["key"])
    for t in tickets:
        if t["issuetype"] == "Epic" or status_at(t, as_of) != "In Progress":
            continue
        acts = activity_until(t, as_of)
        last = d(acts[-1]["at"]) if acts else d(t["created"])
        idle = working_days_between(last, as_of)
        if idle >= STALE_DAYS:
            now_on = sorted(by_owner_recent.get(t["assignee"], set()) - {t["key"]})
            cites = [f"jira:{t['key']}"] + ([acts[-1]["evidence_id"]] if acts else [])
            out.append({"ticket": t["key"], "feature": t["scope"][0] if len(t["scope"]) == 1 else None,
                        "summary": t["summary"], "owner": t["assignee"], "last_activity": str(last),
                        "idle_working_days": idle, "owner_recently_active_on": now_on,
                        "citations": list(dict.fromkeys(cites))})
    return out


# ------------------------------------------------------------------ dates

def _line_speaker(line: str) -> str | None:
    m = SPEAKER.match(line.strip())
    return m.group(1) if m else None


def nearest(month: int, day: int, to: date) -> date | None:
    """The date with this month and day closest to `to`: people leave the year out, and in
    December "Jan 8" means next month."""
    found = []
    for y in (to.year - 1, to.year, to.year + 1):
        try:
            found.append(date(y, month, day))
        except ValueError:               # Feb 29, or a number that is no day
            pass
    return min(found, key=lambda d: abs(d - to), default=None)


def _parse_date(m: re.Match, said: date) -> date | None:
    """The date meant by someone who left the year out, on the day they said it."""
    if m.group(1):
        return nearest(MONTHS[m.group(1)[:3].lower()], int(m.group(2)), said)
    return nearest(int(m.group(3)), int(m.group(4)), said)


def date_claims(evidence: list[Evidence], tickets: list[dict], features: set[str], tagger: Tagger,
                as_of: date, names: dict[str, str]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for t in tickets:
        if t["issuetype"] == "Epic" and t["duedate"] and len(t["scope"]) == 1 and t["scope"][0] in features:
            out[t["scope"][0]].append({"date": t["duedate"], "source": "jira", "said_by": t["assignee"],
                                       "said_on": t["created"][:10], "quote": f"{t['key']} due date",
                                       "citation": f"jira:{t['key']}"})
    lo, hi = as_of - timedelta(days=21), as_of + timedelta(days=150)
    for e in evidence:
        if e.source not in ("meeting", "slack", "figma"):
            continue
        said = d(e.at) if e.at else as_of
        dated = [(ln, found) for ln in e.text.splitlines()
                 if (found := [_parse_date(m, said) for m in DATE_RE.finditer(ln)])]
        # a date first given for a design review stays a design-review date in this item
        other = {dt for ln, found in dated if NOT_DELIVERY.search(ln) for dt in found}
        for line, found in dated:
            if not DELIVERY.search(line) or NOT_DELIVERY.search(line):
                continue
            for dt in found:
                if not dt or not (lo <= dt <= hi) or dt in other:
                    continue
                feats = tagger.features(line) & features
                if not feats and len(e.scope) == 1:
                    feats = set(e.scope) & features
                if len(feats) != 1:
                    continue
                spk = _line_speaker(line)
                out[feats.pop()].append({"date": str(dt), "source": e.source,
                                         "said_by": names.get(spk.lower(), spk) if spk else None,
                                         "said_on": e.at[:10], "quote": line.strip()[:220], "citation": e.id})
    for f in out:
        out[f].sort(key=lambda c: (c["said_on"], c["citation"]))
    return dict(out)


def date_conflicts(claims: dict[str, list[dict]]) -> list[dict]:
    res = []
    for f, cs in claims.items():
        dates = sorted({c["date"] for c in cs})
        if len(dates) > 1:
            latest = {}
            for c in cs:  # latest claim of each distinct date
                latest[c["date"]] = c
            res.append({"feature": f, "dates": dates,
                        "claims": [{"date": k, "said_by": v["said_by"], "source": v["source"], "said_on": v["said_on"],
                                    "quote": v["quote"], "citation": v["citation"]} for k, v in sorted(latest.items())]})
    return res


# ------------------------------------------------------------------ blockers

def _terms(text: str, drop: set[str]) -> set[str]:
    words = re.findall(r"[a-z][a-z0-9]+", text.lower())
    return {w.rstrip("s") for w in words if len(w) >= 4 and w not in STOP and w not in drop}


@dataclass
class BlockerCluster:
    feature: str
    terms: set[str] = field(default_factory=set)
    tickets: set[str] = field(default_factory=set)      # named near it: used to recognise the same blocker again
    blocked: set[str] = field(default_factory=set)      # the ones said to be blocked
    mentions: list[dict] = field(default_factory=list)
    downplayed: list[dict] = field(default_factory=list)


def said_blocked(line: str, known) -> set[str]:
    """The tickets a line says are blocked: the ones in the sentence that says so, else in the closest
    sentence before it. "I finished MOB-107. MOB-103 is still stuck. We are blocked by the key" is
    about MOB-103 only. A ticket named as the one tracking the blocker isn't blocked by it."""
    out, before = set(), set()
    for sent in SENTENCE.split(line):
        named = {k for k in TICKET.findall(TRACKED_AS.sub("", sent)) if k in known}
        if BLOCK.search(sent) and not NO_BLOCK.search(sent) and not IF_STUCK.search(sent):
            direct = {k for m in BLOCKS_IT.finditer(sent) for k in TICKET.findall(m.group())} & named
            out |= direct or named or before
        before = named or before
    return out


def blockers(evidence: list[Evidence], tickets: list[dict], features: set[str], tagger: Tagger,
             as_of: date, names: dict[str, str], people_words: set[str]) -> list[dict]:
    drop = set(people_words)
    for f in tagger.world["features"]:
        drop |= set(re.findall(r"[a-z]+", f["name"].lower()))
    tix = {t["key"]: t for t in tickets}
    clusters: list[BlockerCluster] = []
    rows = []
    for e in sorted(evidence, key=lambda e: e.at):
        if e.source not in ("meeting", "slack"):
            continue
        lines = e.text.splitlines()
        for i, line in enumerate(lines):
            if NO_BLOCK.search(line) or not any(BLOCK.search(s) and not IF_STUCK.search(s) for s in SENTENCE.split(line)):
                continue
            ctx = " ".join(lines[max(0, i - 1): i + 2])
            feats = (tagger.features(line) | {tix[k]["scope"][0] for k in TICKET.findall(line)
                                               if k in tix and len(tix[k]["scope"]) == 1}) & features
            if not feats and len(e.scope) == 1:
                feats = set(e.scope) & features
            if len(feats) != 1:
                continue
            spk = _line_speaker(line)
            rows.append((feats.pop(), e, line, ctx, spk, bool(DOWNPLAY.search(line))))
    for feat, e, line, ctx, spk, down in rows:
        keys = {k for k in TICKET.findall(line) if k in tix} or {k for k in TICKET.findall(ctx) if k in tix}
        terms = _terms(ctx, drop)
        best = None
        for c in clusters:
            if c.feature != feat:
                continue
            if (keys & c.tickets) or len(terms & c.terms) >= 2:
                best = c
                break
        if best is None:
            best = BlockerCluster(feat)
            clusters.append(best)
        best.terms |= terms
        best.tickets |= keys
        best.blocked |= said_blocked(line, tix)
        m = {"said_by": names.get(spk.lower(), spk) if spk else None, "said_on": e.at[:10], "source": e.source,
             "quote": line.strip()[:220], "citation": e.id}
        (best.downplayed if down else best.mentions).append(m)

    out = []
    for c in clusters:
        if not c.mentions:
            continue
        explicit = re.compile(r"blocker on|blocked (?:on|by)|still blocked|is blocked|am blocked|are blocked", re.I)
        days = {m["said_on"] for m in c.mentions}
        if len(days) < 2 and not any(explicit.search(m["quote"]) for m in c.mentions):
            continue
        first, last = c.mentions[0], c.mentions[-1]
        near = {k for k in c.tickets if tix[k]["issuetype"] != "Epic"}
        # A ticket tracks the blocker if it was filed around/after it was raised and shares
        # at least two specific words with what people said, and isn't the blocked work itself.
        # A ticket approved from a meeting also says which work it blocks.
        tracking = None
        # Look at links first: a shared word or two is a guess, a link isn't.
        for t in sorted(tickets, key=lambda t: not set(t.get("blocks") or []) & near):
            if t["key"] in near or t["issuetype"] == "Epic" or d(t["created"]) > as_of:
                continue
            if d(t["created"]) < d(first["said_on"]) - timedelta(days=1):
                continue
            if set(t.get("blocks") or []) & near or len(_terms(t["summary"], drop) & c.terms) >= 2:
                tracking = t
                break
        quotes = " ".join(m["quote"] for m in c.mentions[-3:])
        resolved = bool(RESOLVED.search(quotes)) or (
            tracking is not None and status_at(tracking, as_of) == "Done")
        # Work that is finished isn't held up any more, whatever was said about it earlier.
        blocked = sorted(k for k in c.blocked & near if resolved or status_at(tix[k], as_of) != "Done")
        cites = list(dict.fromkeys([first["citation"], *[m["citation"] for m in c.mentions[-3:]]]))
        out.append({"feature": c.feature, "blocked_tickets": blocked,
                    "tracked_in_jira": tracking is not None, "tracking_ticket": tracking["key"] if tracking else None,
                    "status": "resolved" if resolved else "active",
                    "first_raised": first["said_on"], "raised_by": first["said_by"], "last_mentioned": last["said_on"],
                    "times_mentioned": len(c.mentions), "first_quote": first["quote"], "last_quote": last["quote"],
                    "downplayed": c.downplayed[-2:],
                    "citations": cites + ([f"jira:{tracking['key']}"] if tracking else [])})
    return out


# ------------------------------------------------------------------ projection

def projection(feature: str, tickets: list[dict], as_of: date, open_blocker: bool, stale: list[dict],
               waiting: set[str] = frozenset()) -> dict:
    """waiting: tickets that track an open blocker. The 5 days for the blocker already cover them, so
    one that nobody estimated isn't counted as work as well."""
    mine = [t for t in tickets if t["scope"] == [feature]]
    epic = next((t for t in mine if t["issuetype"] == "Epic"), None)
    work = [t for t in mine if t["issuetype"] != "Epic" and d(t["created"]) <= as_of]
    due = d(epic["duedate"]) if epic and epic["duedate"] else None
    remaining, active = 0.0, set()
    stale_keys = {s["ticket"] for s in stale}
    for t in work:
        st = status_at(t, as_of)
        acts = activity_until(t, as_of)
        if acts and working_days_between(d(acts[-1]["at"]), as_of) < STALE_DAYS and st not in ("Done",):
            active.add(t["assignee"])
        if st == "Done":
            continue
        if open_blocker and t["key"] in waiting and not t["estimate_days"]:
            continue
        est = t["estimate_days"] or 3.0
        if st == "In Review":
            remaining += 0.5
        elif st == "In Progress":
            started = next((a["at"] for a in acts if a["what"] == "status: To Do -> In Progress"), None)
            worked = len({a["at"][:10] for a in acts if started and a["at"] >= started})
            remaining += max(0.5, est - worked)
        else:
            remaining += est
    done = [t for t in work if status_at(t, as_of) == "Done"]
    res = {"feature": feature, "jira_due": str(due) if due else None,
           "tickets": {"total": len(work), "done": len(done)},
           "remaining_dev_days": round(remaining, 1), "people_active": sorted(active),
           "open_blocker": open_blocker, "stale_tickets": sorted(stale_keys & {t["key"] for t in work}),
           "citations": [f"jira:{epic['key']}"] if epic else []}
    if work and len(done) == len(work):
        last_done = max(d(a["at"]) for t in done for a in activity_until(t, as_of) if a["what"].endswith("-> Done"))
        res.update(projected_date=str(last_done), verdict="shipped" if not due or last_done <= due else "shipped_late",
                   slack_working_days=working_days_between(last_done, due) if due else None)
        return res
    if not active:
        res.update(projected_date=None, verdict="at_risk" if remaining else "unknown", slack_working_days=None,
                   note="work remains but nobody has worked on it in the last 5 working days")
        return res
    days = math.ceil(remaining / len(active)) + 1 + (5 if open_blocker else 0)
    proj = add_working_days(as_of, days)
    slack = (working_days_between(proj, due) if proj <= due else -working_days_between(due, proj)) if due else None
    if slack is None:
        verdict = "unknown"
    elif slack >= 3 and not open_blocker and not res["stale_tickets"]:
        verdict = "on_track"
    elif slack >= -2:
        verdict = "at_risk"
    else:
        verdict = "off_track"
    res.update(projected_date=str(proj), verdict=verdict, slack_working_days=slack)
    return res


# ------------------------------------------------------------------ the answer against the checks

def verdict_disagreements(verdicts: list[dict], checks: dict) -> list[dict]:
    """For an open question, which isn't expected to cover everything: only the verdicts it did state."""
    computed = {p["feature"]: p for p in checks["projections"]}
    return [{"feature": v["feature"], "kind": "verdict", "citations": p["citations"],
             "what": f"The answer says {v['verdict'].replace('_', ' ')}; the calculation says {p['verdict'].replace('_', ' ')}."}
            for v in verdicts if (p := computed.get(v.get("feature"))) and v.get("verdict") and v["verdict"] != p["verdict"]]


def disagreements(answer: dict, checks: dict) -> list[dict]:
    """Where a model's answer departs from what the code computed: another verdict, or a finding
    left out. Also where the code itself had only someone's word that a blocker is gone. The model may have a good reason, or a planted message may have swayed it, so the
    answer is shown with these next to it rather than corrected."""
    out = []

    def add(feature, kind, what, citations):
        out.append({"feature": feature, "kind": kind, "what": what, "citations": citations})

    said = {f.get("feature"): f.get("verdict") for f in answer.get("features", [])}
    computed = [(p["feature"], p["verdict"], p["citations"]) for p in checks["projections"]]
    computed += [(g["feature"], "unknown", g["citations"]) for g in checks.get("github", [])]
    for feature, verdict, cites in computed:
        got = said.get(feature)
        if got != verdict:
            add(feature, "verdict", f"The answer says {got.replace('_', ' ')}" if got else "The answer gives no verdict", cites)
            out[-1]["what"] += f"; the calculation says {verdict.replace('_', ' ')}."

    for b in checks["blockers"]:
        if b["tracked_in_jira"]:
            continue
        if b["status"] == "resolved":   # one message saying "fixed" is enough to get here, so say so
            add(b["feature"], "unconfirmed", "A blocker counts as resolved only because someone said so; no ticket "
                f"confirms it: \"{b['first_quote']}\"", b["citations"])
            continue
        if not any(x.get("feature") == b["feature"] and x.get("status") == "active" and not x.get("tracked_in_jira")
                   and set(x.get("citations") or []) & set(b["citations"]) for x in answer.get("blockers", [])):
            add(b["feature"], "blocker", f"The answer doesn't list an open blocker with no ticket: \"{b['last_quote']}\"",
                b["citations"])

    listed = {x.get("ticket") for x in answer.get("stale_tickets", [])}
    for t in checks["stale_tickets"]:
        if t["ticket"] not in listed:
            add(t["feature"], "stale_ticket", f"The answer doesn't mention that {t['ticket']} is In Progress with no "
                f"activity for {t['idle_working_days']} working days.", t["citations"])

    raised = {(c.get("feature"), c.get("topic")) for c in answer.get("contradictions", [])}
    for c in checks["date_conflicts"]:
        # The model sometimes files a date conflict under another topic (Q-007 on Dec 25: "status").
        # That counts as raised when the answer also lists at least two of the dates.
        listed_dates = {x.get("date") for x in answer.get("dates", []) if x.get("feature") == c["feature"]}
        under_another_topic = any(f == c["feature"] for f, _ in raised) and len(listed_dates & set(c["dates"])) >= 2
        if (c["feature"], "date") not in raised and not under_another_topic:
            add(c["feature"], "date", f"The answer doesn't say that sources give different dates: {', '.join(c['dates'])}.",
                [x["citation"] for x in c["claims"]])
    return out


# ------------------------------------------------------------------ connected GitHub repositories

RECENT_DAYS = 7


def github_activity(feature: str, repo: str, data: dict, released: set[str], as_of: date) -> dict:
    """What a real repository shows as of a day: open pull requests with how long they've
    waited, what merged in the last 7 days, open issues, and the last activity. `released`
    limits it to items the access-filtered read returned, so everything here can be cited."""
    since = as_of - timedelta(days=RECENT_DAYS)
    open_prs, merged, issues, commits, last = [], [], [], [], None
    for i in data["items"]:
        acts = [a for a in i["activity"] if d(a["at"]) <= as_of]
        if i["id"] not in released or not acts:
            continue
        if last is None or acts[-1]["at"] > last["at"]:
            last = {"at": acts[-1]["at"], "citation": i["id"]}
        what = {a["what"] for a in acts}
        row = {"number": i["number"], "title": i["title"], "author": i["author"], "opened": acts[0]["at"][:10],
               "url": i["url"], "citation": i["id"]}
        if i["kind"] == "commit":
            if i["number"] is None and d(acts[-1]["at"]) > since:   # on the default branch
                commits.append(i["id"])
        elif "pr_merged" in what:
            at = next(a["at"] for a in acts if a["what"] == "pr_merged")
            if d(at) > since:
                merged.append({**row, "merged": at[:10]})
        elif "closed" in what:
            continue
        elif i["kind"] == "issue":
            issues.append(row)
        else:
            # Commits can be older than the pull request; what counts is the latest of either.
            opened = next(a["at"] for a in acts if a["what"] == "pr_opened")
            idle = working_days_between(d(acts[-1]["at"]), as_of)
            open_prs.append({**row, "opened": opened[:10], "draft": i["draft"],
                             "reviews": sum(w["what"].startswith("review_") for w in acts),
                             "idle_working_days": idle, "stale": idle >= STALE_DAYS})
    open_prs.sort(key=lambda x: (x["opened"], x["number"]))
    merged.sort(key=lambda x: (x["merged"], x["number"]), reverse=True)
    issues.sort(key=lambda x: (x["opened"], x["number"]))
    cites = [x["citation"] for x in open_prs + merged[:3]] + ([last["citation"]] if last else [])
    return {"feature": feature, "repo": repo, "synced_at": data["synced_at"], "sync_error": data["error"],
            "cut_short": data["cut_short"], "open_pull_requests": open_prs, "merged_last_7_days": merged,
            "commits_last_7_days": len(commits), "open_issues": issues,
            "last_activity": last["at"][:10] if last else None, "citations": list(dict.fromkeys(cites))}
