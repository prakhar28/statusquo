# Running StatusQuo

- [The app](#the-app)
- [Choosing the AI](#choosing-the-ai)
- [The real Jira](#the-real-jira)
- [The real Slack](#the-real-slack)
- [Adding another tool](#adding-another-tool)
- [The real GitHub repository](#the-real-github-repository)
- [Without Docker](#without-docker)
- [Commands](#commands)
- [Tests](#tests)
- [Making the sample data again](#making-the-sample-data-again)

How the parts fit together is in [ARCHITECTURE.md](ARCHITECTURE.md).

## The app

You need Docker. No accounts or keys.

```bash
docker compose up -d --build
open http://localhost:8000
```

The first start builds the image and loads the sample company. Pick anyone under **Sign in as**. The 20 sample users exist only on your machine (`<id>@kestrel.test`, password `kestrel-demo`). The API's own documentation is at http://localhost:8000/api/docs.

| To do this | How |
|---|---|
| Stop it, keeping the data | `docker compose down` |
| See what a part is doing | `docker compose logs -f api` |
| See what is real and when it was last read | Open the **Connections** tab |
| Turn AI off completely | `STATUSQUO_ALLOW_MODEL=0 docker compose up -d` |

## Choosing the AI

| Setup | What writes the answer | When that isn't available |
|---|---|---|
| `docker compose up -d` | The model LM Studio is serving on this machine, free | The rules, with no AI. Never Gemini |
| plus `docker-compose.gemini.yml` | Gemini, costs money | The rules: no credentials, an error, or `API_MAX_COST_USD` used up |

Status, blocker, date and "what first?" questions never need a model. For the rest, the server checks on every request, so LM Studio can be started or stopped at any time. An answer that had to do without the model says so and why. If the model fails partway, the rules answer the same question. Every model call's tokens and cost are logged in `var/`.

### A local model (free)

Any OpenAI-compatible server works. With [LM Studio](https://lmstudio.ai):

1. Load a chat model with **Context Length 32768** or more (a status question's prompt is about 14k-19k tokens) and the embedding model `text-embedding-nomic-embed-text-v1.5`.
2. Start the server (Developer tab, port 1234), then `docker compose up -d --build`.

The local model's vectors are committed, so there is nothing to generate. `LOCAL_LLM_MODEL` picks a model by id (default: the first chat model the server has loaded).

### Gemini (costs money)

```bash
gcloud auth application-default login
docker compose -f docker-compose.yml -f docker-compose.gemini.yml up -d
```

The file names the Google Cloud project `statusquo-518219`; change `GOOGLE_CLOUD_PROJECT` in it to use your own. The page says "Gemini" beside the Ask button when it is in use. The API stops calling Gemini after spending $1.00 since it started (`API_MAX_COST_USD`). Run plain `docker compose up -d` to go back.

## The real Jira

By default tickets are the synthetic ones and approvals go to a mock Jira in Postgres. With `docker-compose.jira.yml`, both use your Jira Cloud site instead. It needs nothing beyond Jira's Free plan.

- **Reading:** a `jira-sync` worker reads what changed every minute, and everything once an hour, into schema `jira`. Every ticket gets access tags like any other source: the features in its labels plus any its text names, and with neither, all of its team's features. Jira is never called while someone waits. If the copy is more than 15 minutes old, the answer says so.
- **Creating:** approving a draft saves the approval and the order to create the ticket in one transaction. The worker creates it, usually within seconds, links the ticket it blocks, and the page shows the key. If Jira is down it keeps trying. If Jira refuses, the reviewer sees Jira's reason and a **Try again** button. A lost connection never makes two tickets: each one carries a label with its draft's id, and the worker looks for it before trying again.
- **Credentials:** only the worker gets the token, never the API or the browser. The site address and token stay out of the repository.

Set it up once, with a new, empty site (`STATUSQUO_JIRA_SITE=https://your-name.atlassian.net` in `config/.env`):

| Token | Made where | Scopes | Used for |
|---|---|---|---|
| The app's, on a service account whose only role is Jira **User** | admin.atlassian.com, Directory, Service accounts | `read:jira-work`, `write:jira-work` | the worker |
| Your own, as the site's administrator, set to expire the next day | id.atlassian.com, Security, API tokens, with scopes | those two plus `read:jira-user`, `manage:jira-project`, `manage:jira-configuration` | `jira fill`, once; then revoke it |

```bash
python -m statusquo jira login --setup     # your own token, at a hidden prompt
python -m statusquo jira fill              # says what it would create
python -m statusquo jira fill --apply      # 3 projects, 4 fields, 59 tickets of the fictional company; prints a line for config/.env
python -m statusquo jira login             # the service account's token
python -m statusquo jira check             # can it do its job, and no more?
docker compose -p statusquo -f docker-compose.yml -f docker-compose.jira.yml up -d --build   # -p: the same database from any folder
```

The sample work's dates move to the present: `jira fill` moves the tickets by whole weeks, so the story's last Friday is the latest one, and prints `STATUSQUO_STORY_SHIFT_DAYS=...`. With that line in `config/.env`, the database loader moves the meetings, Slack, GitHub, Figma and calendar by the same amount, including dates in what people say ("November thirteenth"). `jira check` compares the two. Jira stamps everything with the time of loading, so when a ticket was really created and last worked on are in two fields, `Original created` and `Original last activity`. A team importing its own old tickets can use the same fields.

Without the real Jira nothing moves, and the scoring commands refuse to run on moved data.

Known limits: the fictional company stops working on its last day, so the longer ago the site was filled, the more tickets look idle. Vectors are still those of the original sentences, so a search for a new date by its wording is slightly weaker. Everyone with an account on the Jira site can see every ticket there: StatusQuo's access rules apply in StatusQuo.

How approvals reach Jira is drawn in [ARCHITECTURE.md](ARCHITECTURE.md#7-creating-a-ticket-in-the-real-jira). To go back to the mock Jira: `docker compose -p statusquo up -d --build --remove-orphans`.

## The real Slack

With `docker-compose.slack.yml` next to the Jira one, Slack threads come from your workspace instead of the sample data. Slack's free plan is enough.

- **What is read:** only public channels listed in `config/connectors.json` that you also added the app to. Never private channels or direct messages: the app has no permission for them. Channels shared with another company are skipped.
- **Who sees it:** the settings say what each channel is about. A thread gets that feature's access tag, plus the tags of any other feature it names, and a person needs all of them.
- **When:** a `slack-sync` worker reads the last 14 days every minute, and everything once an hour. With the live connection (below), Slack also says when something is posted, and the worker reads it within seconds. New replies, edits and deletions follow. Slack is never called while someone waits. Every answer shows when Slack was last read, and says so clearly if that is more than 15 minutes ago.
- **Search by meaning:** new messages get vectors from the same model as the rest of the database. If that model is off, they wait for it, and answers still use them.

Set it up once, with a new, empty workspace, after the real Jira:

1. On api.slack.com/apps, choose **Create New App**, **From a manifest**, and paste `config/slack/reading-app.json`. Install it. Do the same with `config/slack/setup-app.json`.
2. Copy each app's **Bot User OAuth Token** from its OAuth & Permissions page into the hidden prompt:

```bash
python -m statusquo slack login            # the reading app's token
python -m statusquo slack login --setup    # the setup app's token
python -m statusquo slack fill             # says what it would create
python -m statusquo slack fill --apply     # 11 channels, 147 messages of the fictional company; prints a line for config/.env
python -m statusquo slack check            # can it do its job, and no more?
docker compose -p statusquo -f docker-compose.yml -f docker-compose.jira.yml -f docker-compose.slack.yml up -d --build
```

3. Delete the setup app. The running app never needs it.
4. For the live connection, open the reading app's **Basic Information** page, then **App-Level Tokens**, and generate a token with the scope `connections:write`. Then run `python -m statusquo slack login --live`, paste it, and restart the worker. An app made before Dec 30, 2026 first needs the current `config/slack/reading-app.json` pasted into its **App Manifest** page.

With Gemini on as well, add `-f docker-compose.gemini.yml` before the Slack file and `-f docker-compose.slack-gemini.yml` at the end, so that new messages get Gemini vectors like the rest.

Slack stamps every message with the time it was posted, so the sample messages carry their story date and author in hidden metadata. That is believed only from the setup app's bot, so no other app can pose as a colleague or change a date.

Known limits: Slack's free plan hides messages after 90 days and deletes them after a year. Everyone in the workspace can read its public channels: StatusQuo's access rules apply in StatusQuo.

To go back to the sample Slack, start without the Slack file and add `--remove-orphans`.

## Adding another tool

GitHub, Jira and Slack share one layer, `statusquo/connectors/`. It owns what has to be right for every tool: access tags with row-level security, retries and rate limits, keeping the last good copy, noticing deletions, vectors, the "last read" notice and the **Connections** page. A new tool is a folder with a client, a `Source` that turns its items into evidence, and a few lines of settings. The steps are at the top of `statusquo/connectors/__init__.py`.

## The real GitHub repository

StatusQuo also reads one real repository: this one. `docker compose up -d --build` starts a `github-sync` service that copies its pull requests, reviews, commits and issues into Postgres every 30 minutes. Sign in as **Elena Ruiz** and ask "What's happening in the StatusQuo repo?": you get the open pull requests and how long they've waited, what merged in the last 7 days, and a link to each on GitHub. Sign out, sign in as **Omar Haddad**, and the same question is refused with zero database queries.

```bash
python -m statusquo github sync                                                # one sync (no token needed for a public repo)
STATUSQUO_GITHUB=1 python -m statusquo agent --as elena "What's the status of the StatusQuo repo?"
```

- **Read-only:** the client sends only GET requests, and only to the commit, pull request, review and issue paths of the repositories in `config/connectors.json`.
- **Same permission rule:** each repository is one feature. Directors and the owning team's EM, PM and engineers can see it. An item that also names a Kestrel feature needs access to that feature too. GitHub is never called while someone waits; a question reads the last sync, under row-level security.
- **No verdict:** a repository has no Jira tickets or due date here, so StatusQuo reports what GitHub shows and says it can't judge on track or late.

## Without Docker

Python 3.12. The database and the sign-in emulator still run in Docker.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config/.env.example config/.env          # settings, each explained in the file
docker compose up -d db auth
python -m statusquo db load --if-needed
python -m statusquo serve
```

With a local model, also set `EMBED_MODEL=text-embedding-nomic-embed-text-v1.5` in `config/.env` before `db load`. The example file names Gemini's vectors, and a local model can't search those, so answers would go without the search by meaning.

## Commands

All of these check access the same way the web app does. Without `--model` they are free.

```bash
python -m statusquo agent --as elena "Give me a status check on Mobile approvals"
python -m statusquo agent --as omar  "Is usage-based billing on track?"               # refused
python -m statusquo agent --as elena "What's blocking the Mobile team?" --model       # the configured model
python -m statusquo tickets --as omar M-standup-mobile-d06                            # draft tickets from a meeting

python -m statusquo ask --as zoe "Status of Mobile approvals?" --max 10               # the evidence only
python -m statusquo ask --as mateo "Status of usage-based billing?" --context         # as text for a prompt
```

After the sample data changes:

```bash
python -m statusquo index                   # tag every item with the features it is about
python -m statusquo embed --dry-run         # how many vectors are missing, and the cost
python -m statusquo embed                   # make only those
python -m statusquo db load                 # load Postgres again
```

To turn your own meeting into tickets, use **Upload transcript** in the web app. It takes plain text, JSON or Word (.docx), and a Google Meet transcript works as downloaded.

The scoring commands are in [MEASUREMENTS.md](MEASUREMENTS.md#run-them-yourself).

## Tests

Use a separate database: the tests delete drafts, uploads and approved tickets.

```bash
docker compose up -d db auth
docker compose exec db createdb -U statusquo statusquo_test
docker compose exec db psql -U statusquo statusquo_test -c 'CREATE EXTENSION vector'
export DATABASE_URL=postgresql://statusquo:statusquo@localhost:5432/statusquo_test
export APP_DATABASE_URL=postgresql://statusquo_app:statusquo_app@localhost:5432/statusquo_test
python -m statusquo db load
pytest -q
```

Tests that need the database or the sign-in emulator are skipped without them. No test calls a paid model. GitHub runs everything on each pull request, treats a skipped test as a failure, and starts the whole app with Docker.

## Making the sample data again

You don't need this to run the app: the data is committed. How it is designed is in [ARCHITECTURE.md](ARCHITECTURE.md#10-where-the-sample-data-comes-from).

```bash
python -m synth build              # people, story, tickets, code activity, calendar, test questions (free, same result every time)
```

The meetings, Slack threads and Figma comments are written by Gemini, which costs money:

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

A run stops before it would spend more than `MAX_COST_USD` (default $6). Items that fail validation after 3 attempts are saved with `"passed": false`, and the next `text` run retries only those.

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
