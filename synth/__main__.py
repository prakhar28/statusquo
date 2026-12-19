"""CLI: python -m synth <command>

Offline (no Gemini, free, deterministic):
  build        world + timeline + structured artifacts + evals + seed SQL
  world | timeline | render | evals | seed-sql   (individual steps)

Gemini (runs on your Mac with Application Default Credentials):
  text         generate transcripts, Slack threads and Figma comments, validated (Layers 3b + 4)
               --dry-run  estimate tokens and cost, no calls
               --only transcript|slack|figma   --ids M-standup-billing-d05 ...   --limit N
               --force    regenerate even if cached     --workers N (default 4)
  validate     re-run Layer 4 on cached text that failed, without regenerating (--all for everything)
  cost         totals from data/generation_log.jsonl
  status       what's generated, what passed, what's missing
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict

from .config import DATA, SETTINGS
from .util import read_json, write_json


def cmd_world(_a) -> None:
    from .world import build_world
    write_json(DATA / "world.json", build_world(SETTINGS.seed))
    print("wrote data/world.json")


def cmd_timeline(_a) -> None:
    from .timeline import build_truth
    world = read_json(DATA / "world.json")
    truth = build_truth(world, SETTINGS.seed)
    write_json(DATA / "truth" / "events.json", truth["events"])
    write_json(DATA / "truth" / "state.json", truth["state"])
    write_json(DATA / "truth" / "comms.json", truth["comms"])
    write_json(DATA / "truth" / "traps.json", truth["traps"])
    c = truth["comms"]
    print(f"wrote data/truth/: {len(truth['events'])} events, {len(c['meetings'])} meetings, "
          f"{len(c['slack'])} Slack threads, {len(c['figma'])} Figma files, {len(truth['traps'])} traps/controls")


def load_truth() -> dict:
    t = DATA / "truth"
    return {"events": read_json(t / "events.json"), "state": read_json(t / "state.json"),
            "comms": read_json(t / "comms.json"), "traps": read_json(t / "traps.json")}


def cmd_render(_a) -> None:
    from .artifacts.structured import render_calendar, render_github, render_jira
    world, truth = read_json(DATA / "world.json"), load_truth()
    a = DATA / "artifacts"
    jira, gh, cal = render_jira(world, truth), render_github(world, truth), render_calendar(world, truth)
    write_json(a / "jira.json", jira)
    write_json(a / "github.json", gh)
    write_json(a / "calendar.json", cal)
    print(f"wrote data/artifacts/: {len(jira['issues'])} Jira issues, {len(gh['commits'])} commits, "
          f"{len(gh['pull_requests'])} PRs, {len(cal['events'])} calendar events")


def cmd_evals(_a) -> None:
    from .evals import build_evals
    ev = build_evals(read_json(DATA / "world.json"), load_truth(), SETTINGS.seed)
    write_json(DATA / "evals" / "questions.json", {k: v for k, v in ev.items() if k != "extraction"})
    write_json(DATA / "evals" / "extraction.json", ev["extraction"])
    by = defaultdict(int)
    for q in ev["questions"]:
        by[q["type"]] += 1
    print(f"wrote data/evals/: {ev['count']} questions {dict(by)}, {len(ev['extraction'])} extraction cases")


def cmd_seed_sql(_a) -> None:
    from .seed_sql import build_seed
    (DATA / "seed.sql").write_text(build_seed(DATA))
    print("wrote data/seed.sql (load with: psql \"$DATABASE_URL\" -f db/schema.sql -f data/seed.sql)")


def cmd_build(a) -> None:
    for f in (cmd_world, cmd_timeline, cmd_render, cmd_evals, cmd_seed_sql):
        f(a)


def cmd_text(a) -> None:
    from .artifacts import text as T
    from .llm import GeminiClient, Ledger
    world, truth = read_json(DATA / "world.json"), load_truth()
    sel = T.select(truth, a.only, a.ids, a.limit, a.force)
    if not sel:
        print("nothing to do: everything selected is cached and passed validation (use --force to redo)")
        return
    est = T.estimate(world, sel)
    print(f"model={SETTINGS.model} validator={SETTINGS.validator_model} location={SETTINGS.location} "
          f"thinking: generation={SETTINGS.generation_thinking} validator={SETTINGS.validator_thinking}")
    print(f"{len(sel)} artifacts selected. Estimate: ${est['total_cost_usd']:.2f} ({est['assumes']}); "
          f"cap MAX_COST_USD=${SETTINGS.max_cost_usd:.2f}")
    for k, v in est["by_kind"].items():
        print(f"  {k:10s} items={v['items']:3d} ~in={v['input_tokens']:,} ~out={v['output_tokens']:,} ~${v['cost_usd']:.3f}")
    if a.dry_run:
        return
    ledger = Ledger()
    client = GeminiClient(ledger)
    res = T.run(client, ledger, world, truth, sel, workers=a.workers)
    summary = ledger.close({"command": "text", "passed": len(res["passed"]), "failed": len(res["failed"]),
                            "stopped_for_budget": res["stopped_for_budget"]})
    print(json.dumps(summary, indent=2))
    if res["failed"]:
        print(f"\n{len(res['failed'])} failed validation after retries: {res['failed']}\n"
              f"Re-run `python -m synth text` to retry only those.")
    if res["stopped_for_budget"]:
        print(f"\nSTOPPED: {res['stopped_for_budget']}")


def cmd_validate(a) -> None:
    from .artifacts import text as T
    from . import validate as V
    from .llm import GeminiClient, Ledger
    world, truth = read_json(DATA / "world.json"), load_truth()
    known = T.known_ticket_keys(world, truth)
    ledger = Ledger()
    client = GeminiClient(ledger)
    n_ok = n_bad = 0
    for kind, item in T.all_items(truth):
        if a.only and kind not in a.only or a.ids and item["id"] not in a.ids:
            continue
        p = T.path_for(kind, item)
        if not p.exists():
            continue
        rec = read_json(p)
        if rec["validation"].get("passed") and not a.all:
            continue
        raw = rec["content"]
        probs = V.deterministic_checks(kind, item, raw, world, known)
        warns, report = [], {}
        if not probs:
            report = client.generate_json(V.validation_prompt(kind, item, V.to_text(kind, raw)), V.VALIDATION_SCHEMA,
                                          model=SETTINGS.validator_model, purpose=f"validate:{kind}", artifact=item["id"],
                                          thinking=SETTINGS.validator_thinking)
            ok, probs, warns = V.judge(kind, item, report)
        ok = not probs
        rec["validation"].update({"passed": ok, "problems": probs, "warnings": warns, "report": report})
        write_json(p, rec)
        n_ok += ok
        n_bad += not ok
        print(f"{'PASS' if ok else 'FAIL'} {item['id']} {probs[:2] if probs else ''}")
    print(json.dumps(ledger.close({"command": "validate", "passed": n_ok, "failed": n_bad}), indent=2))


def cmd_cost(_a) -> None:
    from .llm import LOG_PATH
    if not LOG_PATH.exists():
        print("no Gemini calls logged yet")
        return
    tot = defaultdict(float)
    by_purpose = defaultdict(lambda: defaultdict(float))
    for line in LOG_PATH.read_text().splitlines():
        r = json.loads(line)
        for k in ("input_tokens", "output_tokens", "thinking_tokens", "cost_usd"):
            tot[k] += r[k]
            by_purpose[r["purpose"]][k] += r[k]
        tot["calls"] += 1
        by_purpose[r["purpose"]]["calls"] += 1
    print(f"all runs: {int(tot['calls'])} calls, in={int(tot['input_tokens']):,} out={int(tot['output_tokens']):,} "
          f"thinking={int(tot['thinking_tokens']):,}  cost=${tot['cost_usd']:.4f}")
    for p, v in sorted(by_purpose.items()):
        print(f"  {p:22s} calls={int(v['calls']):4d} cost=${v['cost_usd']:.4f}")


def cmd_status(_a) -> None:
    from .artifacts import text as T
    from . import artifacts  # noqa: F401
    truth = load_truth()
    counts = defaultdict(lambda: defaultdict(int))
    for kind, item in T.all_items(truth):
        p = T.path_for(kind, item)
        if not p.exists():
            counts[kind]["missing"] += 1
            continue
        rec = read_json(p)
        if rec.get("brief_hash") not in {T.P.brief_hash(item, kind)} | T.P.legacy_brief_hashes(item, kind):
            counts[kind]["stale_brief"] += 1
        elif rec["validation"]["passed"]:
            counts[kind]["passed"] += 1
        else:
            counts[kind]["failed"] += 1
    for k, v in counts.items():
        print(f"{k:10s} " + "  ".join(f"{s}={n}" for s, n in sorted(v.items())))


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m synth", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in [("world", cmd_world), ("timeline", cmd_timeline), ("render", cmd_render),
                     ("evals", cmd_evals), ("seed-sql", cmd_seed_sql), ("build", cmd_build),
                     ("cost", cmd_cost), ("status", cmd_status)]:
        sub.add_parser(name).set_defaults(fn=fn)
    for name, fn in [("text", cmd_text), ("validate", cmd_validate)]:
        sp = sub.add_parser(name)
        sp.add_argument("--only", nargs="+", choices=["transcript", "slack", "figma"])
        sp.add_argument("--ids", nargs="+")
        sp.set_defaults(fn=fn)
        if name == "validate":
            sp.add_argument("--all", action="store_true", help="re-check items that already passed too")
        if name == "text":
            sp.add_argument("--limit", type=int)
            sp.add_argument("--force", action="store_true")
            sp.add_argument("--dry-run", action="store_true")
            sp.add_argument("--workers", type=int, default=4)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
