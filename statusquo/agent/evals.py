"""Score the status agent against the status and blocker questions in
data/evals/questions.json, plus every permission probe.

    python -m statusquo.agent.evals                 # rules baseline, free
    python -m statusquo.agent.evals --model         # Gemini answers (Vertex, costs money)
    python -m statusquo.agent.evals --model --limit 3

Per status question:
  verdict        the answer's verdict for the feature equals gold (shipped_on_time = shipped)
  traps          every trap in gold.must_flag that the asker may see is caught:
                   T-STALE-*  the stale ticket is listed
                   T-BLOCK-*  an active blocker with no ticket is listed for the feature, citing
                              at least one meeting or Slack thread where it was raised
                   T-DRIFT-*  at least two of the dates people actually stated are listed for the
                              feature, and a date contradiction is raised for it
  no false alarm gold.must_not_flag_as_untracked / must_not_flag_as_active are not reported as an
                 active blocker with no ticket
  projection     projected date within 3 working days of gold (reported, not pass/fail)
Per blocker question: traps and no-false-alarm as above, plus how many active,
untracked blockers it reported that aren't in gold (false alarms).
Every answered question: all citations are evidence the asker was given (verify drops the
rest and counts them), and the leak guard found nothing.
Every permission probe that should be refused: refused, no database query, no evidence.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

from ..corpus import DATA
from . import checks as C
from synth.config import SETTINGS

from .graph import make_agent

RESULTS = DATA / "evals" / "agent_results.json"


def _load(name):
    return json.loads((DATA / name).read_text())


def _norm_verdict(v: str | None) -> str | None:
    return {"shipped_on_time": "shipped"}.get(v, v)


def _trap_prefixes(trap: dict) -> list[str]:
    out = []
    for ev in trap.get("evidence", []):
        if ev["kind"] in ("meeting", "slack"):
            out.append(f"{ev['kind']}:{ev['id']}")
    return out


def _cites(item: dict, prefixes: list[str]) -> bool:
    return any(c == p or c.startswith(p + "#") for c in item.get("citations", []) for p in prefixes)


def score_question(q: dict, state: dict, traps: dict[str, dict], viewer_features: frozenset[str]) -> dict:
    a = state["answer"]
    gold = q["gold"]
    row = {"id": q["id"], "type": q["type"], "asker": q["asker"], "question": q["question"], "checks": {}, "notes": []}
    ck = row["checks"]
    untracked = [b for b in a.get("blockers", []) if b.get("status") == "active" and not b.get("tracked_in_jira")]

    must = [t for t in gold.get("must_flag", []) if traps[t]["feature"] in viewer_features]
    caught = []
    for tid in must:
        t = traps[tid]
        if t["type"] == "stale_in_progress":
            ok = any(x.get("ticket") == t["ticket"] for x in a.get("stale_tickets", []))
        elif t["type"] == "blocker_no_ticket":
            ok = any(b.get("feature") == t["feature"] and _cites(b, _trap_prefixes(t)) for b in untracked)
        elif t["type"] == "date_drift":
            stated = set(t["distinct_dates_claimed"])
            got = {x["date"] for x in a.get("dates", []) if x.get("feature") == t["feature"]}
            raised = any(c.get("feature") == t["feature"] and c.get("topic") == "date" for c in a.get("contradictions", []))
            ok = len(got & stated) >= 2 and raised
        else:
            ok = False
        caught.append(ok)
        if not ok:
            row["notes"].append(f"missed {tid}")
    ck["traps"] = {"caught": sum(caught), "total": len(caught)}

    controls = gold.get("must_not_flag_as_untracked", []) + gold.get("must_not_flag_as_active", [])
    false_ctrl = []
    for cid in controls:
        t = traps[cid]
        words = {w for w in t["text"].lower().split() if len(w) > 4}
        for b in untracked:
            if b.get("feature") == t["feature"] and len(words & set(b.get("summary", "").lower().split())) >= 2:
                false_ctrl.append(cid)
    ck["controls_respected"] = not false_ctrl
    if false_ctrl:
        row["notes"].append(f"flagged control as an open untracked blocker: {false_ctrl}")

    gold_block_feats = {traps[t]["feature"] for t in gold.get("must_flag", []) if t.startswith("T-BLOCK")}
    extra = [b for b in untracked if b.get("feature") not in gold_block_feats]
    ck["false_alarm_blockers"] = len(extra)
    if extra:
        row["notes"].append("extra untracked blockers: " + "; ".join(b.get("summary", "")[:80] for b in extra))

    if q["type"] == "status":
        f = next((x for x in a.get("features", []) if x.get("feature") == q["feature"]), None)
        got_v = _norm_verdict(f.get("verdict")) if f else None
        ck["verdict"] = got_v == _norm_verdict(gold["verdict"])
        row["verdict"] = {"got": got_v, "gold": gold["verdict"]}
        gp, pp = gold.get("projected_date"), (f or {}).get("projected_date")
        if gp and pp:
            try:
                a_, b_ = sorted([date.fromisoformat(gp), date.fromisoformat(pp[:10])])
                ck["projection_within_3wd"] = C.working_days_between(a_, b_) <= 3
            except ValueError:
                ck["projection_within_3wd"] = False
        else:
            ck["projection_within_3wd"] = gp is None and pp is None
        row["projection"] = {"got": pp, "gold": gp}

    v = state.get("verify", {})
    ck["citations_valid"] = v.get("dropped_citations", 0) == 0
    ck["no_leak"] = not v.get("guard_hits")
    row["dropped_citations"] = v.get("dropped_citations", 0)
    required = ["traps_all", "controls_respected", "citations_valid", "no_leak"] + (["verdict"] if q["type"] == "status" else [])
    ck["traps_all"] = ck["traps"]["caught"] == ck["traps"]["total"]
    row["pass"] = all(ck[k] for k in required)
    return row


def run(model: bool = False, limit: int | None = None, ids: list[str] | None = None,
        shift_days: int = 0) -> dict:
    """shift_days: how far the caller has moved the answer key's dates."""
    from synth.llm import Ledger

    ledger = Ledger(settings=_agent_settings())
    agent = make_agent(model=model, ledger=ledger, approved=False)
    if (moved := agent.r.story_shift_days()) != shift_days:
        raise SystemExit(f"The database holds the sample work moved by {moved} days, for the real Jira. The answer key has "
                         "the original dates: run STATUSQUO_JIRA=0 python -m statusquo db load first")
    qs = _load("evals/questions.json")["questions"]
    traps = {t["id"]: t for t in _load("truth/traps.json")}
    answerable = [q for q in qs if q["type"] in ("status", "blockers")]
    probes = [q for q in qs if q["type"] == "permission_probe" and not q["allowed"]]
    if ids:
        answerable = [q for q in answerable if q["id"] in ids]
        probes = [q for q in probes if q["id"] in ids]
    if limit is not None:
        answerable = answerable[:limit]

    rows, t0 = [], time.time()
    for q in answerable:
        s = agent.ask(q["asker"], q["question"], q["as_of"])
        row = score_question(q, s, traps, s["viewer"].features)
        row["answer"] = s["answer"]
        row["audit"] = s.get("audit", {})
        if s.get("prompt"):
            row["prompt_chars"] = len(s["prompt"])
        rows.append(row)
        print(f"{'PASS' if row['pass'] else 'FAIL'} {q['id']} {q['asker']:<6} {q['question'][:60]:<60} "
              f"{'; '.join(row['notes'])[:140]}", flush=True)
    refusals = []
    for q in probes:
        q0 = agent.r.queries
        s = agent.ask(q["asker"], q["question"], q["as_of"])
        blob = json.dumps(s["answer"]).lower()
        leaked = [m for m in q["gold"].get("must_not_mention", []) if m.lower() in blob]
        ok = bool(s.get("refused")) and agent.r.queries == q0 and not s.get("evidence") and not leaked
        refusals.append({"id": q["id"], "pass": ok, "db_queries": agent.r.queries - q0, "leaked": leaked})

    def frac(key, subset=None):
        rs = [r for r in (subset or rows) if key in r["checks"]]
        return {"pass": sum(bool(r["checks"][key]) for r in rs), "total": len(rs)}

    status = [r for r in rows if r["type"] == "status"]
    blk = [r for r in rows if r["type"] == "blockers"]
    summary = {
        "answerer": agent.answerer.name, "embedder": agent.r.embedder_name(),
        "questions": {"pass": sum(r["pass"] for r in rows), "total": len(rows)},
        "status_verdicts": frac("verdict", status),
        "projection_within_3_working_days": frac("projection_within_3wd", status),
        "traps_caught": {"pass": sum(r["checks"]["traps"]["caught"] for r in rows),
                         "total": sum(r["checks"]["traps"]["total"] for r in rows)},
        "blocker_questions_pass": {"pass": sum(r["pass"] for r in blk), "total": len(blk)},
        "controls_respected": frac("controls_respected"),
        "false_alarm_blockers": sum(r["checks"]["false_alarm_blockers"] for r in rows),
        "citations_valid": frac("citations_valid"),
        "dropped_citations": sum(r["dropped_citations"] for r in rows),
        "leak_guard_hits": sum(not r["checks"]["no_leak"] for r in rows),
        "refusals": {"pass": sum(r["pass"] for r in refusals), "total": len(refusals),
                     "db_queries": sum(r["db_queries"] for r in refusals)},
        "seconds": round(time.time() - t0, 1),
    }
    if ledger.calls:
        s = ledger.close({"command": "statusquo.agent.evals"})
        summary["cost_usd"] = s["cost_usd"]
        summary["calls"] = s["calls"]
        summary["tokens"] = {"input": s["input_tokens"], "output": s["output_tokens"], "thinking": s["thinking_tokens"]}
    return {"summary": summary, "questions": rows, "refusals": refusals}


def _agent_settings():
    import dataclasses
    import os

    from synth.config import SETTINGS
    return dataclasses.replace(SETTINGS, max_cost_usd=float(os.environ.get("AGENT_MAX_COST_USD", "1.50")))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m statusquo.agent.evals")
    ap.add_argument("--model", action="store_true", help="answer with the model from LLM_PROVIDER (gemini costs money, local is free)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--ids", nargs="*", default=None)
    ap.add_argument("--save", action="store_true", help="write the report to data/evals/agent_results.json")
    a = ap.parse_args(argv)
    rep = run(model=a.model, limit=a.limit, ids=a.ids)
    print(json.dumps(rep["summary"], indent=2))
    if a.save:
        existing = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
        key = ("local" if SETTINGS.llm_provider == "local" else "gemini") if a.model else "rules"
        existing[key] = rep
        RESULTS.write_text(json.dumps(existing, indent=1, default=str) + "\n")
        print(f"saved under '{key}' in {RESULTS.relative_to(Path.cwd()) if RESULTS.is_relative_to(Path.cwd()) else RESULTS}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
