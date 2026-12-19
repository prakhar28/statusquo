"""Layer 3b + 4: generate the messy text with Gemini, validate it, cache it.

Each artifact is written to data/artifacts/<kind>/<id>.json with the hash of the
brief it came from. Re-running skips anything whose brief is unchanged and passed
validation, so a run only pays for what's new or failed.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from ..config import DATA, SETTINGS, Settings
from ..llm import LLM, BudgetExceeded, Ledger, estimate_call_cost, estimate_tokens
from ..util import read_json, write_json
from .. import validate as V
from . import prompts as P

OUT = DATA / "artifacts"
DIRS = {"transcript": "transcripts", "slack": "slack", "figma": "figma"}
SCHEMAS = {"transcript": P.TRANSCRIPT_SCHEMA, "slack": P.SLACK_SCHEMA, "figma": P.FIGMA_SCHEMA}
BUILDERS: dict[str, Callable[..., str]] = {"transcript": P.transcript_prompt, "slack": P.slack_prompt,
                                           "figma": P.figma_prompt}
MAX_ATTEMPTS = 3


def all_items(truth: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    c = truth["comms"]
    return ([("transcript", m) for m in c["meetings"]] + [("slack", s) for s in c["slack"]]
            + [("figma", f) for f in c["figma"]])


def path_for(kind: str, item: dict[str, Any], root: Path = OUT) -> Path:
    return root / DIRS[kind] / f"{item['id']}.json"


def is_fresh(kind: str, item: dict[str, Any], root: Path = OUT) -> bool:
    p = path_for(kind, item, root)
    if not p.exists():
        return False
    rec = read_json(p)
    return rec.get("brief_hash") == P.brief_hash(item, kind) and rec.get("validation", {}).get("passed")


def select(truth: dict[str, Any], only: list[str] | None, ids: list[str] | None, limit: int | None,
           force: bool, root: Path = OUT) -> list[tuple[str, dict[str, Any]]]:
    sel = []
    for kind, item in all_items(truth):
        if only and kind not in only:
            continue
        if ids and item["id"] not in ids:
            continue
        if not force and is_fresh(kind, item, root):
            continue
        sel.append((kind, item))
    return sel[:limit] if limit else sel


def known_ticket_keys(world: dict[str, Any], truth: dict[str, Any]) -> set[str]:
    return {t["key"] for t in truth["state"]["tickets"]} | {f["epic_key"] for f in world["features"]}


def stamp(kind: str, item: dict[str, Any], content: dict[str, Any]) -> dict[str, Any]:
    """Turn relative times from the model into absolute timestamps."""
    if kind == "slack":
        start = datetime.fromisoformat(item["start"])
        msgs = sorted(content["messages"], key=lambda m: m["minute"])
        for m in msgs:
            m["ts"] = (start + timedelta(minutes=int(m["minute"]))).isoformat()
        return {"messages": msgs}
    if kind == "figma":
        threads = sorted(content["threads"], key=lambda t: t["index"])
        for t in threads:
            t["date"] = item["threads"][t["index"]]["date"] if t["index"] < len(item["threads"]) else None
        return {"threads": threads}
    return content


def _safe_stamp(kind: str, item: dict[str, Any], content: dict[str, Any]) -> dict[str, Any]:
    try:
        return stamp(kind, item, content) if content else {}
    except (KeyError, TypeError, ValueError):
        return content  # malformed output; already marked failed by the checks


def generate_one(llm: LLM, world: dict[str, Any], kind: str, item: dict[str, Any], known: set[str],
                 s: Settings = SETTINGS, root: Path = OUT) -> dict[str, Any]:
    feedback = None
    history = []
    content: dict[str, Any] = {}
    passed = False
    problems: list[str] = []
    warnings: list[str] = []
    report: dict[str, Any] = {}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        prompt = BUILDERS[kind](world, item, feedback)
        content = llm.generate_json(prompt, SCHEMAS[kind], model=s.model, purpose=f"generate:{kind}",
                                    artifact=item["id"])
        problems = V.deterministic_checks(kind, item, content, world, known)
        warnings, report = [], {}
        if not problems:  # only pay for the LLM check when the free checks pass
            vp = V.validation_prompt(kind, item, V.to_text(kind, content))
            report = llm.generate_json(vp, V.VALIDATION_SCHEMA, model=s.validator_model,
                                       purpose=f"validate:{kind}", artifact=item["id"])
            passed, problems, warnings = V.judge(kind, item, report)
        else:
            passed = False
        history.append({"attempt": attempt, "passed": passed, "problems": problems, "warnings": warnings})
        if passed:
            break
        feedback = "\n".join(f"- {p}" for p in problems)
    meta_keys = ("kind", "day", "date", "start", "minutes", "title", "attendees", "organizer", "feature", "team",
                 "channel", "participants", "file")
    rec = {
        "id": item["id"], "artifact": kind, **{k: item[k] for k in meta_keys if k in item},
        "brief_hash": P.brief_hash(item, kind), "prompt_version": P.PROMPT_VERSION,
        "model": s.model, "validator_model": s.validator_model,
        "content": _safe_stamp(kind, item, content),
        "validation": {"passed": passed, "attempts": len(history), "problems": problems,
                       "warnings": warnings, "history": history, "report": report},
    }
    write_json(path_for(kind, item, root), rec)
    return rec


def estimate(world: dict[str, Any], sel: list[tuple[str, dict[str, Any]]], s: Settings = SETTINGS,
             retry_factor: float = 1.3) -> dict[str, Any]:
    rows: dict[str, dict[str, float]] = {}
    for kind, item in sel:
        prompt = BUILDERS[kind](world, item)
        out_toks = P.expected_output_tokens(kind, item)
        gen = estimate_call_cost(prompt, out_toks, s)
        val_prompt_toks = estimate_tokens(prompt) // 2 + out_toks + 400
        val = estimate_call_cost("x" * (val_prompt_toks * 4), 60 * len(V.all_facts(kind, item)) + 150, s)
        r = rows.setdefault(kind, {"items": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
        r["items"] += 1
        r["input_tokens"] += estimate_tokens(prompt) + val_prompt_toks
        r["output_tokens"] += out_toks
        r["cost_usd"] += (gen + val) * retry_factor
    total = sum(r["cost_usd"] for r in rows.values())
    return {"by_kind": {k: {**v, "cost_usd": round(v["cost_usd"], 3)} for k, v in rows.items()},
            "total_cost_usd": round(total, 3), "assumes": f"thinking ~50% of output tokens, x{retry_factor} for retries",
            "max_cost_usd": s.max_cost_usd}


def run(llm: LLM, ledger: Ledger, world: dict[str, Any], truth: dict[str, Any],
        sel: list[tuple[str, dict[str, Any]]], workers: int = 4, root: Path = OUT,
        log: Callable[[str], None] = print) -> dict[str, Any]:
    known = known_ticket_keys(world, truth)
    passed, failed, stopped = [], [], None
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(generate_one, llm, world, k, it, known, ledger.settings, root): (k, it) for k, it in sel}
        for fut in as_completed(futs):
            kind, item = futs[fut]
            try:
                rec = fut.result()
            except BudgetExceeded as e:
                stopped = str(e)
                for f in futs:
                    f.cancel()
                continue
            ok = rec["validation"]["passed"]
            (passed if ok else failed).append(item["id"])
            log(f"{'PASS' if ok else 'FAIL'} {kind:10s} {item['id']:32s} attempts={rec['validation']['attempts']} "
                f"run cost=${ledger.cost_usd:.4f}" + ("" if ok else f"  {rec['validation']['problems'][:2]}"))
    return {"passed": sorted(passed), "failed": sorted(failed), "stopped_for_budget": stopped}
