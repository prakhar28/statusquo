"""StatusQuo CLI.

    python -m statusquo ask   --as <person> "question"     evidence the person may see (files)
    python -m statusquo index                              rebuild data/index/
    python -m statusquo embed [--dry-run]                  embed chunks with Vertex (cached)
    python -m statusquo db load [--hash]                   load Postgres + pgvector
    python -m statusquo agent --as <person> "question" [--model]   the status agent
"""
from __future__ import annotations

import argparse
import json
import sys

from .retrieval import Retriever


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m statusquo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ask", help="show the evidence a person may see for a question")
    a.add_argument("question")
    a.add_argument("--as", dest="asker", required=True, help="person id from data/world.json, e.g. elena")
    a.add_argument("--as-of", default="2026-10-30")
    a.add_argument("--max", type=int, default=None, help="newest N items only")
    a.add_argument("--json", action="store_true")
    a.add_argument("--context", action="store_true", help="print the exact text that would go to the model")
    sub.add_parser("evals", help="run the retrieval evals (same as python -m statusquo.evals)")
    sub.add_parser("index", help="rebuild data/index/ from data/ (offline; reads everything once)")
    em = sub.add_parser("embed", help="embed evidence chunks with Vertex AI (only uncached ones)")
    em.add_argument("--dry-run", action="store_true", help="count and estimate cost, no calls")
    em.add_argument("--limit", type=int, default=None)
    db = sub.add_parser("db", help="Postgres")
    db.add_argument("action", choices=["load"])
    db.add_argument("--hash", action="store_true", help="offline hash vectors instead of the committed cache")
    ag = sub.add_parser("agent", help="ask the status agent (Postgres must be loaded)")
    ag.add_argument("question")
    ag.add_argument("--as", dest="asker", required=True)
    ag.add_argument("--as-of", default="2026-10-30")
    ag.add_argument("--model", action="store_true", help="answer with Gemini (costs money); default: rules baseline")
    ag.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "embed":
        from .embed import main_embed
        return main_embed(args)
    if args.cmd == "db":
        from .loader import load
        print(json.dumps(load(use_hash=args.hash), indent=2))
        return 0
    if args.cmd == "agent":
        from synth.llm import Ledger
        from .agent.graph import make_agent, render
        ledger = Ledger()
        s = make_agent(model=args.model, ledger=ledger).ask(args.asker, args.question, args.as_of)
        if args.json:
            print(json.dumps({"answer": s["answer"], "verify": s.get("verify"), "audit": s.get("audit")}, indent=2))
        else:
            print(render(s))
        if ledger.calls:
            print(json.dumps(ledger.close({"command": "statusquo agent"})["cost_usd"]), "USD", file=sys.stderr)
        return 0

    if args.cmd == "index":
        from .store import build_index
        m = build_index()
        print(f"indexed {m['items']} items into {len(m['partitions'])} partitions under data/index/")
        return 0
    if args.cmd == "evals":
        from .evals import main as evals_main
        return evals_main([])

    res = Retriever().retrieve(args.asker, args.question, as_of=args.as_of, max_items=args.max)
    if args.json:
        print(json.dumps(res.to_dict(), indent=2))
    elif args.context:
        print(res.prompt_context() or f"(refused) {res.reason}")
    else:
        if res.refused:
            print(f"REFUSED: {res.reason}")
        else:
            print(f"Features: {', '.join(res.topic_features)}")
            for e in res.evidence:
                print(f"  {e.at[:16]:<16} {e.id:<52} {e.title[:60]}")
        print(json.dumps(res.audit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
