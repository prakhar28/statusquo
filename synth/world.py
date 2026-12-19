"""Layer 1: the world. Plain Python, no AI.

These facts have to be exact and consistent everywhere, so they're written by hand
and never generated. The seed only drives Layer 2 noise and eval phrasing.
"""
from __future__ import annotations

from typing import Any

from .util import iso, START, N_DAYS, day_to_date

from datetime import date

COMPANY = {
    "name": "Kestrel",
    "tagline": "Spend management for mid-size companies",
    "kind": "B2B SaaS",
    "headcount": 42,
    "github_org": "kestrel-hq",
    "slack_workspace": "kestrel",
    "jira_site": "kestrel.atlassian.net",
}

# Personalities change how people talk in generated text and how they report status.
# `reporting` drives Layer 2: "optimistic" people repeat the official date even when
# the work says otherwise; "understates" people downplay blockers.
PEOPLE: list[dict[str, Any]] = [
    # Director
    {"id": "elena", "name": "Elena Ruiz", "role": "director", "team": None,
     "personality": "Direct, asks pointed follow-ups, hates surprises.", "reporting": "accurate"},
    # Platform
    {"id": "marcus", "name": "Marcus Chen", "role": "em", "team": "platform",
     "personality": "Calm, process-minded, runs tight meetings.", "reporting": "accurate"},
    {"id": "aisha", "name": "Aisha Bello", "role": "pm", "team": "platform",
     "personality": "Precise, writes everything down, flags risk early.", "reporting": "accurate"},
    {"id": "arjun", "name": "Arjun Mehta", "role": "dev", "team": "platform",
     "personality": "Quiet, understates problems, says 'should be fine'.", "reporting": "understates"},
    {"id": "sofia", "name": "Sofia Novak", "role": "dev", "team": "platform",
     "personality": "Senior, blunt, reviews PRs fast.", "reporting": "accurate"},
    {"id": "liam", "name": "Liam O'Connor", "role": "dev", "team": "platform",
     "personality": "Friendly, easily pulled into other people's fires, vague in updates.",
     "reporting": "understates"},
    {"id": "hana", "name": "Hana Sato", "role": "dev", "team": "platform",
     "personality": "Methodical, ships steadily, short updates.", "reporting": "accurate"},
    # Billing
    {"id": "grace", "name": "Grace Kim", "role": "em", "team": "billing",
     "personality": "Supportive, a bit overloaded, multitasks in meetings.", "reporting": "accurate"},
    {"id": "dana", "name": "Dana Whitfield", "role": "pm", "team": "billing",
     "personality": "Upbeat, optimistic about dates, avoids bad news upward.", "reporting": "optimistic"},
    {"id": "priya", "name": "Priya Raman", "role": "dev", "team": "billing",
     "personality": "Sharp, detail-oriented, frustrated by flaky infra.", "reporting": "accurate"},
    {"id": "tom", "name": "Tom Becker", "role": "dev", "team": "billing",
     "personality": "Chatty, jokes a lot, goes on tangents.", "reporting": "accurate"},
    {"id": "kwame", "name": "Kwame Asante", "role": "dev", "team": "billing",
     "personality": "Thoughtful, speaks slowly, asks clarifying questions.", "reporting": "accurate"},
    {"id": "lucia", "name": "Lucia Ferreira", "role": "dev", "team": "billing",
     "personality": "New-ish on the team, careful, asks for help late.", "reporting": "understates"},
    # Mobile
    {"id": "omar", "name": "Omar Haddad", "role": "em", "team": "mobile",
     "personality": "Energetic, jumps between topics, double-books himself.", "reporting": "accurate"},
    {"id": "nina", "name": "Nina Petrova", "role": "pm", "team": "mobile",
     "personality": "Organized, conflict-avoidant, sticks to the plan on paper.", "reporting": "optimistic"},
    {"id": "jae", "name": "Jae Park", "role": "dev", "team": "mobile",
     "personality": "iOS specialist, terse, drops links instead of explaining.", "reporting": "accurate"},
    {"id": "ravi", "name": "Ravi Iyer", "role": "dev", "team": "mobile",
     "personality": "Android and React Native, enthusiastic, overcommits.", "reporting": "accurate"},
    {"id": "chloe", "name": "Chloe Martin", "role": "dev", "team": "mobile",
     "personality": "Generalist, helpful, says yes to every request for help.", "reporting": "understates"},
    # Design (shared, assigned per feature)
    {"id": "zoe", "name": "Zoe Lambert", "role": "designer", "team": "design",
     "personality": "Opinionated about UX, gives detailed visual feedback.", "reporting": "accurate"},
    {"id": "mateo", "name": "Mateo Silva", "role": "designer", "team": "design",
     "personality": "Laid-back, pragmatic, fine with 'good enough for v1'.", "reporting": "accurate"},
]

TEAMS: list[dict[str, Any]] = [
    {"id": "platform", "name": "Platform", "em": "marcus", "pm": "aisha",
     "jira_key": "PLAT", "repo": "kestrel-hq/platform", "slack": "#team-platform"},
    {"id": "billing", "name": "Billing", "em": "grace", "pm": "dana",
     "jira_key": "BILL", "repo": "kestrel-hq/billing", "slack": "#team-billing"},
    {"id": "mobile", "name": "Mobile", "em": "omar", "pm": "nina",
     "jira_key": "MOB", "repo": "kestrel-hq/mobile", "slack": "#team-mobile"},
]

# Tickets are (summary, estimate in dev-days). Owners are fixed here so the story is stable.
FEATURES: list[dict[str, Any]] = [
    {
        "id": "sso-scim", "name": "SSO + SCIM provisioning", "team": "platform",
        "pm": "aisha", "designer": "zoe", "devs": ["arjun", "sofia", "liam"],
        "target_date": "2026-11-13", "kickoff_day": 1,
        "summary": "Okta/Azure AD single sign-on and automatic user provisioning for enterprise customers.",
        "tickets": [
            ("SAML login flow with Okta", 6, "arjun"),
            ("Azure AD OIDC support", 6, "sofia"),
            ("SCIM user provisioning endpoint", 6, "arjun"),
            ("SCIM group sync", 7, "liam"),
            ("SSO settings page in admin console", 5, "sofia"),
            ("Enforce SSO-only login per workspace", 4, "arjun"),
            ("SSO audit events", 4, "sofia"),
            ("Just-in-time user provisioning", 5, "arjun"),
        ],
    },
    {
        "id": "audit-log-export", "name": "Audit log export", "team": "platform",
        "pm": "aisha", "designer": "mateo", "devs": ["hana"],
        "target_date": "2026-10-28", "kickoff_day": 1,
        "summary": "Let admins export the audit log as CSV and stream it to S3 for compliance.",
        "tickets": [
            ("Audit event schema v2", 3, "hana"),
            ("CSV export job", 4, "hana"),
            ("S3 streaming destination", 3, "hana"),
            ("Export UI in admin console", 4, "hana"),
        ],
    },
    {
        "id": "usage-billing", "name": "Usage-based billing", "team": "billing",
        "pm": "dana", "designer": "mateo", "devs": ["priya", "kwame"],
        "target_date": "2026-11-20", "kickoff_day": 2,
        "summary": "Charge customers per approved expense report, metered from the events pipeline.",
        "tickets": [
            ("Metering consumer for expense events", 6, "priya"),
            ("Usage aggregation job", 5, "kwame"),
            ("Stripe metered price sync", 5, "priya"),
            ("Usage dashboard for admins", 6, "kwame"),
            ("Invoice line items for usage", 5, "priya"),
            ("Usage alert emails", 4, "kwame"),
            ("Backfill historical usage", 4, "priya"),
            ("Usage API for customers", 5, "kwame"),
            ("Proration for mid-cycle plan changes", 5, "priya"),
        ],
    },
    {
        "id": "self-serve-checkout", "name": "Self-serve checkout", "team": "billing",
        "pm": "dana", "designer": "zoe", "devs": ["tom", "lucia"],
        "target_date": "2026-11-13", "kickoff_day": 2,
        "summary": "Let small teams sign up and pay by card without talking to sales.",
        "tickets": [
            ("Plan picker page", 4, "lucia"),
            ("Stripe Checkout session integration", 6, "tom"),
            ("Sales tax via Stripe Tax", 4, "tom"),
            ("Trial-to-paid upgrade flow", 6, "lucia"),
            ("Checkout analytics events", 3, "tom"),
            ("Coupon and promo codes", 5, "tom"),
            ("Receipt emails", 3, "lucia"),
            ("Seat-based pricing calculator", 5, "lucia"),
            ("Failed payment dunning flow", 6, "tom"),
            ("Checkout end-to-end tests", 4, "lucia"),
        ],
    },
    {
        "id": "mobile-approvals", "name": "Mobile approvals", "team": "mobile",
        "pm": "nina", "designer": "zoe", "devs": ["jae", "ravi"],
        "target_date": "2026-11-06", "kickoff_day": 3,
        "summary": "Managers approve or reject expense reports from a push notification on their phone.",
        "tickets": [
            ("Approval inbox screen", 5, "ravi"),
            ("Push notifications for new reports (iOS)", 5, "jae"),
            ("Push notifications for new reports (Android)", 5, "ravi"),
            ("Swipe to approve/reject with undo", 4, "jae"),
            ("Approval API v2 endpoint", 5, "ravi"),
            ("Report detail view", 5, "jae"),
            ("Biometric confirm for large amounts", 4, "jae"),
            ("Deep links from push notifications", 4, "ravi"),
            ("Accessibility pass", 3, "jae"),
            ("Approval analytics events", 3, "ravi"),
        ],
    },
    {
        "id": "offline-mode", "name": "Offline mode", "team": "mobile",
        "pm": "nina", "designer": "mateo", "devs": ["chloe"],
        "target_date": "2026-12-04", "kickoff_day": 3,
        "summary": "Capture receipts and draft expenses without a connection, sync when back online.",
        "tickets": [
            ("Offline receipt capture", 4, "chloe"),
            ("Local cache sync engine", 7, "chloe"),
            ("Conflict resolution rules", 6, "chloe"),
            ("Offline indicator and retry UI", 3, "chloe"),
            ("Background sync scheduler", 5, "chloe"),
        ],
    },
]


def person(pid: str) -> dict[str, Any]:
    return next(p for p in PEOPLE if p["id"] == pid)


def team(tid: str) -> dict[str, Any]:
    return next(t for t in TEAMS if t["id"] == tid)


def feature(fid: str) -> dict[str, Any]:
    return next(f for f in FEATURES if f["id"] == fid)


def visible_features(pid: str) -> list[str]:
    """Team + role access model. This is the single source of truth for permissions.

    - director: every feature
    - em, dev: every feature owned by their team
    - pm, designer: only features they are assigned to
    """
    p = person(pid)
    if p["role"] == "director":
        return [f["id"] for f in FEATURES]
    if p["role"] in ("em", "dev"):
        return [f["id"] for f in FEATURES if f["team"] == p["team"]]
    if p["role"] == "pm":
        return [f["id"] for f in FEATURES if f["pm"] == pid]
    if p["role"] == "designer":
        return [f["id"] for f in FEATURES if f["designer"] == pid]
    return []


def feature_members(fid: str) -> list[str]:
    f = feature(fid)
    t = team(f["team"])
    return [t["em"], f["pm"], f["designer"], *f["devs"]]


def build_world(seed: int) -> dict[str, Any]:
    """Assemble world.json. Ticket keys are assigned here so every layer agrees on them."""
    features = []
    counters = {t["id"]: 101 for t in TEAMS}
    for f in FEATURES:
        t = team(f["team"])
        epic_key = f"{t['jira_key']}-{counters[f['team']]}"
        counters[f["team"]] += 1
        tickets = []
        for summary, est, owner in f["tickets"]:
            key = f"{t['jira_key']}-{counters[f['team']]}"
            counters[f["team"]] += 1
            tickets.append({"key": key, "summary": summary, "estimate_days": est, "owner": owner})
        features.append({
            **{k: v for k, v in f.items() if k != "tickets"},
            "epic_key": epic_key,
            "tickets": tickets,
            "slack_channel": f"#feat-{f['id']}",
            "figma_file": f"Kestrel / {f['name']}",
            "repo": t["repo"],
        })
    access = {p["id"]: visible_features(p["id"]) for p in PEOPLE}
    return {
        "seed": seed,
        "company": COMPANY,
        "window": {
            "start": iso(START),
            "end": iso(day_to_date(N_DAYS)),
            "working_days": N_DAYS,
            "as_of": iso(day_to_date(N_DAYS)),
            "timezone": "America/New_York (UTC-04:00 in this window)",
        },
        "people": PEOPLE,
        "teams": TEAMS,
        "features": features,
        "access_rules": {
            "director": "all features",
            "em": "features owned by their team",
            "dev": "features owned by their team",
            "pm": "features they are assigned to",
            "designer": "features they are assigned to",
            "people_questions": "an asker may see a person's work only on features the asker can see",
        },
        "access": access,
        "next_ticket_number": counters,
    }
