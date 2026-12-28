"""The meeting-to-tickets flow, as a LangGraph graph.

    access ──refused──> refuse ──> END
       │
       └─> read ──nothing visible──> refuse
             └─> extract ─> verify ─> save ─> END

access   the person comes from graph input (the verified sign-in), never from the model or
         the transcript. Someone with no features is refused before any read.
read     as the app role under row-level security: the segments of this meeting the
         person may read, the existing tickets they may see for those features. Being in
         the meeting grants nothing: a Mobile EM gets the Mobile part of the director
         review and no other part. A meeting with no readable part is refused with the
         same answer as one that doesn't exist.
extract  Gemini (or the rules baseline) proposes drafts from exactly what read returned.
verify   deterministic: drops a draft that cites nothing it was given, whose feature isn't
         in the person's access and in the cited segments, or whose text names a feature
         outside their access (leak guard). Clears an assignee who can't see the feature,
         keys that aren't visible tickets, and flags look-alikes of existing tickets. A ticket
         the meeting says is blocked can't be the one tracking its blocker: it goes under
         "blocks". Lists
         blockers the code finds in the transcript that the model drafted nothing for.
save     writes the run and its drafts, as the person, under row-level security.
Nothing reaches the mock Jira until a person approves a draft (repo.decide).
"""
from __future__ import annotations

import re
import secrets
import time
from datetime import date
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from ..access import Viewer
from ..agent.checks import said_blocked
from ..corpus import Tagger
from .extract import KINDS, TRACK_AS, TYPES, RulesExtractor, build_prompt
from .repo import TicketRepo

REFUSAL = "No part of that meeting is about features you can see."
WORD = re.compile(r"[a-z0-9]+")
STOPWORDS = {"the", "a", "an", "for", "and", "or", "of", "to", "in", "on", "with", "from", "by", "per", "new", "add",
             "fix", "build", "implement", "support", "blocker", "create", "develop", "establish", "deliver", "write",
             "integrate", "handle", "make", "set", "up", "enable", "using", "via", "our", "it", "be", "is", "do"}


MATCH_HINT = 0.5


class State(TypedDict, total=False):
    asker: str
    meeting_id: str
    viewer: Viewer
    refused: bool
    reason: str | None
    meeting: dict
    segments: list[dict]
    issues: list[dict]
    raw: dict
    drafts: list[dict]
    dropped: list[dict]
    missed_blockers: list[dict]
    run: dict
    audit: dict
    started: float


def words(s: str) -> set[str]:
    """Content words cut to 5 letters, so "sync" ~ "synchronization" and "calculations" ~ "calculator"."""
    return {w[:5] for w in WORD.findall((s or "").lower()) if w not in STOPWORDS and len(w) > 1}


def similarity(a: str, b: str) -> float:
    x, y = words(a), words(b)
    return len(x & y) / len(x | y) if x and y else 0.0


class TicketFlow:
    def __init__(self, repo: TicketRepo, world: dict, ticket_feature: dict[str, str], extractor=None, save: bool = True,
                 ledger=None):
        self.repo = repo
        self.world = world
        self.ticket_feature = ticket_feature
        self.extractor = extractor or RulesExtractor()
        self.save_runs = save
        self.ledger = ledger
        self.tagger = Tagger(world, ticket_feature)
        self.people = {p["id"]: p for p in world["people"]}
        self.features = {f["id"]: f for f in world["features"]}
        self.names = {}
        for p in world["people"]:
            self.names[p["name"]] = p["id"]
            self.names.setdefault(p["name"].split()[0], p["id"])
        self.graph = self._build()

    # ------------------------------------------------------------------ nodes
    def access(self, s: State) -> State:
        p = self.people.get(s["asker"])
        v = Viewer(p["id"], p["name"], p["role"], p.get("team"), frozenset(self.world["access"].get(p["id"], []))) \
            if p else Viewer(s["asker"], s["asker"], "unknown", None, frozenset())
        ok = bool(v.features) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", s["meeting_id"] or ""))
        return {"viewer": v, "refused": not ok, "reason": None if ok else REFUSAL, "audit": {"db_queries": 0}}

    def read(self, s: State) -> State:
        v = s["viewer"]
        q0 = self.repo.queries
        segs = self.repo.segments(v, s["meeting_id"])
        if not segs:
            return {"refused": True, "reason": REFUSAL, "segments": [],
                    "audit": {"db_queries": self.repo.queries - q0, "segments": 0}}
        feats = {f for sg in segs for f in sg["scope"]}
        issues = [i for i in self.repo.issues(v, feats) if i["issuetype"] != "Epic"]
        title = re.sub(r"\s*\(lines \d+-\d+\)$", "", segs[0]["title"])
        return {"segments": segs, "issues": issues, "meeting": {"id": s["meeting_id"], "title": title, "at": segs[0]["at"]},
                "audit": {"db_queries": self.repo.queries - q0, "segments": len(segs), "tickets_seen": len(issues)}}

    def extract(self, s: State) -> State:
        feats = sorted({f for sg in s["segments"] for f in sg["scope"]})
        if isinstance(self.extractor, RulesExtractor):
            return {"raw": self.extractor.extract_segments(s["segments"], {
                "names": self.names, "tagger": self.tagger, "ticket_feature": self.ticket_feature})}
        people = [p for p in self.world["people"] if set(self.world["access"].get(p["id"], [])) & set(feats)
                  and p["role"] != "director"]
        prompt = build_prompt(s["meeting"], [self.features[f] for f in feats], people, s["segments"])
        return {"raw": self.extractor.extract(prompt, {"artifact": f"{s['asker']}: {s['meeting_id']}"})}

    def verify(self, s: State) -> State:
        v: Viewer = s["viewer"]
        segs = {sg["id"]: sg for sg in s["segments"]}
        visible = {i["key"]: i for i in s["issues"]}
        kept, dropped, seen = [], [], set()
        for t in (s.get("raw") or {}).get("tickets", []) or []:
            if not isinstance(t, dict):
                continue
            why = None
            cites = [c for c in t.get("citations") or [] if c in segs]
            cited_scope = {f for c in cites for f in segs[c]["scope"]}
            feature = t.get("feature")
            text = " ".join(str(t.get(k) or "") for k in ("summary", "description", "quote"))
            hidden = sorted(self.tagger.features(text) - v.features)
            if not cites:
                why = "cites no segment it was given"
            elif feature not in v.features or feature not in cited_scope:
                why = "feature is not in the cited segments"
            elif hidden:
                why = "names a feature outside your access"
            elif not str(t.get("summary") or "").strip():
                why = "no summary"
            if why:
                dropped.append({"summary": "" if hidden else str(t.get("summary"))[:120], "why": why})
                continue
            summary = re.sub(r"\s+", " ", str(t["summary"])).strip()[:120]
            key = (feature, " ".join(sorted(words(summary))))
            if key in seen:
                dropped.append({"summary": summary, "why": "duplicate of another draft"})
                continue
            seen.add(key)
            notes = []
            assignee = t.get("assignee")
            if assignee and feature not in self.world["access"].get(assignee, []):
                notes.append(f"assignee {assignee} cleared: can't see this feature" if assignee in self.people
                             else "unknown assignee cleared")
                assignee = None
            existing = t.get("existing_ticket")
            if existing and existing not in visible:
                notes.append("existing ticket key isn't a ticket you can see")
                existing = None
            kind = t.get("kind") if t.get("kind") in KINDS else "action_item"
            blocks = [k for k in t.get("blocks") or [] if k in visible]
            if kind == "blocker":
                existing, blocks, moved = self._stuck_not_tracking(t, existing, blocks, [segs[c]["text"] for c in cites],
                                                                   s["segments"], visible)
                notes += moved
            hint = None
            if not existing:   # the extractor isn't shown existing tickets; match here, deterministically
                best = max(((similarity(summary, i["summary"]), i["key"]) for i in visible.values()
                            if feature in i["scope"]), default=(0.0, None))
                hint = best[1] if best[0] >= MATCH_HINT else None
            est = t.get("estimate_days")
            est = float(est) if isinstance(est, (int, float)) and 0 < est <= 60 else None
            due = t.get("due_date")
            try:
                due = date.fromisoformat(due).isoformat() if due else None
            except (TypeError, ValueError):
                due = None
            itype = t.get("issuetype") if t.get("issuetype") in TYPES else ("Bug" if kind == "blocker" else "Task")
            kept.append({"feature": feature, "kind": kind, "issuetype": itype, "summary": summary,
                         "description": str(t.get("description") or "").strip()[:2000], "assignee": assignee,
                         "estimate_days": est, "due_date": due,
                         "blocks": blocks,
                         "existing_ticket": existing, "duplicate_hint": hint,
                         "quote": str(t.get("quote") or "").strip()[:300], "citations": cites,
                         "confidence": t.get("confidence") if t.get("confidence") in ("high", "medium", "low") else None,
                         "scope": sorted({feature} | (self.tagger.features(text) & v.features)), "notes": notes})
        return {"drafts": kept, "dropped": dropped, "missed_blockers": self._missed_blockers(s["segments"], kept)}

    @staticmethod
    def _stuck_not_tracking(t: dict, existing: str | None, blocks: list[str], cited: list[str], segments: list[dict],
                            visible: dict) -> tuple[str | None, list[str], list[str]]:
        """(existing ticket, blocked tickets, notes) for a blocker draft, held to what the meeting says.
        Models mix up the stuck ticket and the ticket for the blocker, and an approved draft would then
        lose its link to the stuck work."""
        lines = [x for text in cited for x in text.splitlines()]
        tracking = {k for sg in segments for x in sg["text"].splitlines() for k in TRACK_AS.findall(x)}
        stuck = set().union(*(said_blocked(x, visible) for x in lines)) if lines else set()
        if existing and existing not in tracking and (existing in stuck or existing in blocks):
            return None, list(dict.fromkeys([*blocks, existing])), [f"{existing} is the work this blocks, not a ticket for the blocker"]
        if not blocks:
            quote = " ".join(str(t.get("quote") or "").split())[:60]
            said = set().union(*(said_blocked(x, visible) for x in lines if quote and quote in " ".join(x.split())))
            blocks = sorted(said - {existing})
        return existing, blocks, []

    def _missed_blockers(self, segments: list[dict], drafts: list[dict]) -> list[dict]:
        """Lines naming a blocked ticket that no blocker draft covers: the model overlooked them, or
        something in the transcript talked it out of them. For the reviewer; nothing is drafted."""
        if isinstance(self.extractor, RulesExtractor):
            return []
        found = RulesExtractor().extract_segments(segments, {"names": self.names, "tagger": self.tagger,
                                                             "ticket_feature": self.ticket_feature})["tickets"]
        mine = [d for d in drafts if d["kind"] == "blocker"]
        return [{"feature": t["feature"], "quote": t["quote"], "blocks": t["blocks"], "citations": t["citations"]}
                for t in found if t["kind"] == "blocker" and t["blocks"]
                and not any(set(d["blocks"]) & set(t["blocks"]) or set(d["citations"]) & set(t["citations"]) for d in mine)]

    def save(self, s: State) -> State:
        v = s["viewer"]
        run_id = "R-" + secrets.token_hex(5)
        drafts = [{**d, "id": f"{run_id}-{n + 1}", "run_id": run_id, "meeting_id": s["meeting_id"], "created_by": v.id}
                  for n, d in enumerate(s["drafts"])]
        run = {"id": run_id, "meeting_id": s["meeting_id"], "run_by": v.id,
               "scope": sorted({f for sg in s["segments"] for f in sg["scope"]}),
               "extractor": getattr(self.extractor, "name", "?"), "segments": len(s["segments"]),
               "drafts": len(drafts), "dropped": s["dropped"], "cost": self._cost(),
               "ms": int((time.time() - s.get("started", time.time())) * 1000)}
        if self.save_runs:
            self.repo.save_run(v, run, drafts)
        return {"drafts": drafts, "run": run}

    def _cost(self) -> dict | None:
        if self.ledger is None or not self.ledger.calls:
            return None
        x = self.ledger.summary()
        return {k: x[k] for k in ("cost_usd", "input_tokens", "output_tokens", "thinking_tokens", "calls")}

    def refuse(self, s: State) -> State:
        return {"drafts": [], "dropped": [], "missed_blockers": [], "segments": [], "run": None}

    def _build(self):
        g = StateGraph(State)
        for name in ("access", "read", "extract", "verify", "save", "refuse"):
            g.add_node(name, getattr(self, name))
        g.set_entry_point("access")
        g.add_conditional_edges("access", lambda s: "refuse" if s["refused"] else "read", {"refuse": "refuse", "read": "read"})
        g.add_conditional_edges("read", lambda s: "refuse" if s["refused"] else "extract",
                                {"refuse": "refuse", "extract": "extract"})
        g.add_edge("extract", "verify")
        g.add_edge("verify", "save")
        g.add_edge("save", END)
        g.add_edge("refuse", END)
        return g.compile()

    def run(self, asker: str, meeting_id: str) -> State:
        t0 = time.time()
        s = self.graph.invoke({"asker": asker, "meeting_id": meeting_id, "started": t0})
        s["audit"] = {**(s.get("audit") or {}), "ms": int((time.time() - t0) * 1000)}
        return s
