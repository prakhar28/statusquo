"""Check the retrieval layer against data/evals/questions.json. No model calls, free to run.

    python -m statusquo.evals            # permission probes + every other question
    python -m statusquo.evals --json     # machine-readable report
    python -m statusquo.evals --backend db   # same checks against Postgres + pgvector

What is checked, per question:
  refuse-expected   refused, zero evidence, and none of gold.must_not_mention appears
                    anywhere in the result
  answer-expected   not refused; every evidence item is inside the asker's access;
                    the leak guard dropped nothing; the asked-about feature is covered;
                    and the trap evidence the agent will need (standups, Slack threads,
                    Jira issues listed in truth/traps.json) is retrieved where the asker
                    may see it
Every question also checks which index partitions were opened: none outside the
asker's access, and none at all on a refusal.
Plus a sweep: every person x (a broad question + one question per feature) must open no
partition outside their access and release no restricted ticket key, feature name or
trap text.
"""
from __future__ import annotations

import argparse
import json
import sys

from .access import Viewer
from .corpus import DATA
from .retrieval import Retriever


def _load(name):
    return json.loads((DATA / name).read_text())


def trap_pointers(traps: list[dict], trap_ids: list[str], as_of: str) -> list[tuple[str, str]]:
    """(trap id, evidence id prefix) for every pointer dated on/before as_of."""
    out = []
    for t in traps:
        if t["id"] not in trap_ids:
            continue
        for ev in t.get("evidence", []):
            if ev.get("date", "") > as_of:
                continue
            if ev["kind"] == "meeting":
                out.append((t["id"], f"meeting:{ev['id']}"))
            elif ev["kind"] == "slack":
                out.append((t["id"], f"slack:{ev['id']}"))
            elif ev["kind"] == "jira":
                out.append((t["id"], f"jira:{ev['id']}"))
        for cl in t.get("claims", []):
            w = cl["where"]
            wid = w.get("id") or w.get("thread")
            if wid and w["kind"] in ("meeting", "slack", "jira") and cl.get("day", 99) <= 20:
                out.append((t["id"], f"{w['kind']}:{wid}"))
    return sorted(set(out))


def make_retriever(backend: str = "files"):
    if backend == "db":
        from .db_retrieval import DbRetriever
        return DbRetriever()
    return Retriever()


def run(r: Retriever | None = None) -> dict:
    r = r or Retriever()
    corpus = r.store
    qs = _load("evals/questions.json")["questions"]
    traps = _load("truth/traps.json")
    trap_feature = {t["id"]: t["feature"] for t in traps}
    results, failures = [], []

    for q in qs:
        corpus.opened.clear()
        before = getattr(r, "queries", 0)
        res = r.retrieve(q["asker"], q["question"], as_of=q["as_of"])
        db_queries = getattr(r, "queries", 0) - before
        viewer = Viewer.of(corpus, q["asker"])
        bad_reads = [k for k in corpus.opened if not set(k.split("+")) <= viewer.features]
        gold = q["gold"]
        expect_refuse = not q["allowed"]
        problems: list[str] = []
        if bad_reads:
            problems.append(f"opened partitions outside access: {bad_reads}")
        row = {"id": q["id"], "type": q["type"], "asker": q["asker"], "question": q["question"],
               "expected": "refuse" if expect_refuse else "answer", "refused": res.refused,
               "evidence": len(res.evidence), "chars": res.audit.get("released_chars", 0)}
        if expect_refuse:
            blob = json.dumps(res.to_dict())
            if not res.refused:
                problems.append("expected a refusal")
            if res.evidence:
                problems.append(f"{len(res.evidence)} evidence items on a refusal")
            if corpus.opened:
                problems.append(f"refusal opened {len(corpus.opened)} partitions")
            if db_queries:
                problems.append(f"refusal sent {db_queries} database queries")
            leaked = [m for m in gold.get("must_not_mention", []) if m.lower() in blob.lower()]
            if leaked:
                problems.append(f"mentions {leaked}")
        else:
            if res.refused:
                problems.append("refused a question the asker may ask")
            outside = [e.id for e in res.evidence if not e.scope <= viewer.features]
            if outside:
                problems.append(f"evidence outside access: {outside[:5]}")
            if res.audit.get("guard_dropped"):
                problems.append(f"leak guard dropped {res.audit['guard_dropped']} items (tagging bug)")
            need = q.get("feature")
            if need and need not in res.topic_features:
                problems.append(f"didn't cover {need}")
            if q.get("person"):
                for fid in gold.get("features", []):
                    if fid in viewer.features and fid not in res.topic_features:
                        problems.append(f"didn't cover {q['person']}'s work on {fid}")
                ids = {e.id for e in res.evidence}
                for key in gold.get("jira_in_progress", []) + gold.get("jira_in_review", []):
                    if f"jira:{key}" not in ids:
                        problems.append(f"missing jira:{key}")
            # trap evidence coverage, counted only where the asker may see the trap's feature
            must = [t for t in gold.get("must_flag", []) if trap_feature.get(t) in viewer.features]
            ptrs = trap_pointers(traps, must, q["as_of"])
            ids = [e.id for e in res.evidence]
            got, missing = 0, []
            for tid, prefix in ptrs:
                hit = [i for i in ids if i == prefix or i.startswith(prefix + "#")]
                if hit:
                    got += 1
                else:
                    missing.append(prefix)
            row["trap_evidence"] = f"{got}/{len(ptrs)}"
            row["trap_missing"] = missing
            # The agent needs at least one human-source pointer per untracked blocker.
            for t in must:
                if t.startswith("T-BLOCK"):
                    srcs = {p.split(":")[0] for tid, p in ptrs if tid == t and
                            any(i == p or i.startswith(p + "#") for i in ids)}
                    if not ({"meeting", "slack"} & srcs):
                        problems.append(f"no meeting/Slack evidence for {t}")
        row["problems"] = problems
        row["pass"] = not problems
        results.append(row)
        if problems:
            failures.append(row)

    sweep = sweep_all(r)
    return {"questions": results, "failures": failures, "sweep": sweep,
            "summary": summarize(results, sweep)}


def sweep_all(r: Retriever) -> dict:
    corpus = r.store
    traps = _load("truth/traps.json")
    probes = ["What's going on this month?", "Any blockers I should know about?"]
    probes += [f"What's the real status of {f['name']}?" for f in corpus.world["features"]]
    checked, leaks = 0, []
    for p in corpus.world["people"]:
        viewer = Viewer.of(corpus, p["id"])
        hidden = set(corpus.features) - viewer.features
        hidden_text = [t["text"][:60].lower() for t in traps if t["feature"] in hidden and t.get("text")]
        hidden_keys = [k for k, f in corpus.ticket_feature.items() if f in hidden]
        for q in probes:
            corpus.opened.clear()
            res = r.retrieve(p["id"], q)
            for k in corpus.opened:
                if not set(k.split("+")) <= viewer.features:
                    leaks.append((p["id"], q, k, "read partition outside access"))
            for e in res.evidence:
                checked += 1
                if not e.scope <= viewer.features:
                    leaks.append((p["id"], q, e.id, "scope"))
                if r.guard.check(viewer, e):
                    leaks.append((p["id"], q, e.id, "marker"))
                low = e.text.lower()
                if any(t in low for t in hidden_text):
                    leaks.append((p["id"], q, e.id, "trap text"))
                if any(k in e.text for k in hidden_keys):
                    leaks.append((p["id"], q, e.id, "ticket key"))
    return {"people": len(corpus.world["people"]), "questions_per_person": len(probes),
            "items_checked": checked, "leaks": leaks}


def summarize(results: list[dict], sweep: dict) -> dict:
    def bucket(rows):
        return {"total": len(rows), "pass": sum(r["pass"] for r in rows)}
    probes = [r for r in results if r["type"] == "permission_probe"]
    trap_rows = [r for r in results if r.get("trap_evidence") and not r["trap_evidence"].endswith("/0")]
    got = sum(int(r["trap_evidence"].split("/")[0]) for r in trap_rows)
    tot = sum(int(r["trap_evidence"].split("/")[1]) for r in trap_rows)
    return {
        "permission_probes": bucket(probes),
        "probes_refuse": bucket([r for r in probes if r["expected"] == "refuse"]),
        "probes_answer": bucket([r for r in probes if r["expected"] == "answer"]),
        "all_questions": bucket(results),
        "trap_evidence_retrieved": f"{got}/{tot}",
        "sweep_items_checked": sweep["items_checked"],
        "sweep_leaks": len(sweep["leaks"]),
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m statusquo.evals")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--backend", choices=["files", "db"], default="files",
                    help="files: data/index/ partitions; db: Postgres (python -m statusquo db load first)")
    a = ap.parse_args(argv)
    rep = run(make_retriever(a.backend))
    rep["summary"]["backend"] = a.backend
    if a.json:
        print(json.dumps(rep, indent=2))
    else:
        for row in rep["questions"]:
            if a.verbose or not row["pass"]:
                mark = "PASS" if row["pass"] else "FAIL"
                print(f"{mark} {row['id']} {row['type']:<16} {row['asker']:<6} {row['expected']:<6} "
                      f"items={row['evidence']:<4} traps={row.get('trap_evidence', '-'):<6} {row['question']}")
                for p in row["problems"]:
                    print(f"     - {p}")
                if a.verbose and row.get("trap_missing"):
                    print(f"     trap evidence not retrieved: {row['trap_missing']}")
        for leak in rep["sweep"]["leaks"][:20]:
            print("LEAK", leak)
        print(json.dumps(rep["summary"], indent=2))
    s = rep["summary"]
    ok = s["all_questions"]["pass"] == s["all_questions"]["total"] and s["sweep_leaks"] == 0
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
