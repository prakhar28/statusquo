"""StatusQuo HTTP API, and the web app (static files in statusquo/web/).

    GET  /api/health    database reachable, which embedder the vectors came from
    GET  /api/config    what the sign-in page needs (Firebase settings; the demo people)
    GET  /api/me        the signed-in person and the features they may see
    POST /api/ask       ask the status agent {question, as_of?, model?}

Who is asking comes only from the verified Firebase ID token (auth.py). The request body
has no asker field, and unknown fields are rejected, so a client can't pick a viewer.
The agent then runs exactly as on the CLI: access check before any read, every read as
the app role under row-level security, citations checked against what was released.

    uvicorn --factory statusquo.api.app:create_app --port 8000      (or: python -m statusquo serve)
"""
# No `from __future__ import annotations`: FastAPI must see the real Depends() types of
# the route parameters, which are defined inside create_app().
import logging
import os
import queue
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import date
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..agent.graph import StatusAgent
from ..embed import HashEmbedder
from ..store import IndexStore
from .auth import AuthError, FirebaseVerifier, Principal, Verifier, demo_users, seed_users
from .settings import ApiSettings

log = logging.getLogger("statusquo.api")
WEB = Path(__file__).resolve().parent.parent / "web"
COST_DIR = Path(os.environ.get("API_COST_DIR", Path(__file__).resolve().parents[2] / "var"))
SNIPPET = 700


# ------------------------------------------------------------------ request / response
class AskIn(BaseModel):
    model_config = ConfigDict(extra="forbid")   # no "asker", "viewer", "person"... ever
    question: str = Field(min_length=3, max_length=500)
    as_of: str | None = None
    model: bool = False

    @field_validator("as_of")
    @classmethod
    def _date(cls, v):
        if v is not None:
            date.fromisoformat(v)
        return v


class RetrieverPool:
    """One app-role connection per concurrent request. A psycopg connection runs one
    transaction at a time, and every read is a viewer_session() transaction."""

    def __init__(self, size: int, factory):
        self.size, self.factory = size, factory
        self.q: queue.Queue = queue.Queue()
        self.made = 0
        self.lock = threading.Lock()

    @contextmanager
    def get(self, timeout: float = 30.0):
        try:
            r = self.q.get_nowait()
        except queue.Empty:
            with self.lock:
                make = self.made < self.size
                if make:
                    self.made += 1
            if make:
                try:
                    r = self.factory()
                except Exception:
                    with self.lock:
                        self.made -= 1
                    raise
            else:
                r = self.q.get(timeout=timeout)
        r.store.opened.clear()
        try:
            yield r
        except Exception:
            try:  # a broken connection is replaced, not reused
                r.conn.close()
            finally:
                with self.lock:
                    self.made -= 1
            raise
        else:
            self.q.put(r)


class Spend:
    """Gemini spend by this API process. Requests stop being allowed a model answer once
    it would pass API_MAX_COST_USD."""

    def __init__(self, cap: float):
        self.cap, self.usd, self.lock = cap, 0.0, threading.Lock()

    def ok(self, estimate: float = 0.02) -> bool:
        with self.lock:
            return self.usd + estimate <= self.cap

    def add(self, usd: float) -> None:
        with self.lock:
            self.usd += usd


# ------------------------------------------------------------------ the app
def create_app(settings: ApiSettings | None = None, verifier: Verifier | None = None,
               retriever_factory=None, gemini_factory=None) -> FastAPI:
    """verifier / retriever_factory / gemini_factory are for tests; production builds
    them from settings."""
    settings = settings or ApiSettings()
    settings.check()
    if not log.handlers and not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s %(message)s")
    world = IndexStore().world
    people = {p["id"]: p for p in world["people"]}
    features = {f["id"]: f for f in world["features"]}
    state: dict = {}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if retriever_factory is None:
            from ..db_retrieval import DbRetriever
            factory = DbRetriever
        else:
            factory = retriever_factory
        state["pool"] = RetrieverPool(settings.pool_size, factory)
        state["spend"] = Spend(settings.max_cost_usd)
        state["verify"] = verifier or FirebaseVerifier(settings, set(people))
        if settings.demo and verifier is None:
            res = seed_users(settings, world)
            log.info("demo users in the Auth emulator: %s", res)
        yield

    app = FastAPI(title="StatusQuo", version="0.2.0", lifespan=lifespan,
                  docs_url="/api/docs", openapi_url="/api/openapi.json")

    @app.exception_handler(AuthError)
    async def _auth_error(_: Request, e: AuthError):
        return JSONResponse({"detail": e.detail}, status_code=e.status,
                            headers={"WWW-Authenticate": "Bearer"} if e.status == 401 else None)

    def principal(authorization: Annotated[str | None, Header()] = None) -> Principal:
        if not authorization or not authorization.lower().startswith("bearer "):
            raise AuthError(401, "sign in first")
        return state["verify"](authorization.split(" ", 1)[1].strip())

    Who = Annotated[Principal, Depends(principal)]

    # -------------------------------------------------------------- public
    @app.get("/api/health")
    def health():
        try:
            with state["pool"].get(timeout=5) as r:
                emb = r.embedder_name()
            return {"ok": True, "db": True, "embedder": emb}
        except Exception as e:
            return JSONResponse({"ok": False, "db": False, "error": type(e).__name__}, status_code=503)

    @app.get("/api/config")
    def config():
        out = {"firebase": {"projectId": settings.firebase_project, "apiKey": settings.firebase_api_key,
                            "emulatorUrl": settings.public_auth_url if settings.emulator_host else None},
               "gemini": settings.allow_gemini, "as_of": {"default": settings.as_of_default,
                                                          "min": settings.as_of_min, "max": settings.as_of_default},
               "demo": None}
        if settings.demo:
            out["demo"] = {"password": settings.demo_password,
                           "people": [{k: u[k] for k in ("email", "display_name", "role", "team")}
                                      for u in demo_users(world)]}
        return out

    # -------------------------------------------------------------- signed in
    @app.get("/api/me")
    def me(who: Who):
        p = people[who.person]
        fs = sorted(world["access"].get(who.person, []))
        return {"person": p["id"], "name": p["name"], "role": p["role"], "team": p.get("team"),
                "email": who.email, "features": [{"id": f, "name": features[f]["name"]} for f in fs]}

    @app.post("/api/ask")
    def ask(body: AskIn, who: Who):
        as_of = body.as_of or settings.as_of_default
        if not settings.as_of_min <= as_of <= settings.as_of_default:
            raise HTTPException(422, f"as_of must be between {settings.as_of_min} and {settings.as_of_default}")
        use_model = body.model
        if use_model and not settings.allow_gemini:
            raise HTTPException(403, "Gemini answers are turned off on this server (STATUSQUO_ALLOW_GEMINI=0)")
        if use_model and not state["spend"].ok():
            raise HTTPException(429, f"this server's Gemini budget (${settings.max_cost_usd:.2f}) is used up")
        t0 = time.time()
        ledger = None
        with state["pool"].get() as r:
            if use_model:
                answerer, embedder, ledger = (gemini_factory or _gemini)(r)
            else:
                from ..agent.llm import RulesAnswerer
                answerer, embedder = RulesAnswerer(), HashEmbedder()
            agent = StatusAgent(r, answerer, embedder)
            s = agent.ask(who.person, body.question, as_of)   # viewer from the token, never the body
            opened = list(r.store.opened)
        cost = None
        if ledger is not None and ledger.calls:
            summ = ledger.close({"command": "api ask", "person": who.person})
            cost = {"usd": summ["cost_usd"], "input_tokens": summ["input_tokens"],
                    "output_tokens": summ["output_tokens"], "thinking_tokens": summ["thinking_tokens"]}
            state["spend"].add(summ["cost_usd"])
        out = _response(s, answerer.name, cost, features, int((time.time() - t0) * 1000), opened)
        log.info("ask person=%s refused=%s db_queries=%s answerer=%s cost=%s ms=%s", who.person, out["refused"],
                 out["audit"].get("db_queries"), answerer.name, cost and cost["usd"], out["ms"])
        return out

    # -------------------------------------------------------------- web app
    if WEB.exists():
        app.mount("/static", StaticFiles(directory=WEB), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(WEB / "index.html")

    return app


def _gemini(r):
    from synth.llm import Ledger

    from ..agent.llm import GeminiAnswerer
    from ..embed import VertexEmbedder

    COST_DIR.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(log_path=COST_DIR / "api_generation_log.jsonl", runs_path=COST_DIR / "api_cost_runs.json")
    emb = r.embedder_name()
    embedder = HashEmbedder() if emb == "hash" else VertexEmbedder(ledger, model=emb)
    return GeminiAnswerer(ledger), embedder, ledger


def _response(s: dict, answerer: str, cost, features: dict, ms: int, opened: list) -> dict:
    """The answer plus the text of every source it cites. Sources come only from what the
    access-filtered read released for this request (state evidence and tickets)."""
    a = s["answer"]
    cited: list[str] = []
    for sec in ("features", "blockers", "stale_tickets"):
        for item in a.get(sec, []):
            cited += item.get("citations") or []
    cited += [x.get("citation") for x in a.get("dates", [])]
    cited += [c.get("citation") for x in a.get("contradictions", []) for c in x.get("claims", [])]
    ev = s.get("evidence") or {}
    tickets = {f"jira:{t['key']}": t for t in s.get("tickets") or []}
    sources = {}
    for i in dict.fromkeys(c for c in cited if c):
        if i in ev:
            e = ev[i]
            sources[i] = {"source": e.source, "at": e.at, "title": e.title,
                          "text": e.text if len(e.text) <= SNIPPET else e.text[:SNIPPET] + "…"}
        elif i in tickets:
            t = tickets[i]
            sources[i] = {"source": "jira", "at": t.get("created"), "title": f"{t['key']}: {t['summary']}",
                          "text": f"Status {t['status']} · assignee {t['assignee']} · due {t['duedate']}"}
    return {"refused": bool(s.get("refused")), "answer": a, "sources": sources,
            "features_in_scope": [{"id": f, "name": features[f]["name"]} for f in s.get("wanted", []) if f in features],
            "verify": s.get("verify", {}), "audit": {**(s.get("audit") or {}), "scopes_read": len(opened)},
            "answerer": answerer, "cost": cost, "ms": ms, "as_of": s.get("as_of")}


