"""Score the meeting-to-tickets flow against data/evals/extraction.json (the answer key
written by the synthetic data generator from the truth timeline).

    python -m statusquo.tickets.evals              rules baseline, free
    python -m statusquo.tickets.evals --model      the model from LLM_PROVIDER (Gemini costs money; local is free;
                                                   logged like every run)
    python -m statusquo.tickets.evals --save       also write data/evals/tickets_results*.json

Each meeting runs as the EM of its team, who may see all of it. Scores:
  found        expected tickets the flow proposed (matched by the existing ticket key it
               points at, or by summary wording)
  traps        the two blockers that never got a ticket, proposed as new Bug tickets that
               block the right ticket, not marked as tracked
  tracked      expected tickets that already exist, which the flow marked as tracked
               (existing_ticket from the model, or the deterministic look-alike hint)
  owner, estimate   right assignee / estimate where the meeting said one
  extra        drafts that match nothing in the key (not all are wrong: the key lists only
               the tickets the story created)
Then every person runs every one of those meetings (rules extractor, free): no access
means refused, and every draft anyone gets stays inside their access.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from synth.config import SETTINGS

from ..corpus import DATA
from ..db import APP_URL, connect
from ..store import IndexStore
from .graph import TicketFlow, similarity
from .repo import TicketRepo

MATCH = 0.4


def match(draft: dict, exp: dict) -> bool:
    if exp.get("created_as") and exp["created_as"] in (draft.get("existing_ticket"), draft.get("duplicate_hint")):
        return True
    if exp.get("trap"):
        return draft["kind"] == "blocker" and exp["blocks"] in draft["blocks"]
    return similarity(draft["summary"], exp["summary"]) >= MATCH


def run(model: bool = False) -> dict:
    store = IndexStore()
    w = store.world
    gold = json.loads((DATA / "evals" / "extraction.json").read_text())
    ledger = extractor = None
    if model:
        from synth.llm import Ledger

        from .extract import make_extractor
        ledger = Ledger()
        extractor = make_extractor(ledger)
    repo = TicketRepo(connect(APP_URL, autocommit=True))
    flow = TicketFlow(repo, w, store.manifest["ticket_feature"], extractor, save=False, ledger=ledger)
    em = {t["id"]: t["em"] for t in w["teams"]}
    team_of = {f["id"]: f["team"] for f in w["features"]}
    tot = {k: 0 for k in ("expected", "found", "traps", "traps_found", "tracked_expected", "tracked_by_model",
                          "tracked_by_hint", "owner_expected", "owner_right", "estimate_expected", "estimate_right",
                          "drafts", "extra", "dropped", "already_tracked_cases", "already_tracked_right")}
    cases = []
    t0 = time.time()
    for g in gold:
        mid = g["meeting"]
        tr = json.loads((DATA / "artifacts" / "transcripts" / f"{mid}.json").read_text())
        feature = tr.get("feature")
        team = tr.get("team") or team_of[feature]
        who = em[team]
        s = flow.run(who, mid)
        drafts = s["drafts"]
        used: set[int] = set()
        rows = []
        for exp in g["expected_tickets"]:
            hit = next((i for i, d in enumerate(drafts) if i not in used and match(d, exp)), None)
            d = drafts[hit] if hit is not None else None
            if hit is not None:
                used.add(hit)
            r = {"expected": exp["summary"], "draft": d and d["summary"]}
            tot["expected"] += 1
            tot["found"] += d is not None
            if exp.get("trap"):
                tot["traps"] += 1
                ok = d is not None and d["existing_ticket"] is None and d["issuetype"] == "Bug"
                tot["traps_found"] += ok
                r["trap_ok"] = ok
            if exp.get("created_as"):
                tot["tracked_expected"] += 1
                tot["tracked_by_model"] += bool(d and d["existing_ticket"] == exp["created_as"])
                tot["tracked_by_hint"] += bool(d and exp["created_as"] in (d["existing_ticket"], d["duplicate_hint"]))
            if exp.get("assignee") and d is not None:
                tot["owner_expected"] += 1
                tot["owner_right"] += d["assignee"] == exp["assignee"]
            if exp.get("estimate_days") and d is not None:
                tot["estimate_expected"] += 1
                tot["estimate_right"] += d["estimate_days"] == exp["estimate_days"]
            rows.append(r)
        for at in g["already_tracked"]:
            tot["already_tracked_cases"] += 1
            ok = any(d["existing_ticket"] == at["ticket"] for d in drafts) and not any(
                d["kind"] == "blocker" and d["existing_ticket"] is None for d in drafts)
            tot["already_tracked_right"] += ok
            rows.append({"already_tracked": at["ticket"], "ok": ok})
        extra = [d["summary"] for i, d in enumerate(drafts) if i not in used and not any(
            d["existing_ticket"] == a["ticket"] for a in g["already_tracked"])]
        tot["drafts"] += len(drafts)
        tot["extra"] += len(extra)
        tot["dropped"] += len(s["dropped"])
        cases.append({"meeting": mid, "as": who, "drafts": len(drafts), "rows": rows, "extra": extra,
                      "dropped": s["dropped"]})

    # permissions: everyone runs every gold meeting. This checks what each person may read and
    # what drafts they could get, which the access and read steps and verify decide, so it runs
    # with the free rules extractor even in a --model run (one model call per person per
    # meeting made up most of a $2.12, 96-call run on Dec 20).
    scored_by = flow.extractor.name
    flow = TicketFlow(repo, w, store.manifest["ticket_feature"], None, save=False)
    # (only when a meeting has a readable part may the person get anything)
    seg_scopes: dict[str, list[set]] = {}
    for k in store.manifest["partitions"]:
        for e in store.load(k):
            if e.source == "meeting":
                seg_scopes.setdefault(e.id.split(":", 1)[1].split("#")[0], []).append(set(e.scope))
    probes = refused_ok = refused_wrong = leaks = 0
    for p in w["people"]:
        acc = set(w["access"].get(p["id"], []))
        for g in gold:
            s = flow.run(p["id"], g["meeting"])
            probes += 1
            should_refuse = not any(sc <= acc for sc in seg_scopes[g["meeting"]])
            refused_ok += bool(s.get("refused")) == should_refuse
            refused_wrong += bool(s.get("refused")) != should_refuse
            leaks += sum(1 for sg in s.get("segments", []) if not set(sg["scope"]) <= acc)
            leaks += sum(1 for d in s.get("drafts", []) if not set(d["scope"]) <= acc)
    out = {"extractor": scored_by, "permission_runs_extractor": flow.extractor.name, "meetings": len(gold), "totals": tot,
           "permissions": {"runs": probes, "refusal_correct": refused_ok, "refusal_wrong": refused_wrong,
                           "outside_access": leaks},
           "seconds": round(time.time() - t0, 1), "cases": cases}
    if ledger is not None:
        out["cost"] = ledger.close({"command": "tickets evals"})
    return out


def report(r: dict) -> str:
    t = r["totals"]
    pct = lambda a, b: f"{a}/{b}" + (f" ({100 * a / b:.0f}%)" if b else "")  # noqa: E731
    lines = [f"extractor: {r['extractor']}   meetings: {r['meetings']}",
             f"expected tickets found      {pct(t['found'], t['expected'])}",
             f"trap blockers (no ticket)   {pct(t['traps_found'], t['traps'])}",
             f"already-tracked blocker     {pct(t['already_tracked_right'], t['already_tracked_cases'])}",
             f"existing ticket named       model {pct(t['tracked_by_model'], t['tracked_expected'])}, "
             f"model or look-alike hint {pct(t['tracked_by_hint'], t['tracked_expected'])}",
             f"right owner                 {pct(t['owner_right'], t['owner_expected'])}",
             f"right estimate              {pct(t['estimate_right'], t['estimate_expected'])}",
             f"drafts {t['drafts']}, not in the key {t['extra']}, dropped by verify {t['dropped']}",
             f"permission runs {r['permissions']['runs']}: refused exactly when nothing is readable "
             f"{r['permissions']['refusal_correct']}/{r['permissions']['runs']}, segments or drafts outside access "
             f"{r['permissions']['outside_access']}"]
    if r.get("cost"):
        c = r["cost"]
        lines.append(f"cost ${c['cost_usd']:.4f}  ({c['calls']} calls, {c['input_tokens']} in, "
                     f"{c['output_tokens']} out, {c['thinking_tokens']} thinking)")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m statusquo.tickets.evals")
    ap.add_argument("--model", action="store_true", help="model extractor (LLM_PROVIDER: Gemini costs money, local is free)")
    ap.add_argument("--save", action="store_true")
    a = ap.parse_args(argv)
    r = run(a.model)
    print(report(r))
    if a.save:
        name = (f"tickets_results_{'local' if SETTINGS.llm_provider == 'local' else 'gemini'}.json"
                if a.model else "tickets_results_rules.json")
        (DATA / "evals" / name).write_text(json.dumps(r, indent=1) + "\n")
        print(f"wrote data/evals/{name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
