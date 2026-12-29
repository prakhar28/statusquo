"""Vectors for synced text, made by the model that made the rest of the database's vectors.

An item is stored first and embedded after, so a model that is off delays the search by meaning,
never the answer: checks and citations read the text itself. Whatever still waits is tried again
at the next read. Every call goes to the cost log.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Callable

from ..db import connect
from ..embed import EMBED_PRICE_PER_M, estimate_tokens, is_vertex_model, make_embedder

log = logging.getLogger("statusquo.connectors")
AT_ONCE = 100
LOGS = Path(os.environ.get("API_COST_DIR", "") or Path(__file__).resolve().parents[2] / "var")


def _make(name: str):
    from synth.llm import Ledger

    LOGS.mkdir(parents=True, exist_ok=True)
    return make_embedder(name, Ledger(log_path=LOGS / "sync_generation_log.jsonl", runs_path=LOGS / "sync_cost_runs.jsonl"))


def _close(emb, connector: str) -> None:
    """Writes this run's total cost, if a model ran."""
    if (ledger := getattr(emb, "ledger", None)) is not None and ledger.calls:
        ledger.close({"command": f"statusquo {connector} sync"})


def embed_waiting(connector: str, url: str, make: Callable | None = None) -> int:
    """How many pieces are still waiting afterwards."""
    todo = "connector = %s AND (embedding IS NULL OR embedder IS DISTINCT FROM %s)"
    emb = None
    while True:
        with connect(url) as db, db.cursor() as cur:
            cur.execute("SELECT value->>'embedder' FROM sq.meta WHERE key = 'load'")
            name = (cur.fetchone() or ["hash"])[0]
            cur.execute(f"SELECT id, sha, text FROM conn.chunks WHERE {todo} ORDER BY id LIMIT %s", (connector, name, AT_ONCE))
            rows = cur.fetchall()
        if not rows:
            _close(emb, connector)
            return 0
        try:
            emb = emb or (make or _make)(name)
            if is_vertex_model(name) and (ledger := getattr(emb, "ledger", None)) is not None:     # MAX_COST_USD, for one round
                ledger.check_budget(sum(estimate_tokens(r[2]) for r in rows) * EMBED_PRICE_PER_M / 1_000_000)
            vecs = emb.embed([r[2] for r in rows], purpose="embed-sync")
        except Exception as e:          # the model is off, over budget, or has no credentials
            _close(emb, connector)
            log.warning("no vectors yet for new %s text: %s", connector, str(e)[:300])
            with connect(url) as db, db.cursor() as cur:
                cur.execute(f"SELECT count(*) FROM conn.chunks WHERE {todo}", (connector, name))
                return cur.fetchone()[0]
        with connect(url) as db, db.cursor() as cur:       # the text may have changed meanwhile: then it stays waiting
            cur.executemany("UPDATE conn.chunks SET embedding = %s, embedder = %s WHERE id = %s AND sha = %s",
                            [(v, name, r[0], r[1]) for r, v in zip(rows, vecs, strict=True)])
