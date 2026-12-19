"""Layer 2, pass 2: what gets said, where, by whom.

Meetings, Slack threads and Figma comment threads are planned here as lists of
facts that must come up (and things that must not), derived from the simulated
state. Gemini later writes the actual words in Layer 3, but the facts are fixed here,
so they are part of the answer key.
"""
from __future__ import annotations

from typing import Any

from . import story
from .util import N_DAYS, day_to_date, iso, ts

STANDUP_TIME = {"platform": (9, 30), "billing": (9, 45), "mobile": (10, 0)}
EMPM_SYNC_DAYS = [3, 8, 13, 18]  # Wednesdays
DIRECTOR_REVIEW_DAYS = [5, 10, 15, 20]  # Fridays
PM_AT_STANDUP_DAYS = {1, 6, 11, 16}  # Mondays

FILLER_TOPICS = [
    "where to get lunch on Friday",
    "the office coffee machine being broken again",
    "a funny cat video someone shared",
    "plans for the team offsite in November",
    "a new mechanical keyboard",
    "the Halloween costume contest",
    "a podcast recommendation",
    "who took the last conference room booking",
]

VERDICT_WORDS = {"on_track": "on track", "at_risk": "at risk", "off_track": "slipping",
                 "shipped_on_time": "shipped", "shipped_late": "shipped late"}


class Planner:
    def __init__(self, sim):
        self.sim = sim
        self.world = sim.world
        self.n_fact = 0
        self.n_neg = 0
        self.date_claims: list[dict[str, Any]] = []
        self.status_claims: list[dict[str, Any]] = []

    # ----- helpers -----
    def name(self, pid: str) -> str:
        return self.sim.people[pid]["name"]

    def first(self, pid: str) -> str:
        return self.name(pid).split()[0]

    def fact(self, kind: str, text: str, speaker: str | None = None, refs: list[str] | None = None,
             trap: str | None = None, **extra: Any) -> dict[str, Any]:
        self.n_fact += 1
        return {"id": f"F-{self.n_fact:04d}", "kind": kind, "speaker": speaker, "text": text,
                "refs": refs or [], "trap": trap, **extra}

    def neg(self, text: str, trap: str | None = None) -> dict[str, Any]:
        self.n_neg += 1
        return {"id": f"N-{self.n_neg:04d}", "text": text, "trap": trap}

    def tk(self, key: str) -> str:
        return f"{key} ({self.sim.tickets[key]['summary']})"

    def proj(self, fid: str, day: int) -> dict[str, Any]:
        return self.sim.snapshots[day]["features"][fid]

    def active_blockers(self, day: int, feature: str | None = None) -> list[dict[str, Any]]:
        return [b for b in self.sim.blockers if b["raised_day"] <= day
                and (b["resolved_day"] is None or b["resolved_day"] > day)
                and (feature is None or b["feature"] == feature)]

    def untracked_negs(self, day: int, teams: set[str] | None = None) -> list[dict[str, Any]]:
        out = []
        for b in self.active_blockers(day):
            if b["ticketed"]:
                continue
            if teams and self.sim.features[b["feature"]]["team"] not in teams:
                continue
            out.append(self.neg(f"No one says a Jira ticket exists, was filed, or will be filed for the "
                                f"{b['short']} problem.", trap=b["id"]))
        return out

    def claim(self, day: int, fid: str, by: str, where: dict[str, Any]) -> dict[str, Any]:
        """A status report on a feature. Optimistic reporters repeat the official target."""
        p = self.proj(fid, day)
        f = self.sim.features[fid]
        reporting = self.sim.people[by]["reporting"]
        if p["state"] == "shipped":
            verdict, date = p["verdict"], p["projected_date"]
        elif reporting == "optimistic":
            verdict, date = "on_track", f["target_date"]
        else:
            verdict = p["verdict"]
            date = p["projected_date"] if (p["verdict"] == "off_track" and p["projected_date"]) else f["target_date"]
        c = {"day": day, "feature": fid, "by": by, "claimed_verdict": verdict, "claimed_date": date,
             "true_verdict": p["verdict"], "true_projected_date": p["projected_date"], "where": where}
        self.status_claims.append(c)
        self.date_claims.append({"day": day, "feature": fid, "by": by, "date": date, "where": where,
                                 "kind": "status_report"})
        return c

    # ----- meetings -----
    def meetings(self) -> list[dict[str, Any]]:
        out = []
        for day in range(1, N_DAYS + 1):
            for f in self.sim.features.values():
                if f["kickoff_day"] == day:
                    out.append(self.kickoff(f))
            for t in self.world["teams"]:
                out.append(self.standup(day, t))
            for fid, dr in self.sim.design_reviews.items():
                if dr["day"] == day:
                    out.append(self.design_review(fid, dr))
            if day in EMPM_SYNC_DAYS:
                out.append(self.sync(day, director=False))
            if day in DIRECTOR_REVIEW_DAYS:
                out.append(self.sync(day, director=True))
        return out

    def kickoff(self, f: dict[str, Any]) -> dict[str, Any]:
        day = f["kickoff_day"]
        t = self.sim.teams[f["team"]]
        mid = f"M-kickoff-{f['id']}"
        attendees = [t["em"], f["pm"], f["designer"], *f["devs"]]
        dr_day = self.sim.design_reviews[f["id"]]["day"]
        facts = [
            self.fact("goal", f"{self.name(f['pm'])} explains the goal: {f['summary']}", f["pm"]),
            self.fact("date_claim", f"{self.name(f['pm'])} states the target launch date is "
                      f"{day_to_date_str(f['target_date'])}.", f["pm"], date=f["target_date"]),
            self.fact("decision", f"{self.name(f['designer'])} commits to having mocks ready for a design review on "
                      f"{fmt(dr_day)}.", f["designer"], date=iso(day_to_date(dr_day))),
        ]
        self.date_claims.append({"day": day, "feature": f["id"], "by": f["pm"], "date": f["target_date"],
                                 "where": {"kind": "meeting", "id": mid}, "kind": "kickoff"})
        for wt in f["tickets"]:
            facts.append(self.fact("ticket_assignment", f"{self.name(wt['owner'])} takes the work item "
                                   f"\"{wt['summary']}\" (estimated about {wt['estimate_days']} days).",
                                   wt["owner"], ticket_summary=wt["summary"], owner=wt["owner"]))
        negs = [self.neg("No one reads out Jira ticket keys; the tickets don't exist yet.")]
        return self.meeting(mid, "kickoff", day, (11, 0), 45, f"Kickoff: {f['name']}", attendees,
                            t["em"], facts, negs, feature=f["id"])

    def standup(self, day: int, team: dict[str, Any]) -> dict[str, Any]:
        devs = [p["id"] for p in self.world["people"] if p["team"] == team["id"] and p["role"] == "dev"]
        attendees = [team["em"], *devs] + ([team["pm"]] if day in PM_AT_STANDUP_DAYS else [])
        facts, negs = [], []
        for dev in devs:
            facts += self.dev_update(day, dev, negs)
        negs += self.untracked_negs(day, {team["id"]})
        mid = f"M-standup-{team['id']}-d{day:02d}"
        return self.meeting(mid, "standup", day, STANDUP_TIME[team["id"]], 15, f"{team['name']} daily standup",
                            attendees, team["em"], facts, negs, team=team["id"])

    def dev_update(self, day: int, dev: str, negs: list) -> list[dict[str, Any]]:
        sim = self.sim
        out = []
        y = sim.daily.get(day - 1, {}).get(dev) if day > 1 else None
        pulled = sim.pulled.get(dev)
        # announcement on the day someone is pulled away
        if pulled and pulled["pulled_day"] == day:
            if pulled["reason"] == "incident":
                inc = pulled["incident"]
                out.append(self.fact("reassignment", f"{self.name(dev)} says they're picking up the SEV-2 incident "
                                     f"{inc['id']} ({inc['title'].split(': ', 1)[1]}) today.", dev,
                                     refs=[pulled["id"]]))
            else:
                out.append(self.fact("reassignment", f"{self.name(dev)} says they're switching to help on "
                                     f"{sim.features[pulled['then']['feature']]['name']} starting today.", dev,
                                     refs=[pulled["id"]]))
        today = sim.daily.get(day, {}).get(dev)
        started_today = list(dict.fromkeys(today["started"])) if today else []
        if y and (y["worked"] or y["opened_pr"] or y["merged"]):
            bits = []
            if y["worked"]:
                bits.append("worked on " + ", ".join(self.tk(k) for k in dict.fromkeys(y["worked"])))
            if y["opened_pr"]:
                bits.append("opened PR " + ", ".join(f"#{n}" for n in y["opened_pr"]))
            if y["merged"]:
                bits.append("merged PR " + ", ".join(f"#{n}" for n in y["merged"]))
            out.append(self.fact("update", f"{self.name(dev)} says yesterday they " + "; ".join(bits) + ".", dev,
                                 tickets=list(dict.fromkeys(y["worked"]))))
        elif y is not None and started_today and not (y["reviewed"] or y["investigated"]):
            pass  # first day of work after the kickoff: covered by the "starting today" fact below
        elif y is not None and day > 1:
            rev = ", ".join(f"#{n}" for n in y["reviewed"])
            what = f"reviewed PR {rev}" if rev else "did code reviews and small cleanup"
            out.append(self.fact("update", f"{self.name(dev)} says yesterday they {what}"
                                 + ("." if started_today else " and is looking for the next work item to pick up."),
                                 dev))
        else:
            out.append(self.fact("update", f"{self.name(dev)} says they're waiting on the kickoff and will start "
                                 f"on their first work item after it.", dev))
        if started_today:
            out.append(self.fact("plan", f"{self.name(dev)} says they're starting "
                                 + ", ".join(self.tk(k) for k in started_today) + " today.", dev,
                                 tickets=started_today))
        # blockers on my tickets
        for b in self.active_blockers(day):
            if b["dev"] != dev:
                continue
            since = day - b["raised_day"]
            if since == 0:
                tone = " but downplays it" if sim.people[dev]["reporting"] == "understates" else ""
                out.append(self.fact("blocker", f"{self.name(dev)} raises a blocker on {self.tk(b['ticket'])}: "
                                     f"{b['text']}{tone}", dev, refs=[b["id"]], trap=(b["id"] if b["trap"] else None), blocker=b["id"]))
                if b["ticketed"]:
                    em = sim.teams[sim.features[b["feature"]]["team"]]["em"]
                    out.append(self.fact("ticket_reference", f"{self.name(em)} says they'll track it as "
                                         f"{b['tracking_ticket']} and link it to {b['ticket']}.", em,
                                         refs=[b["id"]], blocker=b["id"]))
            elif since % 2 == 0:
                out.append(self.fact("blocker", f"{self.name(dev)} says {b['ticket']} is still blocked by the "
                                     f"{b['short']} issue.", dev, refs=[b["id"]], trap=(b["id"] if b["trap"] else None), blocker=b["id"]))
        if b_res := [b for b in sim.blockers if b["dev"] == dev and b["resolved_day"] == day - 1]:
            for b in b_res:
                out.append(self.fact("blocker_resolved", f"{self.name(dev)} says the {b['short']} issue was "
                                     f"fixed yesterday and {b['ticket']} is unblocked.", dev, refs=[b["id"]]))
        if pulled and pulled["pulled_day"] < day:
            negs.append(self.neg(f"{self.name(dev)} does not claim any progress on {self.tk(pulled['ticket'])}.",
                                 trap=pulled["id"]))
        return out

    def design_review(self, fid: str, dr: dict[str, Any]) -> dict[str, Any]:
        f = self.sim.features[fid]
        t = self.sim.teams[f["team"]]
        attendees = [f["designer"], f["pm"], t["em"], *f["devs"]]
        facts = [self.fact("review_outcome",
                           f"{self.name(f['designer'])} walks through the mocks. Outcome: "
                           f"{'approved' if dr['outcome'] == 'approved' else 'changes requested'}. {dr['notes']}",
                           f["designer"], outcome=dr["outcome"])]
        for key in dr["added"]:
            tt = self.sim.tickets[key]
            facts.append(self.fact("ticket_assignment", f"New work item from the review: \"{tt['summary']}\", "
                                   f"owned by {self.name(tt['owner'])}.", f["pm"], ticket_summary=tt["summary"],
                                   owner=tt["owner"]))
        if dr["outcome"] == "changes_requested":
            facts.append(self.fact("decision", f"{self.name(f['designer'])} will post revised mocks in Figma for "
                                   f"async sign-off.", f["designer"]))
        mid = dr["meeting"]
        return self.meeting(mid, "design_review", dr["day"], (14, 0), 30, f"Design review: {f['name']}",
                            attendees, f["designer"], facts, [], feature=fid)

    def sync(self, day: int, director: bool) -> dict[str, Any]:
        ems = [t["em"] for t in self.world["teams"]]
        pms = [t["pm"] for t in self.world["teams"]]
        attendees = (["elena"] if director else []) + ems + pms
        kind = "director_review" if director else "empm_sync"
        mid = f"M-{kind}-d{day:02d}"
        facts, negs = [], []
        for f in self.sim.features.values():
            if f["kickoff_day"] > day:
                continue
            c = self.claim(day, f["id"], f["pm"], {"kind": "meeting", "id": mid})
            words = VERDICT_WORDS[c["claimed_verdict"]]
            when = day_to_date_str(c["claimed_date"]) if c["claimed_date"] else "no date"
            if c["claimed_verdict"].startswith("shipped"):
                text = f"{self.name(f['pm'])} reports {f['name']} shipped on {when}."
            elif c["claimed_verdict"] == "off_track":
                text = f"{self.name(f['pm'])} reports {f['name']} is slipping, now looking like {when}."
            else:
                text = f"{self.name(f['pm'])} reports {f['name']} is {words} for {when}."
            facts.append(self.fact("status_claim", text, f["pm"], feature=f["id"], date=c["claimed_date"],
                                   claimed_verdict=c["claimed_verdict"]))
            if self.sim.people[f["pm"]]["reporting"] == "optimistic" and c["true_verdict"] != "on_track" \
                    and c["claimed_verdict"] == "on_track":
                negs.append(self.neg(f"No one gives a date later than {day_to_date_str(f['target_date'])} "
                                     f"for {f['name']}."))
        for b in self.active_blockers(day):
            em = self.sim.teams[self.sim.features[b["feature"]]["team"]]["em"]
            if b["ticketed"]:
                facts.append(self.fact("blocker", f"{self.name(em)} mentions {b['feature']} is blocked by "
                                       f"{b['short']}, tracked in {b['tracking_ticket']}.", em, refs=[b["id"]],
                                       blocker=b["id"]))
            elif not director:
                facts.append(self.fact("blocker", f"{self.name(em)} mentions, as an investigation rather than a "
                                       f"blocker, that someone is looking into {b['short']}.", em, refs=[b["id"]],
                                       trap=(b["id"] if b["trap"] else None), blocker=b["id"]))
        if director:
            # untracked blockers don't reach the director: that's the point
            for b in self.active_blockers(day):
                if not b["ticketed"]:
                    negs.append(self.neg(f"No one mentions the {b['short']} problem.", trap=b["id"]))
        else:
            negs += self.untracked_negs(day)
        for r in self.sim.reassignments:
            if r["day"] <= day and (day - r["day"]) < 5:
                em = self.sim.teams[self.sim.features[r["from_feature"]]["team"]]["em"]
                facts.append(self.fact("reassignment", f"{self.name(em)} mentions {self.name(r['dev'])} moved from "
                                       f"{self.sim.features[r['from_feature']]['name']} to "
                                       f"{self.sim.features[r['to_feature']]['name']} ({r['reason']}).", em))
        title = "Weekly director review" if director else "Weekly EM/PM sync"
        return self.meeting(mid, kind, day, (16, 0) if director else (15, 0), 45 if director else 30, title,
                            attendees, "elena" if director else "marcus", facts, negs)

    def meeting(self, mid, kind, day, hhmm, minutes, title, attendees, organizer, facts, negs, **extra):
        return {"id": mid, "kind": kind, "day": day, "date": iso(day_to_date(day)),
                "start": ts(day, *hhmm), "minutes": minutes, "title": title,
                "attendees": list(dict.fromkeys(attendees)), "organizer": organizer,
                "facts": facts, "must_not": negs, **extra}

    # ----- slack -----
    def slack(self) -> list[dict[str, Any]]:
        sim = self.sim
        threads: list[dict[str, Any]] = []

        def thread(day, hh, channel, kind, participants, facts, negs=None, **extra):
            threads.append({"id": f"S-{len(threads) + 1:03d}", "kind": kind, "day": day,
                            "date": iso(day_to_date(day)), "start": ts(day, hh, (len(threads) * 7) % 60),
                            "channel": channel, "participants": list(dict.fromkeys(participants)),
                            "facts": facts, "must_not": negs or [], **extra})

        for b in sim.blockers:
            f = sim.features[b["feature"]]
            team = sim.teams[f["team"]]
            mate = next(d for d in f["devs"] if d != b["dev"]) if len(f["devs"]) > 1 else team["em"]
            if b["ticketed"]:
                thread(b["raised_day"], 11, f["slack_channel"], "blocker", [b["dev"], team["em"]], [
                    self.fact("blocker", f"{self.first(b['dev'])} reports {b['text']}", b["dev"], refs=[b["id"]],
                              blocker=b["id"]),
                    self.fact("ticket_reference", f"{self.first(team['em'])} replies that it's filed as "
                              f"{b['tracking_ticket']}.", team["em"], refs=[b["id"]], blocker=b["id"]),
                ])
                if b["resolved_day"]:
                    thread(b["resolved_day"], 15, f["slack_channel"], "blocker_resolved", [b["dev"], team["em"]], [
                        self.fact("blocker_resolved", f"{self.first(b['dev'])} confirms the {b['short']} issue is "
                                  f"fixed and closes {b['tracking_ticket']}.", b["dev"], refs=[b["id"]]),
                    ])
                continue
            nt = [self.neg(f"No one says a Jira ticket exists, was filed, or will be filed for the {b['short']} "
                           f"problem.", trap=b["id"])]
            thread(b["raised_day"], 11, f["slack_channel"], "blocker", [b["dev"], mate, team["em"]], [
                self.fact("blocker", f"{self.first(b['dev'])} describes the problem: {b['text']} It blocks "
                          f"{self.tk(b['ticket'])}.", b["dev"], refs=[b["id"]], trap=(b["id"] if b["trap"] else None), blocker=b["id"]),
                self.fact("chatter", f"{self.first(mate)} reacts and suggests a workaround that doesn't fully solve it.",
                          mate),
            ], nt)
            if b["owner_team"]:
                ot = sim.teams[b["owner_team"]]
                helper = "sofia"
                thread(b["raised_day"] + 1, 10, ot["slack"], "blocker", [b["dev"], helper], [
                    self.fact("blocker", f"{self.first(b['dev'])} asks the {ot['name']} team about the "
                              f"{b['short']} problem.", b["dev"], refs=[b["id"]], trap=(b["id"] if b["trap"] else None), blocker=b["id"]),
                    self.fact("chatter", f"{self.first(helper)} says it's a known issue and 'on our list', with no "
                              f"date.", helper, refs=[b["id"]]),
                ], [self.neg(f"No one says a Jira ticket exists, was filed, or will be filed for the {b['short']} "
                             f"problem.", trap=b["id"])])
            follow = b["raised_day"] + 5
            if follow <= N_DAYS:
                thread(follow, 14, f["slack_channel"], "blocker", [b["dev"], team["em"]], [
                    self.fact("blocker", f"{self.first(b['dev'])} says {b['ticket']} is still blocked by the "
                              f"{b['short']} problem, with no fix in sight.", b["dev"], refs=[b["id"]],
                              trap=(b["id"] if b["trap"] else None), blocker=b["id"]),
                ], [self.neg(f"No one says a Jira ticket exists, was filed, or will be filed for the {b['short']} "
                             f"problem.", trap=b["id"])])

        for inc in sim.incidents:
            thread(inc["day"], 8, "#incidents", "incident", ["marcus", inc["responder"]], [
                self.fact("incident", f"{self.first('marcus')} opens {inc['id']}: {inc['title']}.", "marcus"),
                self.fact("reassignment", f"{self.first(inc['responder'])} volunteers to take it.", inc["responder"]),
            ])

        for r in sim.reassignments:
            if r["reason"] != "reassigned":
                continue
            em = sim.teams[sim.features[r["from_feature"]]["team"]]["em"]
            team_ch = sim.teams[sim.features[r["from_feature"]]["team"]]["slack"]
            thread(r["day"], 9, team_ch, "reassignment", [em, r["dev"]], [
                self.fact("reassignment", f"{self.first(em)} asks {self.first(r['dev'])} to help on "
                          f"{sim.features[r['to_feature']]['name']} for a while.", em),
                self.fact("reassignment", f"{self.first(r['dev'])} agrees and says they'll park "
                          f"{self.tk(r['left_ticket'])} for now.", r["dev"]),
            ])

        for drift in story.DATE_DRIFT:
            f = sim.features[drift["feature"]]
            for c in drift["slack_claims"]:
                p = self.proj(f["id"], c["day"])
                pdate = p["projected_date"]
                ch = {"kind": "slack", "channel": f["slack_channel"], "day": c["day"]}
                self.date_claims.append({"day": c["day"], "feature": f["id"], "by": c["by"], "date": pdate,
                                         "where": ch, "kind": "slack_estimate"})
                thread(c["day"], 13, f["slack_channel"], "date_drift", [c["by"], f["pm"]], [
                    self.fact("date_claim", f"{self.first(c['by'])} says that realistically {f['name']} lands around "
                              f"{day_to_date_str(pdate)}, not {day_to_date_str(f['target_date'])}.", c["by"],
                              trap=drift["id"], date=pdate),
                    self.fact("date_claim", f"{self.first(f['pm'])} replies to keep "
                              f"{day_to_date_str(f['target_date'])} as the official date for now.", f["pm"],
                              trap=drift["id"], date=f["target_date"]),
                ], [self.neg(f"No one says the Jira due date was changed.", trap=drift["id"])], feature=f["id"])
                thread_id = threads[-1]["id"]
                self.date_claims[-1]["where"]["thread"] = thread_id
                self.date_claims.append({"day": c["day"], "feature": f["id"], "by": f["pm"],
                                         "date": f["target_date"], "where": {**ch, "thread": thread_id},
                                         "kind": "slack_reply"})

        for pr in sorted(sim.prs.values(), key=lambda p: (p["opened_day"], p["number"])):
            if pr["review_day"] - pr["opened_day"] >= 2 or pr["had_changes"]:
                if (pr["number"] % 3) != 0:
                    continue
                team = sim.teams[sim.features[pr["feature"]]["team"]]
                thread(pr["opened_day"] + 1, 11, team["slack"], "pr_review", [pr["author"], pr["reviewer"]], [
                    self.fact("pr", f"{self.first(pr['author'])} asks for a review on PR #{pr['number']} "
                              f"({pr['ticket']}).", pr["author"]),
                    self.fact("pr", f"{self.first(pr['reviewer'])} says they'll look this afternoon.", pr["reviewer"]),
                ])

        for fid, d in sim.releases.items():
            f = sim.features[fid]
            em = sim.teams[f["team"]]["em"]
            thread(d, 17, "#announcements", "release", [em, f["pm"], "elena"], [
                self.fact("release", f"{self.first(em)} announces {f['name']} is live for all customers.", em),
                self.fact("chatter", f"{self.first('elena')} congratulates the team.", "elena"),
            ])

        for fid, dr in sim.design_reviews.items():
            f = sim.features[fid]
            thread(dr["day"], 15, f["slack_channel"], "design", [f["designer"], f["pm"]], [
                self.fact("review_outcome", f"{self.first(f['designer'])} posts the design review result: "
                          f"{'approved' if dr['outcome'] == 'approved' else 'changes requested'}, with a Figma link.",
                          f["designer"], outcome=dr["outcome"]),
            ])

        quiet = [self.neg("No one mentions a blocker, a deadline, a date, or a feature's status.")]
        for i, t in enumerate(self.world["teams"]):
            members = [p["id"] for p in self.world["people"] if p["team"] == t["id"]]
            for day in range(2 + i, N_DAYS + 1, 4):
                topic = FILLER_TOPICS[(day + i) % len(FILLER_TOPICS)]
                ppl = [members[(day + k) % len(members)] for k in range(3)]
                thread(day, 12, t["slack"], "chatter", ppl, [
                    self.fact("chatter", f"Casual chat about {topic}.", None)], quiet)

        threads.sort(key=lambda t: (t["day"], t["start"]))
        for i, t in enumerate(threads, 1):
            new_id = f"S-{i:03d}"
            for c in self.date_claims:
                if c["where"].get("thread") == t["id"]:
                    c["where"]["thread_final"] = new_id
            t["id"] = new_id
        for c in self.date_claims:
            if "thread_final" in c["where"]:
                c["where"]["thread"] = c["where"].pop("thread_final")
        return threads

    # ----- figma -----
    def figma(self) -> list[dict[str, Any]]:
        sim = self.sim
        files = []
        for fid, dr in sim.design_reviews.items():
            f = sim.features[fid]
            dev = f["devs"][0]
            threads = [
                {"day": max(dr["day"] - 1, 1), "facts": [self.fact("design", f"{self.first(f['designer'])} shares v1 "
                                                         f"mocks and asks for feedback before the review.", f["designer"])]},
                {"day": dr["day"], "facts": [self.fact("review_outcome", f"{self.first(f['designer'])} summarizes the "
                                             f"review: {dr['notes']}", f["designer"], outcome=dr["outcome"])]},
                {"day": min(dr["day"] + 2, N_DAYS), "facts": [
                    self.fact("question", f"{self.first(dev)} asks a clarifying question about an edge case in "
                              f"the {f['name']} screens.", dev),
                    self.fact("answer", f"{self.first(f['designer'])} answers it.", f["designer"])]},
            ]
            if dr["signoff_day"] is not None:
                if dr["outcome"] == "approved":
                    threads[1]["facts"].append(self.fact("signoff", f"{self.first(f['pm'])} marks the design "
                                                         f"approved for build.", f["pm"]))
                else:
                    threads.append({"day": dr["signoff_day"], "facts": [
                        self.fact("design", f"{self.first(f['designer'])} posts revised v2 mocks addressing the "
                                  f"review feedback.", f["designer"]),
                        self.fact("signoff", f"{self.first(f['pm'])} approves v2 for build.", f["pm"])]})
            files.append({"id": f"FG-{fid}", "feature": fid, "file": f"Kestrel / {f['name']}",
                          "participants": [f["designer"], f["pm"], *f["devs"]],
                          "threads": [{**t, "date": iso(day_to_date(t["day"]))} for t in threads],
                          "must_not": [self.neg("No one mentions dates, deadlines, or blockers.")]})
        return files


def fmt(day: int) -> str:
    return day_to_date(day).strftime("%a %b %-d")


def day_to_date_str(d: str | None) -> str:
    if not d:
        return "no date"
    from datetime import date
    return date.fromisoformat(d).strftime("%b %-d")


def plan_comms(sim) -> dict[str, Any]:
    p = Planner(sim)
    meetings = p.meetings()
    slack = p.slack()
    figma = p.figma()
    jira_claims = [{"day": f["kickoff_day"], "feature": fid, "by": f["pm"], "date": f["target_date"],
                    "where": {"kind": "jira", "id": f["epic_key"], "field": "duedate"}, "kind": "jira_due"}
                   for fid, f in sim.features.items()]
    return {"meetings": meetings, "slack": slack, "figma": figma,
            "date_claims": jira_claims + p.date_claims, "status_claims": p.status_claims}
