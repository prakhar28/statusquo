"""python -m statusquo ask --as <person> "question" [--as-of YYYY-MM-DD] [--json] [--context]"""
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
    args = ap.parse_args(argv)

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
