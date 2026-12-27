"""StatusQuo CLI.

    python -m statusquo ask   --as <person> "question"     evidence the person may see (files)
    python -m statusquo index                              rebuild data/index/
    python -m statusquo embed [--dry-run]                  embed chunks with Vertex (cached)
    python -m statusquo db load [--hash]                   load Postgres + pgvector
    python -m statusquo agent --as <person> "question" [--model]   the status agent
    python -m statusquo db load --if-needed                skip if this dataset is already loaded
    python -m statusquo users seed                         demo users in the Firebase Auth emulator
    python -m statusquo serve [--port 8000]                API + web app
    python -m statusquo github sync [--every SECONDS]      copy the connected GitHub repositories (read-only)
    python -m statusquo jira login [--setup]               store a Jira credential on this machine
    python -m statusquo jira check                         can the app's credential do its job?
    python -m statusquo jira fill [--apply]                put the sample work into an empty Jira site
    python -m statusquo jira sync | run | forget           read Jira once | the background worker | drop the copy
    python -m statusquo tickets --as <person> <meeting id> [--model] [--save]   draft tickets from a meeting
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
    db.add_argument("--if-needed", action="store_true", help="do nothing if this dataset is already loaded")
    gh = sub.add_parser("github", help="the read-only GitHub connector (config/connectors.json)")
    gh.add_argument("action", choices=["sync"])
    gh.add_argument("--every", type=int, default=None, help="keep syncing, this many seconds apart (60 or more)")
    ji = sub.add_parser("jira", help="the real Jira connection (STATUSQUO_JIRA_SITE, config/connectors.json)")
    ji.add_argument("action", choices=["login", "check", "fill", "sync", "run", "forget"])
    ji.add_argument("--setup", action="store_true", help="login: store the administrator's token for `fill`, not the app's")
    ji.add_argument("--apply", action="store_true", help="fill: do it (default: only say what it would do)")
    us = sub.add_parser("users", help="Firebase Auth emulator users")
    us.add_argument("action", choices=["seed"])
    sv = sub.add_parser("serve", help="run the API and web app")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=8000)
    ag = sub.add_parser("agent", help="ask the status agent (Postgres must be loaded)")
    ag.add_argument("question")
    ag.add_argument("--as", dest="asker", required=True)
    ag.add_argument("--as-of", default=None, help="YYYY-MM-DD; default: today for a connected repository, else 2026-10-30")
    ag.add_argument("--model", action="store_true", help="answer with the model from LLM_PROVIDER (gemini costs money, local is free); default: rules baseline")
    ag.add_argument("--json", action="store_true")
    tk = sub.add_parser("tickets", help="draft tickets from a meeting (Postgres must be loaded)")
    tk.add_argument("meeting", help="meeting id, e.g. M-standup-mobile-d06")
    tk.add_argument("--as", dest="asker", required=True)
    tk.add_argument("--model", action="store_true", help="draft with the model from LLM_PROVIDER (gemini costs money, local is free); default: rules baseline")
    tk.add_argument("--save", action="store_true", help="save the drafts for review in the web app")
    args = ap.parse_args(argv)

    if args.cmd == "tickets":
        from .db import APP_URL, connect
        from .store import IndexStore
        from .tickets.graph import TicketFlow
        from .tickets.repo import TicketRepo
        st = IndexStore()
        ledger = extractor = None
        if args.model:
            from synth.llm import Ledger

            from .tickets.extract import make_extractor
            ledger = Ledger()
            extractor = make_extractor(ledger)
        flow = TicketFlow(TicketRepo(connect(APP_URL, autocommit=True)), st.world, st.manifest["ticket_feature"],
                          extractor, save=args.save, ledger=ledger)
        s = flow.run(args.asker, args.meeting)
        if s.get("refused"):
            print(s["reason"])
            return 1
        for d in s["drafts"]:
            tracked = f" [already tracked as {d['existing_ticket']}]" if d["existing_ticket"] else (
                f" [looks like {d['duplicate_hint']}]" if d["duplicate_hint"] else "")
            print(f"- {d['kind']:<11} {d['feature']:<20} {d['summary']}{tracked}")
            print(f"    assignee {d['assignee']}, estimate {d['estimate_days']}, blocks {d['blocks'] or '-'}, "
                  f"cites {', '.join(d['citations'])}")
        for x in s["dropped"]:
            print(f"  dropped: {x['summary'] or '(withheld)'}: {x['why']}")
        if ledger is not None:
            c = ledger.close({"command": "tickets", "person": args.asker, "meeting": args.meeting})
            print(f"cost ${c['cost_usd']:.4f} ({c['input_tokens']} in, {c['output_tokens']} out, {c['thinking_tokens']} thinking)")
        return 0

    if args.cmd == "embed":
        from .embed import main_embed
        return main_embed(args)
    if args.cmd == "db":
        from .loader import ensure_tickets, load, needs_load
        if args.if_needed and not needs_load():
            print("already loaded; mock Jira:", json.dumps(ensure_tickets()))
            return 0
        print(json.dumps(load(use_hash=args.hash), indent=2))
        return 0
    if args.cmd == "github":
        if args.every is not None and args.every < 60:
            ap.error("--every must be 60 or more")
        from .github.sync import main_sync
        return main_sync(args.every)
    if args.cmd == "jira":
        from .jira.cli import main_jira
        return main_jira(args)
    if args.cmd == "users":
        from .api.auth import seed_users
        from .api.settings import ApiSettings
        from .store import IndexStore
        print(json.dumps(seed_users(ApiSettings(), IndexStore().world)))
        return 0
    if args.cmd == "serve":
        import uvicorn
        uvicorn.run("statusquo.api.app:create_app", factory=True, host=args.host, port=args.port)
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
