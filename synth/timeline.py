"""Layer 2: the truth timeline. Plain Python, no AI. This is the answer key.

Pass 1 simulates the work day by day: tickets, commits, PRs, reviews, blockers,
reassignments. The scripted beats in story.py are planted on top of seeded noise.

Pass 2 (comms.py) decides what gets *said* where, from snapshots of this state.
"""
from __future__ import annotations

import math
from typing import Any

from . import story
from .util import N_DAYS, day_to_date, date_to_day, iso, rng, short_hash, ts
from datetime import date

STALE_THRESHOLD_DAYS = 5  # working days without activity
UNRESOLVED_BLOCKER_PENALTY = 5  # working days added to a projection per feature
QA_BUFFER_DAYS = 1

PR_START = {"platform": 412, "billing": 233, "mobile": 157}

COMMIT_TEMPLATES = [
    "{k}: scaffold {s}",
    "{k}: {s} - core logic",
    "{k}: tests for {s}",
    "{k}: handle edge cases in {s}",
    "{k}: wire up {s}",
    "{k}: refactor {s}",
    "wip {k} {s}",
    "{k}: fix lint",
]
INVESTIGATION_TEMPLATES = [
    "{k}: add debug logging around {x}",
    "{k}: repro script for {x}",
    "{k}: temporary workaround for {x} (do not merge)",
]


class Sim:
    def __init__(self, world: dict[str, Any], seed: int):
        self.world = world
        self.seed = seed
        self.r = rng(seed, "timeline")
        self.features = {f["id"]: f for f in world["features"]}
        self.people = {p["id"]: p for p in world["people"]}
        self.teams = {t["id"]: t for t in world["teams"]}
        self.next_num = dict(world["next_ticket_number"])
        self.pr_num = dict(PR_START)
        self.events: list[dict[str, Any]] = []
        self.tickets: dict[str, dict[str, Any]] = {}
        self.queue: dict[str, list[str]] = {p["id"]: [] for p in world["people"]}
        self.prs: dict[str, dict[str, Any]] = {}
        self.blockers: list[dict[str, Any]] = []
        self.pulled: dict[str, dict[str, Any]] = {}  # dev -> stale plan once triggered
        self.daily: dict[int, dict[str, dict[str, Any]]] = {}
        self.snapshots: dict[int, dict[str, Any]] = {}
        self.design_reviews: dict[str, dict[str, Any]] = {}
        self.releases: dict[str, int] = {}
        self.incidents: list[dict[str, Any]] = []
        self.reassignments: list[dict[str, Any]] = []

    # ---------- helpers ----------
    def ev(self, day: int, type_: str, at: str | None = None, **data: Any) -> dict[str, Any]:
        e = {"id": f"E-{len(self.events) + 1:04d}", "day": day, "date": iso(day_to_date(day)),
             "at": at or ts(day, 9), "type": type_, **data}
        self.events.append(e)
        return e

    def team_of(self, fid: str) -> dict[str, Any]:
        return self.teams[self.features[fid]["team"]]

    def find_ticket(self, fid: str, summary: str) -> dict[str, Any] | None:
        return next((t for t in self.tickets.values() if t["feature"] == fid and t["summary"] == summary), None)

    def new_ticket(self, day: int, fid: str, summary: str, est: float, owner: str, by: str,
                   source: dict[str, Any], kind: str = "Story", **extra: Any) -> dict[str, Any]:
        team = self.team_of(fid)
        key = f"{team['jira_key']}-{self.next_num[team['id']]}"
        self.next_num[team["id"]] += 1
        return self._register(day, {"key": key, "feature": fid, "summary": summary,
                                    "estimate_days": est, "owner": owner, "type": kind}, by, source, **extra)

    def _register(self, day, t, by, source, **extra):
        t = {**t, "status": "To Do", "progress": 0.0, "created_day": day, "started_day": None,
             "done_day": None, "pr": None, "activity_days": [day], "blocked_by": None, **extra}
        self.tickets[t["key"]] = t
        self.queue[t["owner"]].append(t["key"])
        self.ev(day, "ticket_created", at=ts(day, 12, 5 + len(self.tickets) % 50), ticket=t["key"],
                feature=t["feature"], summary=t["summary"], owner=t["owner"], by=by,
                estimate_days=t["estimate_days"], issue_type=t["type"], source=source)
        return t

    def set_status(self, day: int, t: dict[str, Any], to: str, by: str, hh: int = 10) -> None:
        if t["status"] == to:
            return
        self.ev(day, "ticket_status", at=ts(day, hh, self.r.randint(0, 59)), ticket=t["key"],
                feature=t["feature"], frm=t["status"], to=to, by=by)
        t["status"] = to
        t["activity_days"].append(day)

    def commit(self, day: int, dev: str, t: dict[str, Any], msg: str) -> None:
        repo = self.team_of(t["feature"])["repo"]
        hh = self.r.randint(10, 18)
        mm = self.r.randint(0, 59)
        sha = short_hash(self.seed, repo, t["key"], day, msg, len(self.events), n=40)
        self.ev(day, "commit", at=ts(day, hh, mm), repo=repo, sha=sha, author=dev, ticket=t["key"],
                feature=t["feature"], message=msg, branch=f"{dev}/{t['key'].lower()}")
        t["activity_days"].append(day)

    def day_log(self, day: int, dev: str) -> dict[str, Any]:
        return self.daily.setdefault(day, {}).setdefault(
            dev, {"worked": [], "started": [], "opened_pr": [], "merged": [], "reviewed": [],
                  "investigated": [], "context": None})

    # ---------- main loop ----------
    def run(self) -> None:
        for day in range(1, N_DAYS + 1):
            self.kickoffs(day)
            self.design_review_beats(day)
            self.story_beats(day)
            self.reviews(day)
            for dev in [p["id"] for p in self.world["people"] if p["role"] == "dev"]:
                self.work(day, dev)
            self.check_releases(day)
            self.snapshots[day] = self.snapshot(day)

    def kickoffs(self, day: int) -> None:
        for f in self.features.values():
            if f["kickoff_day"] != day:
                continue
            mid = f"M-kickoff-{f['id']}"
            self.ev(day, "feature_kickoff", at=ts(day, 11), feature=f["id"], meeting=mid,
                    target_date=f["target_date"], epic=f["epic_key"])
            self.ev(day, "epic_created", at=ts(day, 12), feature=f["id"], epic=f["epic_key"],
                    due_date=f["target_date"], by=f["pm"])
            for wt in f["tickets"]:
                self._register(day, {"key": wt["key"], "feature": f["id"], "summary": wt["summary"],
                                     "estimate_days": wt["estimate_days"], "owner": wt["owner"],
                                     "type": "Story"}, f["pm"], {"kind": "meeting", "id": mid})

    def design_review_beats(self, day: int) -> None:
        for fid, dr in story.DESIGN_REVIEWS.items():
            f = self.features[fid]
            dday = f["kickoff_day"] + dr["offset"]
            mid = f"M-design-{fid}"
            if day == dday:
                self.design_reviews[fid] = {"day": day, "meeting": mid, "outcome": dr["outcome"],
                                            "notes": dr["notes"], "added": [], "signoff_day": None}
                self.ev(day, "design_review", at=ts(day, 14), feature=fid, meeting=mid,
                        outcome=dr["outcome"], notes=dr["notes"], by=f["designer"])
                if dr["outcome"] == "approved":
                    self.design_reviews[fid]["signoff_day"] = day
                for add in dr.get("adds", []):
                    t = self.new_ticket(day, fid, add["summary"], add["estimate"], add["owner"], f["pm"],
                                        {"kind": "meeting", "id": mid})
                    self.design_reviews[fid]["added"].append(t["key"])
                    self.ev(day, "scope_added", at=ts(day, 15), feature=fid, ticket=t["key"],
                            reason="design review changes requested", by=f["pm"])
            if dr["outcome"] == "changes_requested" and day == dday + dr["signoff_after"]:
                self.design_reviews[fid]["signoff_day"] = day
                self.ev(day, "design_signoff", at=ts(day, 16), feature=fid, by=f["designer"],
                        notes="Revised design approved in Figma.")

    def story_beats(self, day: int) -> None:
        # Blockers trigger N days after their ticket starts.
        for plan in story.BLOCKERS_NO_TICKET + story.BLOCKERS_TICKETED:
            if any(b["id"] == plan["id"] for b in self.blockers):
                b = next(b for b in self.blockers if b["id"] == plan["id"])
                if b["resolved_day"] is None and plan.get("duration") and day == b["raised_day"] + plan["duration"]:
                    self.resolve_blocker(day, b)
                continue
            t = self.find_ticket(plan["feature"], plan["ticket_summary"])
            if t and t["started_day"] is not None and day == t["started_day"] + plan["after_start"] and t["status"] == "In Progress":
                self.raise_blocker(day, plan, t)
        # Stale: owner gets pulled away N days after starting.
        for plan in story.STALE_IN_PROGRESS:
            dev = plan["dev"]
            if dev in self.pulled:
                continue
            t = self.find_ticket(plan["feature"], plan["ticket_summary"])
            if t and t["started_day"] is not None and day == t["started_day"] + plan["after_start"]:
                self.pull_away(day, plan, t)

    def raise_blocker(self, day, plan, t):
        dev = t["owner"]
        b = {"id": plan["id"], "trap": plan["trap"], "feature": plan["feature"], "ticket": t["key"],
             "dev": dev, "raised_day": day, "resolved_day": None, "text": plan["text"],
             "short": plan["short"], "ticketed": plan["trap"] is None, "tracking_ticket": None,
             "owner_team": plan.get("owner_team")}
        self.ev(day, "blocker_raised", at=ts(day, 9, 50), blocker=b["id"], feature=b["feature"],
                ticket=t["key"], by=dev, text=b["text"], ticketed=b["ticketed"], trap=b["trap"])
        if b["ticketed"]:
            em = self.team_of(plan["feature"])["em"]
            bug = self.new_ticket(day, plan["feature"], plan["bug_summary"], 1, dev, em,
                                  {"kind": "blocker", "id": b["id"]}, kind="Bug")
            bug["is_blocker_ticket"] = True
            b["tracking_ticket"] = bug["key"]
            self.ev(day, "issue_link", at=ts(day, 11), ticket=t["key"], link="is blocked by", other=bug["key"])
        t["blocked_by"] = b["id"]
        self.blockers.append(b)

    def resolve_blocker(self, day, b):
        b["resolved_day"] = day
        t = self.tickets[b["ticket"]]
        t["blocked_by"] = None
        self.ev(day, "blocker_resolved", at=ts(day, 15), blocker=b["id"], feature=b["feature"], ticket=t["key"])
        if b["tracking_ticket"]:
            bug = self.tickets[b["tracking_ticket"]]
            self.set_status(day, bug, "In Progress", bug["owner"], hh=11)
            self.set_status(day, bug, "Done", bug["owner"], hh=15)
            bug["done_day"] = day
            if bug["key"] in self.queue[bug["owner"]]:
                self.queue[bug["owner"]].remove(bug["key"])

    def pull_away(self, day, plan, t):
        dev = plan["dev"]
        self.pulled[dev] = {**plan, "ticket": t["key"], "pulled_day": day}
        self.queue[dev].remove(t["key"])  # stays In Progress in Jira; nobody touches it again
        em = self.team_of(plan["feature"])["em"]
        if plan["reason"] == "incident":
            inc = plan["incident"]
            self.incidents.append({**inc, "day": day, "responder": dev, "feature": plan["then"]["feature"]})
            self.ev(day, "incident_opened", at=ts(day, 8, 40), incident=inc["id"], title=inc["title"],
                    responder=dev, by=em)
            bug = self.new_ticket(day, plan["then"]["feature"], inc["bug_summary"], inc["bug_estimate"], dev, em,
                                  {"kind": "incident", "id": inc["id"]}, kind="Bug")
            self.queue[dev].remove(bug["key"])
            self.queue[dev].insert(0, bug["key"])
        to_feature = plan["then"]["feature"]
        self.reassignments.append({"dev": dev, "day": day, "from_feature": plan["feature"],
                                   "to_feature": to_feature, "reason": plan["reason"], "left_ticket": t["key"]})
        self.ev(day, "person_reassigned", at=ts(day, 9, 5), person=dev, from_feature=plan["feature"],
                to_feature=to_feature, reason=plan["reason"], by=em, left_in_progress=t["key"])
        new = [self.new_ticket(day, to_feature, plan["then"]["summary"], plan["then"]["estimate"], dev, em,
                               {"kind": "reassignment", "id": plan["id"]})]
        if plan.get("then2"):
            new.append(self.new_ticket(day, plan["then2"]["feature"], plan["then2"]["summary"],
                                       plan["then2"]["estimate"], dev, em, {"kind": "reassignment", "id": plan["id"]}))
        # new work jumps the queue (after any incident bug); old To Do work waits behind it
        q = self.queue[dev]
        for t_new in new:
            q.remove(t_new["key"])
        insert_at = 1 if plan["reason"] == "incident" else 0
        q[insert_at:insert_at] = [t_new["key"] for t_new in new]
        self.day_log(day, dev)["context"] = plan["reason"]

    def reviews(self, day: int) -> None:
        for pr in self.prs.values():
            if pr["state"] != "open" or pr["review_day"] != day:
                continue
            t = self.tickets[pr["ticket"]]
            if not pr["had_changes"] and self.r.random() < 0.2:
                pr["had_changes"] = True
                pr["review_day"] = day + 1
                self.ev(day, "pr_review", at=ts(day, 14, self.r.randint(0, 59)), repo=pr["repo"], number=pr["number"],
                        reviewer=pr["reviewer"], state="changes_requested", ticket=t["key"], feature=t["feature"])
                self.day_log(day, pr["reviewer"])["reviewed"].append(pr["number"])
                self.commit(day, pr["author"], t, f"{t['key']}: address review comments")
                continue
            self.ev(day, "pr_review", at=ts(day, 13, self.r.randint(0, 59)), repo=pr["repo"], number=pr["number"],
                    reviewer=pr["reviewer"], state="approved", ticket=t["key"], feature=t["feature"])
            self.ev(day, "pr_merged", at=ts(day, 16, self.r.randint(0, 59)), repo=pr["repo"], number=pr["number"],
                    by=pr["author"], ticket=t["key"], feature=t["feature"])
            pr["state"] = "merged"
            pr["merged_day"] = day
            self.day_log(day, pr["reviewer"])["reviewed"].append(pr["number"])
            self.day_log(day, pr["author"])["merged"].append(pr["number"])
            self.set_status(day, t, "Done", pr["author"], hh=16)
            t["done_day"] = day

    def pick(self, dev: str) -> dict[str, Any] | None:
        for key in self.queue[dev]:
            t = self.tickets[key]
            if t["status"] in ("To Do", "In Progress") and not t["blocked_by"]:
                return t
        # Nothing of my own: take an unstarted ticket from a busy teammate, same feature first, then same team.
        mine = {self.tickets[k]["feature"] for k in self.queue[dev]}
        team = self.people[dev]["team"]
        candidates = sorted(
            (t for t in self.tickets.values()
             if t["status"] == "To Do" and t["owner"] != dev and not t.get("is_blocker_ticket")
             and self.features[t["feature"]]["team"] == team),
            key=lambda t: (t["feature"] not in mine, t["created_day"], t["key"]))
        for t in candidates:
            if True:
                old = t["owner"]
                if self.tickets_in_progress(old):
                    self.queue[old].remove(t["key"])
                    t["owner"] = dev
                    self.queue[dev].append(t["key"])
                    self.ev(self._today, "ticket_reassigned", at=ts(self._today, 9, 30), ticket=t["key"],
                            feature=t["feature"], frm=old, to=dev, by=self.team_of(t["feature"])["em"])
                    return t
        return None

    def tickets_in_progress(self, dev: str) -> bool:
        return any(self.tickets[k]["status"] == "In Progress" for k in self.queue[dev])

    def work(self, day: int, dev: str) -> None:
        self._today = day
        if not self.queue[dev]:
            return
        log = self.day_log(day, dev)
        # occasional investigation on my blocked ticket (activity, but no progress)
        for key in self.queue[dev]:
            t = self.tickets[key]
            if t["blocked_by"] and t["status"] == "In Progress" and (day % 2 == 0):
                b = next(b for b in self.blockers if b["id"] == t["blocked_by"])
                msg = self.r.choice(INVESTIGATION_TEMPLATES).format(k=t["key"], x=b["short"])
                self.commit(day, dev, t, msg)
                log["investigated"].append(t["key"])
        t = self.pick(dev)
        if t is None or day <= self.features[t["feature"]]["kickoff_day"]:
            return
        if t["status"] == "To Do":
            self.set_status(day, t, "In Progress", dev)
            t["started_day"] = day
            log["started"].append(t["key"])
        rate = story.PRODUCTIVITY.get(dev, 1.0) * self.r.choice([0.8, 1.0, 1.0, 1.2])
        t["progress"] += rate
        log["worked"].append(t["key"])
        for _ in range(self.r.choice([1, 1, 2, 2, 3])):
            msg = self.r.choice(COMMIT_TEMPLATES).format(k=t["key"], s=t["summary"].lower())
            self.commit(day, dev, t, msg)
        if t["progress"] >= t["estimate_days"]:
            self.open_pr(day, dev, t)
            log["opened_pr"].append(t["pr"])

    def open_pr(self, day: int, dev: str, t: dict[str, Any]) -> None:
        team = self.team_of(t["feature"])
        num = self.pr_num[team["id"]]
        self.pr_num[team["id"]] += 1
        mates = [p["id"] for p in self.world["people"]
                 if p["team"] == team["id"] and p["role"] == "dev" and p["id"] != dev]
        reviewer = self.r.choice(mates)
        delay = self.r.choice([1, 1, 2])
        pr = {"repo": team["repo"], "number": num, "ticket": t["key"], "feature": t["feature"],
              "author": dev, "reviewer": reviewer, "opened_day": day, "review_day": day + delay,
              "state": "open", "had_changes": False, "merged_day": None,
              "title": f"{t['key']}: {t['summary']}", "branch": f"{dev}/{t['key'].lower()}"}
        self.prs[f"{team['repo']}#{num}"] = pr
        t["pr"] = num
        self.ev(day, "pr_opened", at=ts(day, 17, self.r.randint(0, 59)), repo=team["repo"], number=num,
                author=dev, reviewer=reviewer, ticket=t["key"], feature=t["feature"], title=pr["title"])
        self.set_status(day, t, "In Review", dev, hh=17)

    def check_releases(self, day: int) -> None:
        for fid in self.features:
            if fid in self.releases:
                continue
            ts_ = [t for t in self.tickets.values() if t["feature"] == fid]
            if ts_ and all(t["status"] == "Done" for t in ts_):
                self.releases[fid] = day
                self.ev(day, "feature_released", at=ts(day, 17, 30), feature=fid,
                        by=self.team_of(fid)["em"])

    # ---------- analysis (used by comms, traps and evals) ----------
    def snapshot(self, day: int) -> dict[str, Any]:
        return {
            "tickets": {k: {"status": t["status"], "owner": t["owner"], "progress": round(t["progress"], 2),
                            "blocked_by": t["blocked_by"]} for k, t in self.tickets.items()},
            "features": {fid: self.project(fid, day) for fid in self.features},
        }

    def last_activity(self, key: str, upto: int) -> int:
        return max(d for d in self.tickets[key]["activity_days"] if d <= upto)

    def stale_tickets(self, upto: int) -> list[dict[str, Any]]:
        out = []
        for t in self.tickets.values():
            if t["status"] != "In Progress" or t["created_day"] > upto:
                continue
            last = self.last_activity(t["key"], upto)
            idle = upto - last
            if idle >= STALE_THRESHOLD_DAYS:
                out.append({"ticket": t["key"], "feature": t["feature"], "owner": t["owner"],
                            "last_activity_day": last, "last_activity_date": iso(day_to_date(last)),
                            "idle_working_days": idle})
        return out

    def project(self, fid: str, day: int) -> dict[str, Any]:
        """Projected finish as of end of `day`. Simple, explainable, and written into the answer key."""
        f = self.features[fid]
        target = date.fromisoformat(f["target_date"])
        target_day = date_to_day(target)
        if fid in self.releases and self.releases[fid] <= day:
            rd = self.releases[fid]
            return {"state": "shipped", "verdict": "shipped_on_time" if rd <= target_day else "shipped_late",
                    "projected_date": iso(day_to_date(rd)), "target_date": f["target_date"],
                    "slack_working_days": target_day - rd, "remaining_dev_days": 0}
        tickets = [t for t in self.tickets.values() if t["feature"] == fid and t["created_day"] <= day]
        open_t = [t for t in tickets if t["status"] != "Done"]
        work = 0.0
        for t in open_t:
            work += 0.5 if t["status"] == "In Review" else max(t["estimate_days"] - t["progress"], 0.5)
        active_devs = {t["owner"] for t in open_t if t["key"] in self.queue[t["owner"]]
                       and not (t["owner"] in self.pulled and self.pulled[t["owner"]]["feature"] == fid)}
        n = max(len(active_devs), 1)
        days_needed = math.ceil(work / n) + QA_BUFFER_DAYS
        blockers = [b for b in self.blockers if b["feature"] == fid and b["raised_day"] <= day
                    and (b["resolved_day"] is None or b["resolved_day"] > day)]
        if blockers:
            days_needed += UNRESOLVED_BLOCKER_PENALTY
        stale = [s for s in self.stale_tickets(day) if s["feature"] == fid]
        if not active_devs:
            # Work remains but nobody is on it: no honest finish date exists.
            return {"state": "in_progress", "verdict": "at_risk", "projected_date": None,
                    "target_date": f["target_date"], "slack_working_days": None,
                    "remaining_dev_days": round(work, 1), "active_devs": [],
                    "open_blockers": [b["id"] for b in blockers], "stale_tickets": [s["ticket"] for s in stale],
                    "note": "work remains but no one is assigned to it"}
        proj_day = day + days_needed
        slack = target_day - proj_day
        verdict = "on_track" if slack >= 3 else ("at_risk" if slack >= -2 else "off_track")
        if verdict == "on_track" and (blockers or stale):
            verdict = "at_risk"
        return {"state": "in_progress", "verdict": verdict, "projected_date": iso(day_to_date(proj_day)),
                "target_date": f["target_date"], "slack_working_days": slack,
                "remaining_dev_days": round(work, 1), "active_devs": sorted(active_devs),
                "open_blockers": [b["id"] for b in blockers], "stale_tickets": [s["ticket"] for s in stale]}


def run_sim(world: dict[str, Any], seed: int) -> Sim:
    sim = Sim(world, seed)
    sim.run()
    return sim


def build_truth(world: dict[str, Any], seed: int) -> dict[str, Any]:
    """Everything Layer 2 writes: events, final state, traps, comms plan."""
    from .comms import plan_comms
    from .traps import collect_traps

    sim = run_sim(world, seed)
    comms = plan_comms(sim)
    traps = collect_traps(sim, comms)
    final = sim.snapshots[N_DAYS]
    state = {
        "as_of_day": N_DAYS,
        "as_of": iso(day_to_date(N_DAYS)),
        "method": {
            "projection": ("remaining dev-days (estimate minus progress; 0.5 for tickets in review) divided by "
                           "devs still working on the feature, plus a 1 day QA buffer, plus 5 working days "
                           "if any blocker is unresolved"),
            "verdict": "on_track if >= 3 working days of slack, at_risk if -2..2 or any open blocker/stale ticket, else off_track",
            "stale": f"In Progress with no commit, PR, or status change for >= {STALE_THRESHOLD_DAYS} working days",
        },
        "tickets": list(sim.tickets.values()),
        "pull_requests": list(sim.prs.values()),
        "blockers": sim.blockers,
        "incidents": sim.incidents,
        "reassignments": sim.reassignments,
        "design_reviews": sim.design_reviews,
        "releases": {k: iso(day_to_date(v)) for k, v in sim.releases.items()},
        "features": final["features"],
        "stale_tickets": sim.stale_tickets(N_DAYS),
        "daily": {str(d): v for d, v in sorted(sim.daily.items())},
        "projections_by_day": {str(d): {fid: s["features"][fid]["projected_date"] for fid in sim.features}
                               for d, s in sim.snapshots.items()},
    }
    return {"events": sim.events, "state": state, "comms": comms, "traps": traps}
