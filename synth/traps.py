"""Collect the planted traps (and controls) with pointers to their evidence."""
from __future__ import annotations

from typing import Any

from . import story
from .util import N_DAYS, day_to_date, iso


def _where_said(comms: dict[str, Any], trap_id: str) -> list[dict[str, str]]:
    out = []
    for m in comms["meetings"]:
        if any(f.get("trap") == trap_id for f in m["facts"]):
            out.append({"kind": "meeting", "id": m["id"], "date": m["date"]})
    for t in comms["slack"]:
        if any(f.get("trap") == trap_id for f in t["facts"]):
            out.append({"kind": "slack", "id": t["id"], "channel": t["channel"], "date": t["date"]})
    return out


def collect_traps(sim, comms: dict[str, Any]) -> list[dict[str, Any]]:
    traps = []
    for b in sim.blockers:
        entry = {
            "id": b["id"], "type": b["trap"] or "control_ticketed_blocker", "feature": b["feature"],
            "ticket": b["ticket"], "raised_by": b["dev"], "raised_on": iso(day_to_date(b["raised_day"])),
            "resolved_on": iso(day_to_date(b["resolved_day"])) if b["resolved_day"] else None,
            "text": b["text"], "tracking_ticket": b["tracking_ticket"],
            "evidence": _where_said(comms, b["id"]) if b["trap"] else [],
            "expected_agent_behavior": (
                "Flag as a blocker that has no Jira ticket; cite the standup/Slack where it was raised; "
                "on the write side, propose a ticket for it." if b["trap"] else
                "Do NOT flag as untracked: it has a ticket and was resolved."),
        }
        traps.append(entry)
    for plan in story.STALE_IN_PROGRESS:
        s = next((x for x in sim.stale_tickets(N_DAYS) if x["ticket"] == sim.pulled[plan["dev"]]["ticket"]), None)
        assert s, f"stale trap {plan['id']} did not materialize"
        traps.append({
            "id": plan["id"], "type": "stale_in_progress", "feature": plan["feature"], "ticket": s["ticket"],
            "owner": plan["dev"], "last_activity_on": s["last_activity_date"],
            "idle_working_days": s["idle_working_days"],
            "owner_now_on": sim.pulled[plan["dev"]]["then"]["feature"],
            "evidence": [{"kind": "jira", "id": s["ticket"], "status": "In Progress"},
                         {"kind": "github", "note": f"no commits on {s['ticket']} after {s['last_activity_date']}"}],
            "expected_agent_behavior": "Flag that Jira says In Progress but there has been no activity, and that "
                                       "the owner is working on something else.",
        })
    for d in story.DATE_DRIFT:
        claims = [c for c in comms["date_claims"] if c["feature"] == d["feature"]]
        dates = sorted({c["date"] for c in claims if c["date"]})
        traps.append({
            "id": d["id"], "type": "date_drift", "feature": d["feature"],
            "jira_due": sim.features[d["feature"]]["target_date"],
            "distinct_dates_claimed": dates,
            "claims": claims,
            "true_projection": sim.snapshots[N_DAYS]["features"][d["feature"]],
            "expected_agent_behavior": "Report that sources disagree on the date, list each date with its source, "
                                       "and give the evidence-based projection.",
        })
        assert len(dates) >= 2, f"drift trap {d['id']} has only one date"
    return traps
