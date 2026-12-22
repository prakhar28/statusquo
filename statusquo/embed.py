"""Chunks and embeddings.

Chunking: one chunk per evidence item; items over CHUNK_CHARS are split on line
boundaries, and each chunk of a meeting keeps the meeting's header line so it still
says what meeting it came from. A chunk has exactly the scope of its evidence item.

Embedding (indexing time, no user involved, so all chunks are embedded; each vector
keeps its chunk's scope and is filtered on it before any search):

    python -m statusquo embed --dry-run     # count chunks not yet cached, estimate cost
    python -m statusquo embed               # Vertex AI, needs ADC (run on the Mac)
    EMBED_MODEL=text-embedding-nomic-embed-text-v1.5 python -m statusquo embed
                                            # free, from LM Studio on this machine

Vectors are cached in data/embeddings/<model>-<dim>.npz keyed by a hash of the chunk
text, and committed like the rest of the generated data, so loading the database
costs nothing. Only new or changed chunks are sent on the next run.

HashEmbedder is a free, deterministic stand-in (hashed word and bigram counts). It
exists so tests and the offline baseline run without credentials. It is not a
semantic model, and results produced with it are labelled as such.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Protocol

import numpy as np

from synth.config import DATA, SETTINGS

from .corpus import Evidence

CHUNK_CHARS = 1800
EMBED_MODEL = os.environ.get("EMBED_MODEL", "gemini-embedding-2")
EMBED_LOCATION = os.environ.get("EMBED_LOCATION", os.environ.get("GOOGLE_CLOUD_LOCATION", "global"))
EMBED_DIM = int(os.environ.get("EMBED_DIM", "768"))
EMBED_PRICE_PER_M = float(os.environ.get("EMBED_PRICE_PER_M", "0.20"))
EMB_DIR = DATA / "embeddings"
CACHE_VERSION = 2   # v1 (Dec 20 first run) could store one merged vector per batch


@dataclass(frozen=True)
class Chunk:
    id: str
    evidence_id: str
    seq: int
    day: str
    scope: frozenset[str]
    text: str

    @property
    def sha(self) -> str:
        return hashlib.sha1(self.text.encode()).hexdigest()


def chunk(e: Evidence) -> list[Chunk]:
    body = f"{e.title}\n{e.text}"
    day = (e.at or "")[:10]
    if len(body) <= CHUNK_CHARS:
        return [Chunk(f"{e.id}~0", e.id, 0, day, e.scope, body)]
    lines = e.text.splitlines()
    header = e.title + ("\n" + lines[0] if e.source == "meeting" and lines else "")
    rest = lines[1:] if e.source == "meeting" else lines
    out, cur = [], []
    for ln in rest:
        if cur and len(header) + sum(len(x) + 1 for x in cur) + len(ln) > CHUNK_CHARS:
            out.append(cur)
            cur = []
        cur.append(ln[:CHUNK_CHARS])
    if cur:
        out.append(cur)
    return [Chunk(f"{e.id}~{i}", e.id, i, day, e.scope, header + "\n" + "\n".join(c)) for i, c in enumerate(out)]


def chunks_of(items: Iterable[Evidence]) -> list[Chunk]:
    return [c for e in items for c in chunk(e)]


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


# --------------------------------------------------------------------------- embedders

class Embedder(Protocol):
    name: str
    dim: int

    def embed(self, texts: list[str], *, purpose: str = "embed") -> np.ndarray: ...


def _normalize(m: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(m, axis=1, keepdims=True)
    n[n == 0] = 1
    return (m / n).astype(np.float32)


class HashEmbedder:
    """Free, deterministic, not semantic. For tests and the offline baseline only."""

    name = "hash"

    def __init__(self, dim: int = EMBED_DIM):
        self.dim = dim

    def embed(self, texts: list[str], *, purpose: str = "embed") -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            words = re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", t.lower())
            grams = words + [a + " " + b for a, b in zip(words, words[1:])]
            for g in grams:
                h = int.from_bytes(hashlib.blake2b(g.encode(), digest_size=8).digest(), "little")
                out[i, h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        return _normalize(np.sign(out) * np.log1p(np.abs(out)))


class EmbeddingCountMismatch(RuntimeError):
    pass


class VertexEmbedder:
    """Gemini embeddings on Vertex AI (ADC). Every call is logged with its cost."""

    def __init__(self, ledger=None, model: str = EMBED_MODEL, dim: int = EMBED_DIM,
                 location: str = EMBED_LOCATION):
        from google import genai

        from synth.llm import Ledger

        self.name, self.dim = model, dim
        self.ledger = ledger or Ledger()
        self.client = genai.Client(vertexai=True, project=SETTINGS.project, location=location)
        # One text per request: gemini-embedding-2 merges a list into a single vector.
        self.batch = int(os.environ.get("EMBED_BATCH", "1"))

    def _call(self, texts: list[str], purpose: str) -> np.ndarray:
        from google.genai import types

        from synth.llm import Usage

        cfg = types.EmbedContentConfig(output_dimensionality=self.dim)
        delay = 2.0
        for attempt in range(6):
            t0 = time.time()
            try:
                resp = self.client.models.embed_content(model=self.name, contents=texts, config=cfg)
                break
            except Exception as e:
                msg = str(e)
                if type(e).__name__ == "DefaultCredentialsError":
                    raise RuntimeError(
                        f"The database holds {self.name} vectors, so questions are embedded with Vertex AI, and no "
                        "Google credentials were found. Either `gcloud auth application-default login`, or switch to "
                        "free local vectors: EMBED_MODEL=text-embedding-nomic-embed-text-v1.5 python -m statusquo embed, "
                        "then python -m statusquo db load with the same EMBED_MODEL.") from e
                if attempt < 5 and any(x in msg for x in ("429", "RESOURCE_EXHAUSTED", "503", "500", "UNAVAILABLE")):
                    time.sleep(delay)
                    delay *= 2
                    continue
                raise
        tokens = _usage_tokens(resp) or sum(estimate_tokens(t) for t in texts)
        got = len(resp.embeddings or [])
        cost = tokens * EMBED_PRICE_PER_M / 1_000_000
        self.ledger.record(purpose, f"{len(texts)} texts", self.name, Usage(input_tokens=tokens),
                           time.time() - t0, cost_usd=cost)
        if got != len(texts):
            # gemini-embedding-2 reads a list of strings as ONE multi-part input and returns
            # one vector for all of it. Never cache that: the caller retries one text per call.
            raise EmbeddingCountMismatch(f"sent {len(texts)} texts, got {got} vectors")
        return np.array([e.values for e in resp.embeddings], dtype=np.float32)

    def embed(self, texts: list[str], *, purpose: str = "embed") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        batches = [texts[i:i + self.batch] for i in range(0, len(texts), self.batch)]
        try:
            first = self._call(batches[0], purpose)
        except EmbeddingCountMismatch:
            if self.batch == 1:
                raise
            self.batch = 1
            return self.embed(texts, purpose=purpose)
        with ThreadPoolExecutor(max_workers=int(os.environ.get("EMBED_WORKERS", "8"))) as ex:
            rest = list(ex.map(lambda b: self._call(b, purpose), batches[1:]))
        out = np.vstack([first, *rest])
        if out.shape != (len(texts), self.dim):
            raise EmbeddingCountMismatch(f"expected {(len(texts), self.dim)}, got {out.shape}")
        return _normalize(np.vstack([first, *rest]))


def is_vertex_model(name: str) -> bool:
    return name.startswith(("gemini-", "text-embedding-00", "text-multilingual-embedding"))


class LocalEmbedder:
    """Embeddings from a server on this machine (LM Studio /v1/embeddings, e.g.
    text-embedding-nomic-embed-text-v1.5, 768 dims). Free; logged with $0 cost.

    Nomic models expect task prefixes; they're added by purpose (a query vs a stored
    chunk). Override with EMBED_QUERY_PREFIX / EMBED_DOC_PREFIX for another model."""

    def __init__(self, ledger=None, model: str = EMBED_MODEL, dim: int = EMBED_DIM, base_url: str | None = None):
        import httpx

        from synth.llm import Ledger

        self.name, self.dim = model, dim
        self.ledger = ledger or Ledger()
        self.base_url = (base_url or SETTINGS.local_base_url).rstrip("/")
        self.http = httpx.Client(timeout=float(os.environ.get("LOCAL_LLM_TIMEOUT_S", "900")))
        nomic = "nomic" in model.lower()
        self.query_prefix = os.environ.get("EMBED_QUERY_PREFIX", "search_query: " if nomic else "")
        self.doc_prefix = os.environ.get("EMBED_DOC_PREFIX", "search_document: " if nomic else "")
        self.batch = int(os.environ.get("EMBED_BATCH_LOCAL", "16"))

    def _call(self, texts: list[str], purpose: str) -> np.ndarray:
        import httpx

        from synth.llm import LocalModelError, Usage

        prefix = self.query_prefix if "query" in purpose else self.doc_prefix
        t0 = time.time()
        try:
            r = self.http.post(self.base_url + "/embeddings", json={"model": self.name, "input": [prefix + t for t in texts]})
        except httpx.HTTPError as e:
            raise LocalModelError(f"Can't reach a local model server at {self.base_url} ({type(e).__name__}). "
                                  f"In LM Studio: start the server and load the embedding model {self.name}.") from e
        if r.status_code >= 400:
            raise LocalModelError(f"{r.status_code} from {self.base_url}/embeddings: {r.text[:300]}")
        body = r.json()
        rows = sorted(body.get("data", []), key=lambda d: d.get("index", 0))
        if len(rows) != len(texts):
            raise EmbeddingCountMismatch(f"sent {len(texts)} texts, got {len(rows)} vectors")
        m = np.array([d["embedding"] for d in rows], dtype=np.float32)
        if m.shape[1] < self.dim:
            raise LocalModelError(f"{self.name} returns {m.shape[1]}-dim vectors; the database stores {self.dim}. "
                                  "Pick a model with at least that many dimensions, e.g. nomic-embed-text-v1.5 (768).")
        tokens = int((body.get("usage") or {}).get("prompt_tokens") or sum(estimate_tokens(t) for t in texts))
        self.ledger.record(purpose, f"{len(texts)} texts", f"local:{self.name}", Usage(input_tokens=tokens),
                           time.time() - t0, cost_usd=0.0)
        return m[:, :self.dim]   # Matryoshka models (nomic v1.5) keep meaning when cut

    def embed(self, texts: list[str], *, purpose: str = "embed") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        parts = [self._call(texts[i:i + self.batch], purpose) for i in range(0, len(texts), self.batch)]
        return _normalize(np.vstack(parts))


def make_embedder(name: str, ledger=None):
    """The embedder that produced vectors called `name`: hash, Vertex (gemini-*), or local."""
    if name == "hash":
        return HashEmbedder()
    if is_vertex_model(name):
        return VertexEmbedder(ledger, model=name)
    return LocalEmbedder(ledger, model=name)


def _usage_tokens(resp) -> int:
    for attr in ("usage_metadata", "metadata"):
        m = getattr(resp, attr, None)
        for f in ("prompt_token_count", "total_token_count", "billable_token_count"):
            v = getattr(m, f, None) if m is not None else None
            if v:
                return int(v)
    toks = [getattr(getattr(e, "statistics", None), "token_count", None) for e in getattr(resp, "embeddings", [])]
    return int(sum(t for t in toks if t)) if toks and all(toks) else 0


# --------------------------------------------------------------------------- cache

class EmbeddingCache:
    def __init__(self, model: str = EMBED_MODEL, dim: int = EMBED_DIM, directory: Path = EMB_DIR):
        self.path = Path(directory) / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', model)}-{dim}.npz"
        self.model, self.dim = model, dim
        self.vecs: dict[str, np.ndarray] = {}
        if self.path.exists():
            z = np.load(self.path, allow_pickle=False)
            version = int(z["version"]) if "version" in z.files else 1
            if version < CACHE_VERSION:
                print(f"ignoring {self.path.name}: written before cache version {CACHE_VERSION} (may hold merged vectors)")
                return
            for sha, v in zip(z["sha"], z["vec"]):
                self.vecs[str(sha)] = v.astype(np.float32)

    def missing(self, chunks: list[Chunk]) -> list[Chunk]:
        seen, out = set(), []
        for c in chunks:
            if c.sha not in self.vecs and c.sha not in seen:
                seen.add(c.sha)
                out.append(c)
        return out

    def get(self, c: Chunk) -> np.ndarray | None:
        return self.vecs.get(c.sha)

    def add(self, chunks: list[Chunk], m: np.ndarray) -> None:
        if len(chunks) != len(m):
            raise ValueError(f"{len(chunks)} chunks but {len(m)} vectors; refusing to cache a mismatch")
        for c, v in zip(chunks, m):
            self.vecs[c.sha] = v

    def save(self, keep: set[str] | None = None) -> None:
        shas = sorted(s for s in self.vecs if keep is None or s in keep)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(self.path, version=np.array(CACHE_VERSION), sha=np.array(shas),
                            vec=np.array([self.vecs[s] for s in shas], dtype=np.float16).reshape(len(shas), self.dim))


def run_embed(dry_run: bool = False, limit: int | None = None) -> dict:
    from synth.llm import Ledger

    from .store import IndexStore

    store = IndexStore()
    items = [e for k in store.manifest["partitions"] for e in store.load(k)]
    chunks = chunks_of(items)
    cache = EmbeddingCache()
    todo = cache.missing(chunks)
    if limit is not None:
        todo = todo[:limit]
    tokens = sum(estimate_tokens(c.text) for c in todo)
    est = tokens * EMBED_PRICE_PER_M / 1_000_000 if is_vertex_model(EMBED_MODEL) else 0.0
    report = {"model": EMBED_MODEL, "dim": EMBED_DIM, "chunks": len(chunks), "cached": len(chunks) - len(cache.missing(chunks)),
              "to_embed": len(todo), "est_tokens": tokens, "est_cost_usd": round(est, 4)}
    if dry_run or not todo:
        return report
    ledger = Ledger()
    emb = make_embedder(EMBED_MODEL, ledger)
    for i in range(0, len(todo), 200):  # save as we go
        part = todo[i:i + 200]
        cache.add(part, emb.embed([c.text for c in part]))
        cache.save(keep={c.sha for c in chunks})
        print(f"  embedded {min(i + 200, len(todo))}/{len(todo)}  ${ledger.cost_usd:.4f}", flush=True)
    s = ledger.close({"command": "statusquo embed"})
    report.update(embedded=len(todo), cost_usd=s["cost_usd"], calls=s["calls"])
    return report


def main_embed(args) -> int:
    rep = run_embed(dry_run=args.dry_run, limit=args.limit)
    print(json.dumps(rep, indent=2))
    return 0
