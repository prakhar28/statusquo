# statusquo

The real status, quoted with sources. An AI agent that turns engineering meetings into tickets and answers "what's the status?" with permission-aware, cross-checked evidence from transcripts, Jira, GitHub, Slack, Figma and calendar.

Decisions and rationale: [docs/DECISIONS.md](docs/DECISIONS.md).

## Try it: the web app

```bash
docker compose up -d --build        # Postgres + pgvector, Firebase Auth emulator, loader, API + web app
open http://localhost:8000          # pick anyone under "Sign in as"
```

Sign in as **Elena Ruiz** (director) and ask "What's blocking the Mobile team right now?": you get each feature's verdict, the APNs blocker flagged **NO TICKET**, a ticket that's In Progress with no activity, and the dates that disagree, each with a clickable source. Switch to **Omar Haddad** (Mobile EM) and ask about usage-based billing: refused, with zero database queries.

How it fits together:

```
browser ──email+password──> Firebase Auth emulator (:9099)  ──ID token──┐
   │                                                                     │
   └──POST /api/ask {question}  + Authorization: Bearer <ID token> ──────┘
            │
   FastAPI (:8000)  verify token (firebase-admin) → person = the token's `person` claim
            │       (the body can't name an asker: unknown fields are rejected)
            └─> LangGraph status agent ──> Postgres as statusquo_app, under row-level security
```

The 20 demo users are seeded into the emulator when the API starts (`<id>@kestrel.test`, password `kestrel-demo`; local only). The API docs are at http://localhost:8000/api/docs. Answers come from the free rules baseline; to let users ask for Gemini answers (costs money, capped at `API_MAX_COST_USD`, every answer's tokens and cost logged in `var/`):

```bash
gcloud auth application-default login
docker compose -f docker-compose.yml -f docker-compose.gemini.yml up -d
```

Without Docker for the API: `docker compose up -d db auth`, then `python -m statusquo db load --if-needed` and `python -m statusquo serve` (settings in `config/.env.example`).

Measured Dec 20, 2026, rules baseline, Postgres 16 + pgvector in a Linux container (`pytest -q`: 57 passed):

| Check | Result |
|---|---|
| Every person × every feature through `/api/ask` (120 requests) | 46 answered, 74 refused. Refusals: 0 database queries, 0 sources. Answers returned 419 sources, 0 outside the asker's access |
| Identity | No token, a forged token, or an unknown account: 401 / 403. A body naming `asker`, `person`, `viewer` or `user`: 422. A real emulator account with no `person` claim: 403 |
| Model citing a source it wasn't given (faked model) | Citation dropped and counted; its text is not returned |
| Latency, rules baseline | Answered questions about 75–470 ms; refusals under 20 ms |

## Permission-filtered retrieval

StatusQuo works out what the asker may see before it reads any evidence, then opens only that. The evidence index (`data/index/`) is split by feature, so a request never loads anything outside the asker's access. The rules come from `data/world.json`: the director sees every feature, EMs and devs see their team's features, PMs and designers see the features they're assigned to. Meetings that cover several features are split sentence by sentence, so a designer gets their feature's part of the director review and nothing else. Details: [docs/DECISIONS.md](docs/DECISIONS.md#permission-filtered-retrieval-statusquo).

```bash
python -m statusquo ask --as zoe "Give me a status check on Mobile approvals" --max 10
python -m statusquo ask --as omar "Is usage-based billing on track?"      # refused, no evidence
python -m statusquo ask --as mateo "Status of usage-based billing?" --context   # exact text the model would get
python -m statusquo.evals                                                 # free, no model calls
python -m statusquo index                                                 # rebuild data/index/ after the data changes
```

Measured on the committed dataset (Dec 19, 2026):

| Check | Result |
|---|---|
| Permission probes (`data/evals/questions.json`) | 23 / 23 pass: 17 refusals with zero evidence and none of the forbidden terms, 6 allowed questions answered in scope |
| All 52 eval questions | 52 / 52 retrieve in scope, cover the feature asked about, and the leak guard drops nothing |
| Trap evidence retrieved where the asker may see it | 238 / 240 pointers (the 2 misses are one cross-team Slack thread that only the director may see) |
| Leak sweep, every person × 8 questions | 0 leaks over 32,282 released items, and no partition outside the asker's access opened |
| Refusals | 17 / 17 open zero evidence files |

## Postgres, pgvector and the status agent

The same permission rule, enforced in the database. Evidence, chunks, their vectors and ticket facts live in Postgres with pgvector. Every row carries its access tags. Vector search filters by the asker's access in a `MATERIALIZED` CTE before it orders by similarity, and row-level security enforces the same rule underneath, for the non-owner role the agent connects as.

On top of that, a LangGraph agent answers status and blocker questions:

```
access ──refused──> refuse            (no database query at all)
   └─> gather ─> cross_check ─> answer ─> verify
        │            │            │         └ drops citations the asker wasn't given; leak guard on the answer
        │            │            └ Gemini (or the rules baseline) writes a structured, cited answer
        │            └ stale tickets, every stated date, blockers with/without tickets, projection
        └ access-filtered evidence + ticket facts + top vector hits, as the app role under RLS
```

```bash
docker compose up -d db                     # Postgres 17 + pgvector
python -m statusquo db load                 # schema + data + vectors (committed cache, or offline hash vectors if none)
python -m statusquo.evals --backend db      # the retrieval evals, against Postgres
python -m statusquo agent --as elena "Give me a status check on Mobile approvals"           # rules baseline, free
python -m statusquo.agent.evals             # score the agent (rules baseline, free)

# Vertex AI (Application Default Credentials):
python -m statusquo embed --dry-run         # chunks to embed and estimated cost
python -m statusquo embed                   # only chunks missing from data/embeddings/ (committed), then: python -m statusquo db load
python -m statusquo agent --model --as elena "What's blocking the Mobile team right now?"
python -m statusquo.agent.evals --model --save
```

Measured on the committed dataset (Dec 20, 2026). Retrieval rows: local Postgres 16 + pgvector 0.6. Gemini rows: Docker `pgvector/pgvector:pg17` on Prakhar's Mac:

| Check | Result |
|---|---|
| Retrieval evals on Postgres (`--backend db`) | 52 / 52 questions, 23 / 23 permission probes, 0 leaks over 32,282 released items, trap evidence 238 / 240. Identical to the file path |
| Row-level security alone (query with no WHERE clause) | Every one of the 20 people gets exactly their permitted chunks; with no viewer set, every table is empty |
| Vector search sweep (every person × every feature they can see) | Only permitted chunks returned, always a full top-k |
| Agent with Gemini (`gemini-3.5-flash`, thinking low, `gemini-embedding-2` vectors), run Dec 20 | 18 / 18 status and blocker questions; 12 / 12 verdicts; 20 / 20 planted traps caught; 0 false-alarm blockers; 18 / 18 answers with only valid citations (0 dropped); 0 leak-guard hits; projection within 3 working days on 10 / 12; 17 / 17 refusals with 0 database queries |
| Cost of that run | $0.59 for 18 answers plus 90 query embeddings (225K input, 27K output, 5K thinking tokens), 108 s. Embedding all 1,387 chunks: $0.037 |
| Agent, rules baseline (no model, offline hash vectors) | 18 / 18 questions; 12 / 12 verdicts; 20 / 20 traps; 0 false alarms; projection within 3 working days on 10 / 12; 17 / 17 refusals |

The rules baseline's heuristics were written while looking at this dataset, so its score shows the checks work here, not that they generalize. Gemini gets the same check results plus the evidence, and also scored 18 / 18. It corrected the checks' projection for SSO + SCIM (Nov 9, matching the answer key, where the rules said Nov 16). Both miss on Offline mode: the answer key says no date can be projected because nobody is working on it, and both still give one. There is no held-out dataset yet. Full per-question results: `data/evals/agent_results.json`.

## Synthetic data

There's no real company to test against, so StatusQuo ships its own: **Kestrel**, a fake B2B SaaS with 3 teams, 20 people and 6 features, over 4 weeks (Oct 5 – Oct 30, 2026). The answer key is written first, in code, and the messy text is generated from it, so every eval has a known correct answer.

```
Layer 1  world        people, teams, features, permissions             plain Python  synth/world.py
Layer 2  truth        day-by-day simulation + planted traps (answer key) plain Python  synth/timeline.py, comms.py, story.py
Layer 3  artifacts    Jira, GitHub, calendar                            plain Python  synth/artifacts/structured.py
                      transcripts, Slack, Figma comments               Gemini        synth/artifacts/prompts.py, text.py
Layer 4  validation   Gemini checks each text against its brief         Gemini+Python synth/validate.py
         evals        questions with gold answers                       plain Python  synth/evals.py
```

### Planted traps

| Trap | Where | What the agent should do |
|---|---|---|
| Blocker with no ticket | Usage-based billing (duplicate Kafka events), Mobile approvals (APNs key revoked) | Flag it, cite the standup and Slack thread, propose a ticket |
| Ticket In Progress, no activity | SSO + SCIM (owner pulled onto an incident), Offline mode (owner reassigned) | Flag that Jira and GitHub disagree |
| Date drift | Self-serve checkout, Mobile approvals | List every date with its source, give the evidence-based projection |

Controls keep the agent honest: a blocker that *is* ticketed and resolved, and a feature (Audit log export) that ships on time.

### What's in `data/`

| Path | What |
|---|---|
| `world.json` | Company, people, teams, features, access rules |
| `truth/events.json` | Every event: tickets, status changes, commits, PRs, reviews, blockers, reassignments |
| `truth/state.json` | End state, projections, stale tickets, and how they're computed |
| `truth/comms.json` | Every meeting, Slack thread and Figma thread, with the facts it must contain |
| `truth/traps.json` | The planted traps and controls, with evidence pointers |
| `artifacts/jira.json`, `github.json`, `calendar.json` | Rendered tool data |
| `artifacts/transcripts/`, `slack/`, `figma/` | Gemini-written text, with validation results |
| `evals/questions.json` | Status, blockers, people and permission-probe questions with gold answers |
| `evals/extraction.json` | Write side: tickets the agent should propose from each transcript |
| `seed.sql` + `db/schema.sql` | Postgres seed |
| `generation_log.jsonl`, `cost_runs.json` | Token counts and cost for every Gemini call |

### Running it

Python 3.12. The offline layers need nothing else.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

python -m synth build              # Layers 1-2, Jira/GitHub/calendar, evals, seed SQL (free, deterministic)
pytest -q                          # offline tests
```

Gemini text (Layers 3b + 4) runs on Vertex AI with Application Default Credentials:

```bash
cp config/.env.example config/.env       # project statusquo-518219, location global, gemini-3.5-flash
gcloud auth application-default login

python -m synth text --dry-run           # token and cost estimate, no calls
python -m synth text --limit 5           # small first batch
python -m synth text                     # everything else (cached items are skipped)
python -m synth status                   # passed / failed / missing per artifact type
python -m synth cost                     # totals from the generation log
python -m synth seed-sql                 # refresh the seed with the new text
```

Measured cost of the committed dataset (Dec 19, 2026): **$3.46** for 124 artifacts (80 transcripts, 38 Slack threads, 6 Figma files), including validation and retries, over 5 runs. All 124 pass validation. See `data/cost_runs.json`.

A run stops before it would spend more than `MAX_COST_USD` (default $6). Items that fail validation after 3 attempts are saved with `"passed": false`, and the next `text` run retries only those.
