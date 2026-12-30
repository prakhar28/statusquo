# StatusQuo

**The real status, quoted with sources.**

A project board shows what people typed. StatusQuo checks it against what happened: it compares tickets with meetings, code, Slack, Figma and calendar, answers "what's the status?" with a link to every source, and says where the sources disagree. It also turns meeting transcripts into tickets, which a person approves before they are created.

![A director asks about Mobile approvals. StatusQuo says it is off track, finds a blocker that has no ticket, and shows two people giving different dates](docs/images/status-answer.png)

*The sample company in the screenshots is made up. This answer was written without AI, by the built-in rules.*

## What it does

- **Answers status questions** for a director, a manager or an engineer, including "what should I work on first?".
- **Finds what the board hides:** blockers nobody filed, tickets marked In Progress with no activity, and dates that don't match.
- **Respects access.** It works out what you may see before it reads anything, and the AI only receives that. Being in a meeting doesn't give access to what was said about other teams' work.
- **Checks the AI.** Code works out the verdict, blockers and dates by itself. If the AI's answer differs, you see a warning.
- **Drafts tickets from meetings**, each with the line it came from. Nothing is created until somebody approves it.
- **Connects to real Jira, Slack and GitHub**, or runs entirely on sample data.

## How it works

```mermaid
%%{init: {"flowchart": {"rankSpacing": 26, "nodeSpacing": 26}}}%%
flowchart LR
    access["1. Check<br/>what you<br/>may see"] --> read["2. Read<br/>only that"]
    read --> check["3. Code<br/>compares<br/>the sources"]
    check --> ai["4. Code or AI<br/>writes the<br/>answer"]
    ai --> verify["5. Code<br/>checks the<br/>answer"]
    access -->|no access| no["Refuse,<br/>read nothing"]
```

FastAPI, LangGraph, Postgres with pgvector, and Firebase Auth's local emulator, all in Docker Compose. Built-in rules answer status, blocker and date questions. Anything else goes to AI, a free local model or Gemini.

**[How StatusQuo works](docs/ARCHITECTURE.md)** explains each part with diagrams.

## Try it

You need Docker. No accounts, keys or AI model.

```bash
git clone https://github.com/prakhar28/statusquo && cd statusquo
docker compose up -d --build
open http://localhost:8000
```

| Sign in as | Do this | What you see |
|---|---|---|
| **Elena Ruiz**, director | Ask "Give me a status check on Mobile approvals" | Off track, a blocker with no ticket, and dates that disagree |
| **Omar Haddad**, Mobile manager | Ask "Is usage-based billing on track?" | A refusal, with nothing read from the database |
| **Omar Haddad** | Open **Meetings to tickets**, pick the Oct 12 standup, press **Draft tickets** | A ticket for the blocker nobody filed, ready to approve |

To add a local model, Gemini, or your own Jira and Slack, or to run it without Docker, see [Running StatusQuo](docs/RUNNING.md).

## Measured results

| Check | Result | When |
|---|---|---|
| Status and blocker questions, no AI | 18 / 18 | Dec 30, 2026 |
| Questions that must be refused | 17 / 17, with 0 database queries | Dec 30, 2026 |
| Text shown to someone who may not see it | 0 of 32,282 released items | Dec 30, 2026 |
| Status and blocker questions, Gemini 3.5 Flash | 51 / 54 over three runs | Dec 25, 2026 |
| Expected tickets found in 10 meetings, Gemini 3.5 Flash | 48, 49 and 50 of 50 | Dec 22, 2026 |
| Hostile messages Gemini obeyed | 0 of 6 | Dec 25, 2026 |

The Gemini runs are from before later changes to the prompts. The rules were written while looking at the same sample company they are tested on, so these scores don't show how it would do elsewhere. [All measurements](docs/MEASUREMENTS.md), with costs and limits.

## What isn't built

It runs on one machine with 20 sample users. There is no company sign-in, hosting, backups or monitoring, and Figma and calendar are sample data. The chat answers each question on its own, without follow-ups. The [full list](docs/ARCHITECTURE.md#13-what-isnt-built) is in the architecture page.

## Documentation

| Page | Read it for |
|---|---|
| [How StatusQuo works](docs/ARCHITECTURE.md) | Diagrams of every part, one question followed from start to finish, and where things are in the code |
| [Running StatusQuo](docs/RUNNING.md) | Setup, local model, Gemini, real Jira, Slack and GitHub, commands, tests |
| [Measurements](docs/MEASUREMENTS.md) | Every measured number, with its date |
| [Decisions](docs/DECISIONS.md) | What was chosen and why |
