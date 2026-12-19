"""The scripted plot: traps and controls planted into the Layer 2 simulation.

Everything here is deliberate. The simulation adds day-to-day noise around it, but
these beats always happen, so the answer key always contains them.

Triggers are relative to when a ticket starts (`after_start`), so a beat always lands
on work that is actually in progress, whatever the noise did to the schedule.
"""
from __future__ import annotations

# Trap 1: blocker raised in standups and Slack, never filed in Jira.
BLOCKERS_NO_TICKET = [
    {
        "id": "T-BLOCK-1",
        "trap": "blocker_no_ticket",
        "feature": "usage-billing",
        "ticket_summary": "Metering consumer for expense events",
        "after_start": 2,
        "resolved": False,
        "short": "duplicate expense events after Kafka rebalances",
        "text": ("Expense events from the Platform ingestion pipeline arrive duplicated and out of "
                 "order after Kafka consumer rebalances, so metered usage counts are wrong."),
        "owner_team": "platform",
    },
    {
        "id": "T-BLOCK-2",
        "trap": "blocker_no_ticket",
        "feature": "mobile-approvals",
        "ticket_summary": "Push notifications for new reports (iOS)",
        "after_start": 2,
        "resolved": False,
        "short": "APNs auth key revoked",
        "text": ("The APNs auth key was revoked during an Apple Developer account cleanup. Only the "
                 "account holder in Finance can create a new one, so iOS push can't be tested or shipped."),
        "owner_team": None,
    },
]

# Control: a blocker that IS ticketed and gets resolved. The agent should not flag it as untracked.
BLOCKERS_TICKETED = [
    {
        "id": "C-BLOCK-1",
        "trap": None,
        "feature": "self-serve-checkout",
        "ticket_summary": "Sales tax via Stripe Tax",
        "after_start": 1,
        "duration": 3,
        "resolved": True,
        "short": "Stripe Tax not enabled on the production account",
        "text": "Stripe Tax isn't enabled on the production Stripe account, so tax calculation fails outside test mode.",
        "bug_summary": "Enable Stripe Tax on production Stripe account",
    },
]

# Trap 2: ticket stays In Progress after its owner is pulled onto other work.
STALE_IN_PROGRESS = [
    {
        "id": "T-STALE-1",
        "trap": "stale_in_progress",
        "feature": "sso-scim",
        "ticket_summary": "SCIM group sync",
        "dev": "liam",
        "after_start": 3,
        "reason": "incident",
        "incident": {
            "id": "INC-2026-031",
            "title": "SEV-2: audit export requests time out for large workspaces",
            "bug_summary": "SEV-2 follow-up: paginate audit export queries",
            "bug_estimate": 3,
        },
        "then": {"feature": "audit-log-export", "summary": "Retention settings for audit export", "estimate": 4},
    },
    {
        "id": "T-STALE-2",
        "trap": "stale_in_progress",
        "feature": "offline-mode",
        "ticket_summary": "Local cache sync engine",
        "dev": "chloe",
        "after_start": 4,
        "reason": "reassigned",
        "then": {"feature": "mobile-approvals", "summary": "In-app polling fallback for approvals", "estimate": 5},
        "then2": {"feature": "mobile-approvals", "summary": "Approval inbox empty and error states", "estimate": 3},
    },
]

# Trap 3: the official date never moves while the work says otherwise.
DATE_DRIFT = [
    {"id": "T-DRIFT-1", "trap": "date_drift", "feature": "self-serve-checkout",
     "slack_claims": [{"day": 13, "by": "tom"}, {"day": 18, "by": "lucia"}]},
    {"id": "T-DRIFT-2", "trap": "date_drift", "feature": "mobile-approvals",
     "slack_claims": [{"day": 14, "by": "ravi"}, {"day": 19, "by": "jae"}]},
]

# Design reviews: day offset from kickoff, outcome, and any scope it adds.
DESIGN_REVIEWS = {
    "sso-scim": {"offset": 5, "outcome": "approved", "notes": "Admin SSO settings layout approved with minor copy tweaks."},
    "audit-log-export": {"offset": 4, "outcome": "approved", "notes": "Export modal approved as-is."},
    "usage-billing": {"offset": 5, "outcome": "approved", "notes": "Usage dashboard approved; chart colors to follow the design system."},
    "self-serve-checkout": {
        "offset": 4, "outcome": "changes_requested",
        "notes": "Plan picker needs a rework: monthly/annual toggle and a clearer seat selector.",
        "adds": [
            {"summary": "Rework plan picker per design review", "estimate": 4, "owner": "lucia"},
            {"summary": "Annual billing toggle", "estimate": 5, "owner": "tom"},
        ],
        "signoff_after": 4,
    },
    "mobile-approvals": {"offset": 3, "outcome": "approved", "notes": "Swipe gestures approved; undo toast must last 5 seconds."},
    "offline-mode": {
        "offset": 5, "outcome": "changes_requested",
        "notes": "Offline banner is too alarming; use a subtle status pill instead.",
        "adds": [], "signoff_after": 3,
    },
}

# Productivity multipliers (1.0 = estimate is accurate for this person).
PRODUCTIVITY = {"sofia": 1.2, "lucia": 0.8, "hana": 1.1}
