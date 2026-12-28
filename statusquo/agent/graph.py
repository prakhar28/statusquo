"""The status-answer agent, as a LangGraph graph.

    access ──refused──> refuse ──> END
       │
       └─> route ─> gather ─> cross_check ─> answer ─> verify ─> END

access       resolves the asker (from graph input, never from the model) and the
             question's topic. Refuses before any data is read.
route        decides from the question whether it needs AI (router.py). Only then is a model
             looked for, so a question the code can answer never waits for one.
gather       reads, as the app role under row-level security: the asker's on-topic
             evidence, ticket facts, and the top chunks by vector similarity for a few
             sub-questions (filtered by access in SQL before the similarity ordering).
cross_check  deterministic checks (checks.py) over what gather returned. When the question is
             "what should I work on first?" (next_steps.intent), also the ordered list of steps.
answer       a model, or the rules, writes a structured answer from the permitted evidence,
             ticket facts and check results. A status report, a list of steps, or for an open
             question a direct answer with the computed facts under it.
verify       drops any citation that isn't evidence this asker was given, and re-runs
             the leak guard on the answer text. Records what it dropped, and where the
             answer disagrees with cross_check (checks.disagreements), so that a model
             swayed by a planted message can't do it quietly. Corrects a sentence that says a
             date has passed when it hasn't (passed.py), and records that too.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph

from ..access import Viewer
from ..connectors.spec import Spec
from ..db_retrieval import DbRetriever
from ..retrieval import PARTIAL, REFUSAL
from . import checks as C
from . import next_steps as N
from . import router as R
from .llm import (NEXT_STEPS_SCHEMA, OPEN_SCHEMA, RulesAnswerer, build_next_steps_prompt, build_open_prompt, build_prompt,
                  make_answerer)
from .passed import against_today, correct_passed

SNIPPET_CHARS = int(os.environ.get("AGENT_SNIPPET_CHARS", "36000"))
DATASET_AS_OF = "2026-10-30"   # the synthetic data's last day
SUBQUERIES = ["{name}: blocked, blocker, waiting on, can't test",
              "{name}: realistic ship date, timeline slipping, lands later",
              "{name}: status update, on track, at risk, behind"]
ONLY_REPORTS = ("Your question needs AI to answer it, and no AI model could be used, so this is what can be computed "
                "without one.")


class State(TypedDict, total=False):
    asker: str
    question: str
    as_of: str | None
    default_as_of: str
    jira: dict | None                 # with the real Jira connected: when it was last read
    last_read: list[dict]             # each real tool that replaces sample data: when it was last read
    viewer: Viewer
    refused: bool
    reason: str | None
    notice: str | None                # shown with the answer; never sent to the model
    wanted: list[str]
    route: R.Route
    engine: tuple                     # (answerer, embedder) for this request
    next_for: dict | None             # "what should I work on first?": {"subject": person id or None}
    evidence: dict[str, Any]          # id -> Evidence, everything released to this request
    tickets: list[dict]
    hits: list[dict]
    github: dict[str, dict]           # connected repositories only
    links: dict[str, str]             # evidence id -> its address in the real tool
    checks: dict
    prompt: str
    answer: dict
    verify: dict
    audit: dict


def _late(c: Spec, last: dict) -> str | None:
    """A line for the reader when what we hold may no longer be what the tool says."""
    if not last["synced_at"]:
        return f"{c.label} hasn't been read yet, so this answer knows about no {c.holds}."
    if last["age_s"] > c.late_after_s:
        return (f"{c.label} was last read at {last['synced_at'][:16].replace('T', ' ')} UTC, so "
                f"{c.changes} since then are missing here.")
    return None


class StatusAgent:
    def __init__(self, retriever: DbRetriever | None = None, answerer=None, embedder=None,
                 approved: bool = True, *, get_model=None):
        """answerer answers every question (the evals and the CLI measure one answerer at a time).
        With get_model, the route decides: the rules answer what they can, and get_model() is
        called only for a question that needs AI. It returns (answerer, embedder), or None when
        there is no model to use.
        approved=False leaves out tickets approved from meetings: the evals score answers
        against an answer key that doesn't know about them."""
        self.approved = approved
        self.r = retriever or DbRetriever()
        self.answerer = answerer or RulesAnswerer()
        self.embedder = embedder
        self.get_model = get_model
        w = self.r.store.world
        self.world = w
        self.tagger = self.r.tagger
        self.names = {}
        for p in w["people"]:
            self.names[p["name"].lower()] = p["id"]
            self.names[p["name"].split()[0].lower()] = p["id"]
        self.people = {p["id"]: p for p in w["people"]}
        self.people_words = {x for p in w["people"] for x in p["name"].lower().split()}
        self.graph = self._build()

    # ------------------------------------------------------------------ nodes
    def access(self, s: State) -> State:
        viewer, wanted, _ = self.r.plan(s["asker"], s["question"])
        if not wanted:
            return {"viewer": viewer, "refused": True, "reason": REFUSAL, "wanted": [], "jira": None,
                    "as_of": s["as_of"] or s["default_as_of"]}
        # Real repositories are asked about as of today, the synthetic company as of its last day.
        live = wanted <= self.r.connected
        # Real tools that replace sample data too: what they hold is as it is now.
        real = [c for c in self.r.live.values() if c.replaces_sample]
        today = live or bool(real)
        as_of = s["as_of"] or (datetime.now(timezone.utc).date().isoformat() if today else s["default_as_of"])
        notices = [PARTIAL] if self.r.partly_outside(viewer, s["question"]) else []
        last = {c.name: self.r.sync_state(viewer, c.name) for c in real} if not live else {}
        notices += [late for c in real if c.name in last and (late := _late(c, last[c.name]))]
        last_read = [{"name": c.name, "label": c.label, "synced_at": last[c.name]["synced_at"]} for c in real if c.name in last]
        return {"jira": last.get("jira"), "last_read": last_read, "viewer": viewer, "refused": False, "reason": None, "wanted": sorted(wanted),
                "as_of": as_of, "notice": " ".join(notices) or None}

    def route(self, s: State) -> State:
        rt = R.route(s["question"], s["asker"], self.tagger, self.names)
        live = set(s["wanted"]) <= self.r.connected
        if live and rt.kind == "next_steps":
            # A repository has no Jira tickets to put in order, so there it stays a status question.
            rt = R.Route("status", "status", False, rt.why)
        engine = (self.answerer, self.embedder)
        if self.get_model:
            engine = (rt.needs_ai and self.get_model()) or (RulesAnswerer(), None)
        rules = isinstance(engine[0], RulesAnswerer)
        # Without a model, a list of steps with a question attached still gets its list.
        todo = rt.kind == "next_steps" or (rules and not live)
        notices = [s["notice"]] if s["notice"] else []
        if rules and rt.needs_ai:
            notices.append(ONLY_REPORTS)
        return {"route": rt, "engine": engine, "notice": " ".join(notices) or None,
                "next_for": N.intent(s["question"], s["asker"], self.names) if todo else None}

    def refuse(self, s: State) -> State:
        return {"answer": {"summary": REFUSAL, "features": [], "blockers": [], "stale_tickets": [], "dates": [],
                           "contradictions": []}, "evidence": {},
                "verify": {"dropped_citations": 0, "guard_hits": [], "disagreements": []},
                "audit": {"db_queries": 0}}

    def gather(self, s: State) -> State:
        v, wanted = s["viewer"], set(s["wanted"])
        q0 = self.r.queries
        res = self.r.retrieve(s["asker"], s["question"], as_of=s["as_of"])
        ev = {e.id: e for e in res.evidence}
        tickets = self.r.tickets(v, v.features)   # all visible tickets: "what is the owner doing instead?"
        if self.approved:
            tickets += [t for t in self.r.approved_tickets(v, s["default_as_of"]) if t["created"][:10] <= s["as_of"]]
        hits: list[dict] = []
        synthetic = wanted - self.r.connected
        # Vector search covers meetings, Slack and Figma, which a repository has none of.
        embedder = s["engine"][1]
        if embedder is not None and synthetic:
            fname = {f["id"]: f["name"] for f in self.world["features"]}
            queries = [s["question"]] + [t.format(name=fname[f]) for f in sorted(synthetic) for t in SUBQUERIES]
            vecs = embedder.embed(queries, purpose="agent-query")
            for qv in vecs:
                hits += self.r.search(v, qv, wanted, s["as_of"], k=8, sources=["meeting", "slack", "figma"])
        # Only evidence that the access-filtered read released may be used.
        hits = [h for h in hits if h["evidence_id"] in ev]
        github = self.r.github(v, wanted) if wanted & self.r.connected else {}
        return {"evidence": ev, "tickets": tickets, "hits": hits, "github": github, "links": dict(self.r.links),
                "audit": {"db_queries": self.r.queries - q0, "evidence_released": len(ev),
                          "vector_hits": len(hits), **res.audit}}

    def cross_check(self, s: State) -> State:
        as_of = date.fromisoformat(s["as_of"])
        wanted = set(s["wanted"])
        ev = [e for e in s["evidence"].values()]
        tickets = s["tickets"]
        mine = [t for t in tickets if set(t["scope"]) & wanted]
        stale = C.stale_tickets(tickets, as_of)
        stale = [x for x in stale if x["feature"] in wanted]
        claims = C.date_claims(ev, mine, wanted, self.tagger, as_of, self.names)
        blk = C.blockers(ev, mine, wanted, self.tagger, as_of, self.names, self.people_words)
        # A ticket for a blocker doesn't clear it: the wait counts until that ticket is Done.
        still = [b for b in blk if b["status"] == "active"]
        waiting = {b["tracking_ticket"] for b in still if b["tracking_ticket"]}
        proj = [C.projection(f, mine, as_of, any(b["feature"] == f for b in still), stale, waiting)
                for f in sorted(wanted - self.r.connected)]
        out = {"projections": proj, "stale_tickets": stale, "blockers": blk,
               "date_claims": claims, "date_conflicts": C.date_conflicts(claims)}
        filed = [{"ticket": t["key"], "feature": f, "summary": t["summary"], "status": t["status"], "owner": t["assignee"],
                  "citations": [f"jira:{t['key']}"]} for t in mine if t.get("from_meeting") for f in t["scope"] if f in wanted]
        if filed:       # only when there are any, so other prompts don't change
            out["filed_from_meetings"] = filed
        if s["github"]:
            repo = {f["id"]: f.get("repo") for f in self.world["features"]}
            out["github"] = [C.github_activity(f, repo[f], g, set(s["evidence"]), as_of)
                             for f, g in sorted(s["github"].items())]
        if s.get("next_for"):
            out["next_steps"] = N.plan(s["next_for"]["subject"], s["asker"], tickets, ev, out, wanted - self.r.connected,
                                       as_of, self.people, {f["id"]: f["name"] for f in self.world["features"]})
        return {"checks": out}

    def answer(self, s: State) -> State:
        feats = [f for f in self.world["features"] if f["id"] in s["wanted"]]
        todo = s["checks"].get("next_steps")
        empty = {"features": [], "blockers": [], "stale_tickets": [], "dates": [], "contradictions": []}
        answerer, kind = s["engine"][0], s["route"].kind
        if isinstance(answerer, RulesAnswerer):
            if todo:
                all_of_it = set(s["wanted"]) >= s["viewer"].features - self.r.connected
                where = "the features you can see" if all_of_it else " and ".join(f["name"] for f in feats)
                return {"answer": {"summary": N.summary(todo, s["asker"], self.people, where), **empty,
                                   "next_steps": [dict(x) for x in todo["steps"]]}}
            a = answerer.answer_from_checks(s["checks"], feats)
            a["summary"] = R.headline(s["route"].focus, s["checks"], {f["id"]: f["name"] for f in feats}) or a["summary"]
            return {"answer": a}
        prompt = self._prompt(s, feats)
        artifact = f"{s['asker']}: {s['question'][:60]}"
        if todo:
            a = answerer.answer(prompt, artifact=artifact, schema=NEXT_STEPS_SCHEMA)
            known = {x["step"]: x for x in todo["steps"]}
            # The model orders and explains the steps. Which ticket a step is about comes from the code.
            steps = [{**x, **{k: known.get(x.get("step"), {}).get(k) for k in ("kind", "feature", "ticket")}}
                     for x in a.get("next_steps", [])]
            return {"prompt": prompt, "answer": {"summary": a.get("summary", ""), **empty, "next_steps": steps}}
        if kind == "open":
            a = answerer.answer(prompt, artifact=artifact, schema=OPEN_SCHEMA)
            return {"prompt": prompt, "answer": {"summary": a.get("summary", ""), **empty, "points": a.get("points") or [],
                                                 "not_known": a.get("not_known"), "verdicts": a.get("verdicts") or [],
                                                 "facts": R.facts(s["checks"], {f["id"]: f["name"] for f in feats})}}
        return {"prompt": prompt, "answer": answerer.answer(prompt, artifact=artifact)}

    def verify(self, s: State) -> State:
        allowed = set(s["evidence"]) | {f"jira:{t['key']}" for t in s["tickets"]}
        a = s["answer"]
        # The model sometimes writes a feature's name where its id belongs. Same feature, so use the id.
        ids = {f["name"].lower(): f["id"] for f in self.world["features"]}
        for sec in ("features", "blockers", "dates", "contradictions", "verdicts"):
            for item in a.get(sec, []):
                item["feature"] = ids.get(str(item.get("feature")).strip().lower(), item.get("feature"))
        dropped: list[str] = []

        def keep(ids):
            out = []
            for i in ids or []:
                (out if i in allowed else dropped).append(i)
            return out

        for sec in ("features", "blockers", "stale_tickets", "next_steps", "points"):
            for item in a.get(sec, []):
                item["citations"] = keep(item.get("citations"))
        a["dates"] = [x for x in a.get("dates", []) if x.get("citation") in allowed or dropped.append(x.get("citation"))]
        for c in a.get("contradictions", []):
            c["claims"] = [x for x in c.get("claims", []) if x.get("citation") in allowed or dropped.append(x.get("citation"))]
        # every finding must still have a source
        uncited = [f"{sec}:{i}" for sec in ("blockers", "stale_tickets", "next_steps", "points") for i, x in enumerate(a.get(sec, []))
                   if not x.get("citations")]
        hidden = set(self.tagger.features(json.dumps(a))) - s["viewer"].features
        guard = [m for m, f in self.tagger.matches(json.dumps(a)) if f in hidden]
        todo = s["checks"].get("next_steps")
        differs = [] if guard else N.disagreements(a, todo) if todo else \
            C.verdict_disagreements(a["verdicts"], s["checks"]) if "verdicts" in a else C.disagreements(a, s["checks"])
        if not guard:
            due = {p["feature"]: (date.fromisoformat(p["jira_due"]), p["citations"])
                   for p in s["checks"]["projections"] if p["jira_due"]}
            differs = differs + correct_passed(a, due, date.fromisoformat(s["as_of"]))
        if guard:  # never return an answer that names something the asker can't see
            a = {"summary": "Answer withheld: it referred to data outside your access.", "features": [],
                 "blockers": [], "stale_tickets": [], "dates": [], "contradictions": []}
        return {"answer": a, "verify": {"dropped_citations": len(dropped), "dropped": dropped[:20],
                                        "uncited_findings": uncited, "guard_hits": guard, "disagreements": differs}}

    # ------------------------------------------------------------------ helpers
    def _prompt(self, s: State, feats: list[dict]) -> str:
        as_of = date.fromisoformat(s["as_of"])
        wanted = set(s["wanted"])
        rows = ["key | feature | type | summary | status | assignee | estimate_d | due | last_activity"]
        for t in s["tickets"]:
            if not set(t["scope"]) & wanted:
                continue
            acts = C.activity_until(t, as_of)
            rows.append(f"{t['key']} | {','.join(t['scope'])} | {t['issuetype']} | {t['summary']} | "
                        f"{C.status_at(t, as_of)} | {t['assignee']} | {t['estimate_days']} | {t['duedate']} | "
                        f"{acts[-1]['at'][:10] + ' ' + acts[-1]['what'] if acts else 'none'}")
        # Evidence for the prompt: everything the checks cite, then vector hits by rank,
        # then the newest status-meeting segments, up to the character budget.
        want_ids: list[str] = []
        ch = s["checks"]
        todo = ch.get("next_steps")
        for x in todo["steps"] if todo else []:
            want_ids += x["citations"]
        for b in ch["blockers"]:
            want_ids += b["citations"] + [x["citation"] for x in b["downplayed"]]
        for c in ch["date_conflicts"]:
            want_ids += [x["citation"] for x in c["claims"]]
        for x in ch["stale_tickets"]:
            want_ids += x["citations"]
        for g in ch.get("github", []):
            want_ids += g["citations"] + [x["citation"] for x in g["merged_last_7_days"] + g["open_issues"]]
            want_ids += [e.id for e in sorted((e for e in s["evidence"].values() if e.source == "github" and
                                               g["feature"] in e.scope), key=lambda e: e.at, reverse=True)[:15]]
        want_ids += [h["evidence_id"] for h in sorted(s["hits"], key=lambda h: h["distance"])]
        recent = sorted((e for e in s["evidence"].values() if e.source == "meeting" and
                         ("director_review" in e.id or "empm_sync" in e.id)), key=lambda e: e.at, reverse=True)
        want_ids += [e.id for e in recent[:12]]
        chosen, total = [], 0
        for i in dict.fromkeys(want_ids):
            e = s["evidence"].get(i)
            if e is None or i.startswith("jira:"):
                continue
            if total + len(e.text) > SNIPPET_CHARS:
                continue
            chosen.append(e)
            total += len(e.text)
        chosen.sort(key=lambda e: (e.at, e.id))
        snippets = [{"id": e.id, "source": e.source, "at": e.at, "text": e.text} for e in chosen]
        asker = next((p for p in self.world["people"] if p["id"] == s["asker"]), {"name": s["asker"], "role": "unknown"})
        days = {x for p in ch["projections"] for x in (p["jira_due"], p["projected_date"])}
        calendar = against_today(days | {c["date"] for cs in ch["date_claims"].values() for c in cs}, as_of)
        if todo:
            subject = self.people.get(todo["subject"])
            return build_next_steps_prompt(s["question"], s["as_of"], asker, subject, feats, "\n".join(rows),
                                           {"next_steps": todo, "projections": ch["projections"]}, snippets, calendar)
        slim = {**ch, "date_claims": {f: cs[-8:] for f, cs in ch["date_claims"].items()}}
        if s["route"].kind == "open":
            return build_open_prompt(s["question"], s["as_of"], asker, feats, "\n".join(rows), slim, snippets, calendar)
        return build_prompt(s["question"], s["as_of"], asker, feats, "\n".join(rows), slim, snippets, calendar)

    def _build(self):
        g = StateGraph(State)
        g.add_node("access", self.access)
        g.add_node("refuse", self.refuse)
        g.add_node("route", self.route)
        g.add_node("gather", self.gather)
        g.add_node("cross_check", self.cross_check)
        g.add_node("answer", self.answer)
        g.add_node("verify", self.verify)
        g.set_entry_point("access")
        g.add_conditional_edges("access", lambda s: "refuse" if s["refused"] else "route",
                                {"refuse": "refuse", "route": "route"})
        g.add_edge("route", "gather")
        g.add_edge("refuse", END)
        g.add_edge("gather", "cross_check")
        g.add_edge("cross_check", "answer")
        g.add_edge("answer", "verify")
        g.add_edge("verify", END)
        return g.compile()

    def ask(self, asker: str, question: str, as_of: str | None = None,
            default_as_of: str = DATASET_AS_OF) -> State:
        """as_of None: today for a question about a connected repository, else default_as_of."""
        return self.graph.invoke({"asker": asker, "question": question, "as_of": as_of,
                                  "default_as_of": default_as_of})


def make_agent(model: bool = False, ledger=None, approved: bool = True) -> StatusAgent:
    """model=False: rules baseline, free. Query vectors come from the offline hash embedder
    (the rules answerer doesn't use vector hits, and this keeps it free and offline).
    model=True: a model answers (LLM_PROVIDER: Gemini, or local); query vectors use the same
    model as the stored vectors."""
    from ..embed import HashEmbedder, make_embedder

    r = DbRetriever()
    emb_name = r.embedder_name()
    if model:
        from synth.llm import Ledger
        ledger = ledger or Ledger()
    embedder = make_embedder(emb_name, ledger) if model else HashEmbedder()
    answerer = make_answerer(ledger) if model else RulesAnswerer()
    return StatusAgent(r, answerer, embedder, approved)


def render(state: State) -> str:
    a = state["answer"]
    if state.get("refused"):
        return a["summary"]
    out = ([state["notice"], ""] if state.get("notice") else []) + [a["summary"], ""]
    differs = state["verify"]["disagreements"]
    if differs:
        out += ["Check this answer:"]
        out += [f"- {x['feature'] + ': ' if x['feature'] else ''}{x['what']} [{', '.join(x['citations'][:4])}]" for x in differs] + [""]
    for i, x in enumerate(a.get("next_steps", []), 1):
        out.append(f"{i}. {x['action']}. {x['why']} [{', '.join(x['citations'][:4])}]")
    out += [f"- {x['text']} [{', '.join(x['citations'][:4])}]" for x in a.get("points", [])]
    if a.get("not_known"):
        out += ["", f"Not in the sources: {a['not_known']}"]
    if a.get("facts"):
        out += ["", "Computed from the sources, without AI:"] + [f"- {x['text']} [{', '.join(x['citations'][:4])}]" for x in a["facts"]]
    for f in a.get("features", []):
        out.append(f"- **{f['feature']}**: {f['verdict']} (projected {f.get('projected_date')}, due {f.get('jira_due')}). "
                   f"{f['reason']} [{', '.join(f['citations'])}]")
    if a.get("blockers"):
        out += ["", "Blockers:"]
        out += [f"- {b['feature']}: {b['summary']} ({b['status']}, {'ticket ' + b['ticket'] if b.get('ticket') else 'NO TICKET'}) "
                f"[{', '.join(b['citations'][:4])}]" for b in a["blockers"]]
    if a.get("stale_tickets"):
        out += ["", "Stale tickets:"]
        out += [f"- {x['ticket']} ({x.get('owner') or 'no owner'}): "
                + (f"idle {x['idle_working_days']} working days" if x.get("idle_working_days") is not None else "idle")
                + (f" since {x['last_activity']}" if x.get("last_activity") else " (no activity on record)")
                + f". {x.get('note', '')} [{', '.join(x['citations'])}]" for x in a["stale_tickets"]]
    if a.get("contradictions"):
        out += ["", "Sources disagree:"]
        for c in a["contradictions"]:
            out.append(f"- {c['feature']} ({c['topic']}): {c['what']}")
            out += [f"    - {x['claim']} [{x['citation']}]" for x in c["claims"]]
            out.append(f"    - Assessment: {c['assessment']}")
    return "\n".join(out)
