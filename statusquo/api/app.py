"""StatusQuo HTTP API, and the web app (static files in statusquo/web/).

    GET  /api/health    database reachable, which embedder the vectors came from
    GET  /api/config    what the sign-in page needs (Firebase settings; the demo people)
    GET  /api/engine    what would write the next answer: the local model, Gemini, or the rules
    GET  /api/me        the signed-in person and the features they may see
    POST /api/ask       ask the status agent {question, as_of?, model?}
                        model left out: a model if one can be used, else the rules (engine.py).
                        false: the rules. true: the model or an error, never the rules.

    Meeting-to-tickets (statusquo/tickets):
    GET  /api/meetings                  meetings with a part this person may read
    POST /api/meetings                  upload a transcript {title, date, context, text}
    GET  /api/meetings/{id}             the parts of it this person may read, and its drafts
    POST /api/meetings/{id}/drafts      run the flow {model?}: draft tickets for review
    GET  /api/drafts                    drafts this person may see {meeting_id?, status?}
    POST /api/drafts/{id}/approve       create the ticket in the mock Jira, with edits
    POST /api/drafts/{id}/reject        {note?}
    GET  /api/jira                      mock Jira issues this person may see {origin?}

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
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..agent.graph import StatusAgent
from ..agent.llm import RulesAnswerer
from ..embed import HashEmbedder
from ..store import IndexStore
from ..corpus import Tagger
from ..tickets import upload as up
from ..tickets.extract import TYPES
from ..tickets.graph import TicketFlow
from ..tickets.repo import Conflict, NotFound, TicketRepo
from .auth import AuthError, FirebaseVerifier, Principal, Verifier, demo_users, seed_users
from .engine import Engine, query_embedder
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
    model: bool | None = None    # None: decided by the server on each request (engine.py)

    @field_validator("as_of")
    @classmethod
    def _date(cls, v):
        if v is not None:
            date.fromisoformat(v)
        return v


class UploadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=3, max_length=120)
    date: str
    context: str | None = Field(default=None, max_length=40)
    text: str = Field(min_length=10, max_length=up.MAX_CHARS)

    @field_validator("date")
    @classmethod
    def _date(cls, v):
        date.fromisoformat(v)
        return v


class RunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: bool | None = None    # as in AskIn


class ApproveIn(BaseModel):
    """The reviewer's edits. Anything left out keeps the draft's value."""
    model_config = ConfigDict(extra="forbid")
    summary: str | None = Field(default=None, min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=4000)
    issuetype: str | None = None
    feature: str | None = None
    assignee: str | None = None
    estimate_days: float | None = Field(default=None, gt=0, le=60)
    due_date: str | None = None
    note: str | None = Field(default=None, max_length=500)

    @field_validator("issuetype")
    @classmethod
    def _type(cls, v):
        if v is not None and v not in TYPES:
            raise ValueError(f"issuetype must be one of {TYPES}")
        return v

    @field_validator("due_date")
    @classmethod
    def _due(cls, v):
        if v:
            date.fromisoformat(v)
        return v or None


class RejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=500)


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
               retriever_factory=None, gemini_factory=None, extractor_factory=None, engine_probe=None) -> FastAPI:
    """verifier and the factories and engine_probe are for tests; production builds them
    from settings."""
    settings = settings or ApiSettings()
    settings.check()
    if not log.handlers and not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s %(message)s")
    world = IndexStore().world
    people = {p["id"]: p for p in world["people"]}
    features = {f["id"]: f for f in world["features"]}
    connected = {i for i, f in features.items() if f.get("connected")}
    state: dict = {}

    def as_of_max() -> str:
        """Connected repositories are asked about as of today; the synthetic data ends earlier."""
        return datetime.now(timezone.utc).date().isoformat() if connected else settings.as_of_default

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if retriever_factory is None:
            from ..db_retrieval import DbRetriever
            factory = DbRetriever
        else:
            factory = retriever_factory
        state["pool"] = RetrieverPool(settings.pool_size, factory)
        state["spend"] = Spend(settings.max_cost_usd)
        state["engine"] = Engine(settings.allow_model, state["spend"].ok, probe=engine_probe)
        log.info("answers: %s", state["engine"].status())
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
               "as_of": {"default": settings.as_of_default, "min": settings.as_of_min, "max": as_of_max()},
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
        assignable = {f: [{"id": q["id"], "name": q["name"]} for q in world["people"]
                          if f in world["access"].get(q["id"], []) and q["role"] != "director"] for f in fs}
        return {"person": p["id"], "name": p["name"], "role": p["role"], "team": p.get("team"),
                "email": who.email, "features": [{"id": f, "name": features[f]["name"], "connected": f in connected} for f in fs],
                "assignable": assignable}

    @app.get("/api/engine")
    def engine(who: Who):
        return state["engine"].status().public()

    def pick(model: bool | None, what: str) -> tuple[bool, str | None]:
        """(use the model?, why not when one is configured). model=True keeps the strict rules:
        the caller asked for the model, so it gets the model or an error."""
        if model:
            if not settings.allow_model:
                raise HTTPException(403, f"Model {what} is turned off on this server (STATUSQUO_ALLOW_MODEL=0)")
            if not state["spend"].ok():
                raise HTTPException(429, f"this server's model budget (${settings.max_cost_usd:.2f}) is used up")
            return True, None
        if model is False:
            return False, None
        s = state["engine"].status()
        return s.active != "rules", s.reason

    def charge(ledger, extra: dict) -> dict | None:
        """Log what a request's model calls cost and count it against the budget. Also for calls
        that failed: they were paid for."""
        if ledger is None or not ledger.calls:
            return None
        summ = ledger.close(extra)
        state["spend"].add(summ["cost_usd"])
        return {"usd": summ["cost_usd"], "input_tokens": summ["input_tokens"],
                "output_tokens": summ["output_tokens"], "thinking_tokens": summ["thinking_tokens"]}

    def model_or_rules(picked: tuple[bool, str | None], strict: bool, extra: dict, with_model, with_rules):
        """Run one request on the engine that can answer it. with_model gets a list to put its
        ledger in, so its cost is counted even if it fails. Returns (result, fallback, cost)."""
        use, fallback = picked
        if not use:
            return with_rules(), fallback, None
        ledgers: list = []
        try:
            res = with_model(ledgers)
        except Exception:
            cost = charge(ledgers[0] if ledgers else None, {**extra, "failed": True})
            if strict:
                raise
            log.exception("the model failed on %s; using the rules instead", extra["command"])
            return with_rules(), state["engine"].failed(), cost
        return res, None, charge(ledgers[0] if ledgers else None, extra)

    @app.post("/api/ask")
    def ask(body: AskIn, who: Who):
        if body.as_of and not settings.as_of_min <= body.as_of <= as_of_max():
            raise HTTPException(422, f"as_of must be between {settings.as_of_min} and {as_of_max()}")
        picked = pick(body.model, "answers")
        t0 = time.time()

        def run(r, answerer, embedder):
            r.store.opened.clear()
            s = StatusAgent(r, answerer, embedder).ask(who.person, body.question, body.as_of,
                                                       settings.as_of_default)   # viewer from the token, never the body
            return s, answerer.name, list(r.store.opened)

        def with_model(ledgers):
            answerer, embedder, ledger = (gemini_factory or _gemini)(r)
            ledgers.append(ledger)
            return run(r, answerer, embedder)

        with state["pool"].get() as r:
            (s, answerer, opened), fallback, cost = model_or_rules(
                picked, bool(body.model), {"command": "api ask", "person": who.person}, with_model,
                lambda: run(r, RulesAnswerer(), HashEmbedder()))
        out = _response(s, answerer, cost, features, int((time.time() - t0) * 1000), opened)
        out["fallback"] = None if out["refused"] else fallback
        log.info("ask person=%s refused=%s db_queries=%s answerer=%s cost=%s ms=%s", who.person, out["refused"],
                 out["audit"].get("db_queries"), answerer, cost and cost["usd"], out["ms"])
        return out

    # -------------------------------------------------------------- meeting-to-tickets
    store = IndexStore()
    ticket_feature = store.manifest["ticket_feature"]
    tagger = Tagger(world, ticket_feature)
    project_of = {f["id"]: next(t["jira_key"] for t in world["teams"] if t["id"] == f["team"]) for f in world["features"]}

    def viewer_of(who: Principal):
        from ..access import Viewer
        p = people[who.person]
        return Viewer(p["id"], p["name"], p["role"], p.get("team"), frozenset(world["access"].get(p["id"], [])))

    def public_draft(d: dict) -> dict:
        return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items() if k != "notes"}

    @app.get("/api/meetings")
    def meetings(who: Who):
        v = viewer_of(who)
        with state["pool"].get() as r:
            return {"meetings": TicketRepo(r.conn).meetings(v)}

    @app.post("/api/meetings")
    def upload(body: UploadIn, who: Who):
        v = viewer_of(who)
        ctx = body.context or None
        if ctx and ctx not in v.features and ctx != v.team:
            raise HTTPException(403, "pick one of your own features or your team as the context")
        try:
            lines = up.parse(body.text)
            seg = up.segment(world, ticket_feature, v, body.title.strip(), f"{body.date}T12:00:00+00:00", ctx, lines)
        except up.UploadError as e:
            raise HTTPException(422, str(e)) from None
        if not seg.kept:
            raise HTTPException(422, "nothing to save: no part of this transcript is about features you can see. "
                                     "Pick a context (one of your features or your team) for talk that names none.")
        with state["pool"].get() as r:
            TicketRepo(r.conn).save_upload(v, seg.meeting_id, body.title.strip(), f"{body.date}T12:00:00+00:00",
                                           ctx, seg.kept, seg.dropped, seg.lines)
        log.info("upload person=%s meeting=%s lines=%s saved=%s dropped=%s", v.id, seg.meeting_id, seg.lines,
                 len(seg.kept), seg.dropped)
        return {"meeting_id": seg.meeting_id, "lines": seg.lines, "saved_segments": len(seg.kept),
                "dropped_segments": seg.dropped, "features": sorted({f for s in seg.kept for f in s["scope"]})}

    @app.get("/api/meetings/{meeting_id}")
    def meeting(meeting_id: str, who: Who):
        v = viewer_of(who)
        with state["pool"].get() as r:
            repo = TicketRepo(r.conn)
            segs = repo.segments(v, meeting_id) if v.features else []
            if not segs:
                raise HTTPException(404, "No part of that meeting is about features you can see.")
            drafts = repo.drafts(v, meeting_id=meeting_id)
        return {"id": meeting_id, "segments": segs, "drafts": [public_draft(d) for d in drafts]}

    @app.post("/api/meetings/{meeting_id}/drafts")
    def run_flow(meeting_id: str, body: RunIn, who: Who):
        picked = pick(body.model, "drafting")

        def run(r, extractor, ledger=None):
            return TicketFlow(TicketRepo(r.conn), world, ticket_feature, extractor, ledger=ledger).run(
                who.person, meeting_id)   # the person comes from the token, never the body

        def with_model(ledgers):
            extractor, ledger = (extractor_factory or _extractor)()
            ledgers.append(ledger)
            return run(r, extractor, ledger)

        with state["pool"].get() as r:
            s, fallback, cost = model_or_rules(
                picked, bool(body.model), {"command": "api drafts", "person": who.person, "meeting": meeting_id},
                with_model, lambda: run(r, None))
        if s.get("refused"):
            return JSONResponse({"refused": True, "detail": s["reason"], "audit": s.get("audit")}, status_code=404)
        log.info("drafts person=%s meeting=%s drafts=%s dropped=%s extractor=%s cost=%s", who.person, meeting_id,
                 len(s["drafts"]), len(s["dropped"]), s["run"]["extractor"], cost and cost["usd"])
        return {"refused": False, "run": s["run"], "drafts": [public_draft(d) for d in s["drafts"]],
                "notes": {d["id"]: d["notes"] for d in s["drafts"] if d.get("notes")},
                "dropped": s["dropped"], "missed_blockers": s["missed_blockers"], "audit": s["audit"], "cost": cost,
                "fallback": fallback}

    @app.get("/api/drafts")
    def drafts(who: Who, meeting_id: str | None = None, status: str | None = None):
        v = viewer_of(who)
        with state["pool"].get() as r:
            return {"drafts": [public_draft(d) for d in TicketRepo(r.conn).drafts(v, meeting_id, status)]}

    def finalize_with(v, body: ApproveIn):
        def finalize(d: dict) -> dict:
            pick = lambda k: getattr(body, k) if k in body.model_fields_set else d[k]  # noqa: E731
            f = {k: pick(k) for k in ("summary", "description", "issuetype", "feature", "assignee",
                                      "estimate_days", "due_date")}
            f["description"] = f["description"] or ""
            if f["feature"] not in v.features:
                raise ValueError("you can only file tickets on features you can see")
            if f["feature"] in connected:
                raise ValueError("this is a connected GitHub repository: it has no Jira project to file tickets in")
            if f["assignee"] and f["feature"] not in world["access"].get(f["assignee"], []):
                raise ValueError("the assignee can't see this feature")
            named = tagger.features(f"{f['summary']}\n{f['description']}")
            if not named <= v.features:
                raise ValueError("the ticket text names a feature outside your access")
            f["scope"] = sorted({f["feature"]} | named)
            return f
        return finalize

    def decide(draft_id: str, who: Principal, approve: bool, finalize, note):
        v = viewer_of(who)
        try:
            with state["pool"].get() as r:
                res = TicketRepo(r.conn).decide(v, draft_id, approve, finalize, note, project_of)
        except NotFound:
            raise HTTPException(404, "no such draft") from None
        except Conflict as e:
            raise HTTPException(409, f"this draft was {e}") from None
        except ValueError as e:
            raise HTTPException(422, str(e)) from None
        log.info("decision person=%s draft=%s approve=%s issue=%s", v.id, draft_id, approve,
                 res.get("issue", {}).get("key") if approve else None)
        if approve:
            return {"draft": public_draft(res["draft"]), "issue": public_draft(res["issue"])}
        return {"draft": public_draft(res)}

    @app.post("/api/drafts/{draft_id}/approve")
    def approve(draft_id: str, body: ApproveIn, who: Who):
        return decide(draft_id, who, True, finalize_with(viewer_of(who), body), body.note)

    @app.post("/api/drafts/{draft_id}/reject")
    def reject(draft_id: str, body: RejectIn, who: Who):
        return decide(draft_id, who, False, None, body.note)

    @app.get("/api/jira")
    def jira(who: Who, origin: str | None = None):
        v = viewer_of(who)
        with state["pool"].get() as r:
            return {"issues": [public_draft(i) for i in TicketRepo(r.conn).issues(v, origin=origin)]}

    # -------------------------------------------------------------- web app
    if WEB.exists():
        # no-cache: browsers may keep a copy but must check it (ETag) on every load. Without it
        # they can run last week's app.js against today's API after an upgrade.
        fresh = {"Cache-Control": "no-cache"}

        class FreshStatic(StaticFiles):
            def file_response(self, *args, **kw):
                resp = super().file_response(*args, **kw)
                resp.headers.update(fresh)
                return resp

        app.mount("/static", FreshStatic(directory=WEB), name="static")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(WEB / "index.html", headers=fresh)

    return app


def _gemini(r):
    from synth.llm import Ledger

    from ..agent.llm import make_answerer

    COST_DIR.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(log_path=COST_DIR / "api_generation_log.jsonl", runs_path=COST_DIR / "api_cost_runs.json")
    return make_answerer(ledger), query_embedder(r.embedder_name(), ledger), ledger


def _extractor():
    from synth.llm import Ledger

    from ..tickets.extract import make_extractor

    COST_DIR.mkdir(parents=True, exist_ok=True)
    ledger = Ledger(log_path=COST_DIR / "api_generation_log.jsonl", runs_path=COST_DIR / "api_cost_runs.json")
    return make_extractor(ledger), ledger


def _response(s: dict, answerer: str, cost, features: dict, ms: int, opened: list) -> dict:
    """The answer plus the text of every source it cites. Sources come only from what the
    access-filtered read released for this request (state evidence and tickets)."""
    a = s["answer"]
    cited: list[str] = []
    for sec in ("next_steps", "features", "blockers", "stale_tickets"):
        for item in a.get(sec, []):
            cited += item.get("citations") or []
    cited += [x.get("citation") for x in a.get("dates", [])]
    cited += [c.get("citation") for x in a.get("contradictions", []) for c in x.get("claims", [])]
    for x in (s.get("verify") or {}).get("disagreements", []):
        cited += x["citations"]
    ev = s.get("evidence") or {}
    tickets = {f"jira:{t['key']}": t for t in s.get("tickets") or []}
    links = {i["id"]: i["url"] for g in (s.get("github") or {}).values() for i in g["items"]}
    sources = {}
    for i in dict.fromkeys(c for c in cited if c):
        if i in ev:
            e = ev[i]
            sources[i] = {"source": e.source, "at": e.at, "title": e.title,
                          "text": e.text if len(e.text) <= SNIPPET else e.text[:SNIPPET] + "…"}
            if i in links:
                sources[i]["url"] = links[i]
        elif i in tickets:
            t = tickets[i]
            sources[i] = {"source": "jira", "at": t.get("created"), "title": f"{t['key']}: {t['summary']}",
                          "text": f"Status {t['status']} · assignee {t['assignee']} · due {t['duedate']}"}
    return {"refused": bool(s.get("refused")), "notice": s.get("notice"), "answer": a, "sources": sources,
            "features_in_scope": [{"id": f, "name": features[f]["name"]} for f in s.get("wanted", []) if f in features],
            # Connected repositories: exact facts, straight from the check, whoever wrote the answer.
            "github": (s.get("checks") or {}).get("github", []),
            "verify": s.get("verify", {}), "audit": {**(s.get("audit") or {}), "scopes_read": len(opened)},
            "answerer": answerer, "cost": cost, "ms": ms, "as_of": s.get("as_of")}
