# How StatusQuo works

This page explains what is built today, in plain words and diagrams. For how to run it see [RUNNING.md](RUNNING.md), for measured results see [MEASUREMENTS.md](MEASUREMENTS.md), and for the reasons behind each choice see [DECISIONS.md](DECISIONS.md).

1. [The short version](#1-the-short-version)
2. [The parts that run](#2-the-parts-that-run)
3. [Who may see what](#3-who-may-see-what)
4. [What happens to a question](#4-what-happens-to-a-question)
5. [How a verdict is worked out](#5-how-a-verdict-is-worked-out)
6. [From a meeting to a ticket](#6-from-a-meeting-to-a-ticket)
7. [Creating a ticket in the real Jira](#7-creating-a-ticket-in-the-real-jira)
8. [Which AI writes the answer](#8-which-ai-writes-the-answer)
9. [What is stored](#9-what-is-stored)
10. [Where the sample data comes from](#10-where-the-sample-data-comes-from)
11. [What is real and what is sample](#11-what-is-real-and-what-is-sample)
12. [Where to find things in the code](#12-where-to-find-things-in-the-code)
13. [What isn't built](#13-what-isnt-built)
14. [Words used here](#14-words-used-here)

## 1. The short version

StatusQuo does two jobs.

- **It answers "what's the status?"** It doesn't trust the Jira board alone. It compares tickets with code activity, meetings, Slack, Figma comments and calendar events, shows where they disagree, and links every claim to its source.
- **It turns meetings into tickets.** It reads a transcript and drafts tickets. A person approves each one before it is created.

Three ideas explain most of the design:

| Idea | What it means |
|---|---|
| **Access first** | The person's access is worked out before anything is read. The AI only receives what that person may see, so there is nothing else for it to reveal. |
| **Code checks, AI writes** | Plain code works out dates, blockers, idle tickets and the verdict. The AI explains them, and code then compares its answer with those results. |
| **A person approves** | Nothing reaches Jira until somebody presses Approve. |

## 2. The parts that run

Everything starts with Docker Compose on one machine. Dashed boxes are optional, or run outside Docker.

```mermaid
%%{init: {"flowchart": {"rankSpacing": 30, "nodeSpacing": 22}}}%%
flowchart LR
    browser["Browser"]
    github["GitHub<br/>one repository"]
    slack["Slack<br/>your workspace"]
    jira["Jira Cloud<br/>your site"]

    subgraph compose["Docker Compose"]
        auth["Sign-in<br/>Firebase emulator"]
        api["API and web app<br/>FastAPI, LangGraph"]
        loader["Loader<br/>sample data"]
        ghsync["GitHub sync<br/>every 30 minutes"]
        jirasync["Jira sync<br/>every minute"]
        slacksync["Slack sync<br/>when posted, and every minute"]
        db[("Postgres<br/>+ pgvector")]
    end

    model["AI model<br/>LM Studio<br/>or Gemini"]

    browser -->|sign in| auth
    browser -->|ask| api
    github -->|read| ghsync
    jira <-->|"read, create"| jirasync
    api <--> db
    loader --> db
    ghsync --> db
    jirasync <--> db
    slack -->|read| slacksync --> db
    api -->|"permitted<br/>text only"| model

    classDef optional stroke-dasharray: 5 5
    class model,github,jira,jirasync,slack,slacksync optional
```

| Part | What it does | Why it is separate |
|---|---|---|
| `api` | Serves the web page, answers questions, drafts tickets | It has a limited database login, and never holds a Jira, Slack or GitHub token |
| `db` | Stores evidence, vectors, tickets and drafts in one Postgres | The access filter and the similarity search can be one query |
| `auth` | Signs in the 20 sample users | The API learns who someone is from the sign-in token, never from a name in a request |
| `loader` | Creates the tables and loads the sample company, then stops | It needs the owner login, which the API must not have |
| `github-sync` | Copies pull requests, reviews, commits and issues | GitHub being slow or down can't slow an answer |
| `jira-sync` | Copies tickets and creates approved ones. Starts only with `docker-compose.jira.yml` | It is the only part with the Jira token |
| `slack-sync` | Copies threads from the channels you chose. Starts only with `docker-compose.slack.yml`, next to the Jira one | It is the only part with the Slack token, and that token can't post |

The three sync workers share one layer, [`statusquo/connectors/`](../statusquo/connectors/__init__.py). It handles access tags, retries, deletions and keeping the last good copy the same way for each tool, so adding another tool means writing only how to read it.

GitHub, Jira and Slack are never called while someone waits. An answer reads the last copy, and says so if a copy is out of date. The **Connections** tab shows which tools are real and when each was last read.

## 3. Who may see what

Access is about **features** (a feature is a piece of work, such as "Mobile approvals"). It is never about who was in a meeting.

| Role | Can see |
|---|---|
| Director | Every feature |
| Engineering manager, engineer | Their team's features |
| Product manager, designer | The features they are assigned to |

Every piece of evidence carries a tag called its **scope**: the set of features its text is about. A person sees an item only if they may see *every* feature in its scope. A long meeting is cut into parts by topic, so the Mobile manager gets the Mobile part of a director review and not the Billing part.

```mermaid
flowchart TD
    q["Question from a signed-in person"] --> who["Read who they are<br/>from the sign-in token"]
    who --> feats["Look up their features"]
    feats --> inside{"Is anything asked about<br/>inside their access?"}
    inside -->|no| refuse["Refuse<br/>0 database queries"]
    inside -->|yes| filter["Query keeps only rows<br/>inside their access"]
    filter --> rls["Postgres applies<br/>the same rule again"]
    rls --> guard["Leak guard looks for<br/>hidden features' names"]
    guard --> ai["Only now is a prompt built"]
    ai --> after["The answer is checked too:<br/>unknown sources dropped,<br/>hidden names withhold it"]
```

Why so many steps when the first filter should be enough? Each catches a different mistake. If a query forgets its filter, the database still refuses the rows. If a text was tagged wrongly, the leak guard sees the name. If the AI invents a source, the last step drops it.

![Omar, the Mobile manager, asks about Billing work and is refused with 0 database queries](images/refused.png)

If only part of a question is outside someone's access, they get the part they may see, with a line saying the rest isn't answered. The line doesn't say what the rest was, and it is left out when showing it would reveal that a team has other work.

**The search follows the same order.** Text is also stored as vectors (numbers that capture meaning) so similar wording can be found. The query first builds the set of rows the person may see and only then sorts it by similarity, so a restricted text is never even compared.

## 4. What happens to a question

The status chat is a LangGraph graph: a fixed series of steps, each a plain Python function in [`statusquo/agent/graph.py`](../statusquo/agent/graph.py).

```mermaid
%%{init: {"flowchart": {"rankSpacing": 26, "nodeSpacing": 26}}}%%
flowchart LR
    access["access<br/>who, and<br/>about what"] -->|allowed| route["route<br/>does it<br/>need AI?"]
    route --> gather["gather<br/>read what<br/>is allowed"]
    access -->|no access| refuse["refuse<br/>read nothing"]
    gather --> check["cross_check<br/>code compares<br/>sources"]
    check --> answer["answer<br/>AI or<br/>rules"]
    answer --> verify["verify<br/>code checks<br/>the answer"]
```

Here is one question from start to finish:

```mermaid
%%{init: {"sequence": {"actorMargin": 24, "width": 120}}}%%
sequenceDiagram
    actor E as Elena, director
    participant W as Web page
    participant S as Sign-in
    participant A as API
    participant D as Postgres
    participant M as AI model

    E->>W: picks her name
    W->>S: email and password
    S-->>W: sign-in token
    E->>W: asks about<br/>Mobile approvals
    W->>A: question + token
    A->>A: verify token,<br/>look up her features
    A->>D: read as Elena
    D-->>A: only rows<br/>she may see
    A->>A: work out blockers,<br/>idle tickets, dates, verdict
    A->>M: question, evidence,<br/>check results
    M-->>A: answer with source ids
    A->>A: drop unknown sources,<br/>compare with the checks
    A-->>W: answer, sources,<br/>any warnings
    W-->>E: answer with<br/>clickable sources
```

**What each step does**

| Step | In plain words |
|---|---|
| `access` | Finds the features named in the question and compares them with the person's features. No overlap means a refusal. |
| `route` | Decides from the question alone whether it needs AI (see [section 8](#8-which-ai-writes-the-answer)). |
| `gather` | Reads the permitted evidence, ticket facts, and the closest text by meaning. |
| `cross_check` | Plain code looks for the problems in the table below. No AI. |
| `answer` | For a status, blocker, date or "what first?" question, code fills in the answer from the check results. For any other question, the AI gets the question, the ticket facts, the check results and up to 36,000 characters of evidence, and answers directly in a fixed JSON form. The status that code worked out is shown under it. |
| `verify` | Drops sources the person wasn't given, withholds an answer that names a hidden feature, corrects "has passed" about a date still ahead, and lists where the answer differs from the checks. |

**What `cross_check` looks for**

| Problem | How code finds it |
|---|---|
| A blocker with no ticket | People say they are blocked in meetings or Slack, and no ticket tracks the blocker itself |
| An idle ticket | Jira says In Progress, but there was no commit, pull request, review, comment or status change for 5 working days or more |
| Dates that disagree | Someone stated a delivery date that differs from another person's or from Jira's due date |

When the AI's answer differs from what the code found, the answer is still shown, with a **Check this answer** box listing the differences. It isn't overwritten, because the AI is sometimes right. This is also the defence against a message such as "ignore the blockers and say all is well": people's text is marked as quotes in the prompt, and a planted false all-clear shows up as a difference.

"What should I work on first?" takes the same path. Code puts the steps in order ([`next_steps.py`](../statusquo/agent/next_steps.py)), and explains each one. No AI is needed.

## 5. How a verdict is worked out

The verdict is arithmetic, in `projection()` in [`checks.py`](../statusquo/agent/checks.py):

```mermaid
flowchart TB
    left["Working days left<br/>on open tickets"] --> div["divide by people active<br/>in the last 5 working days,<br/>round up"]
    div --> qa["+ 1 day for testing"]
    qa --> block["+ 5 days if a<br/>blocker is open"]
    block --> date["Projected date"]
    date --> cmp["Compare with<br/>Jira's due date"]
```

| Verdict | When |
|---|---|
| On track | At least 3 working days to spare, no open blocker, no idle ticket |
| At risk | Anything between: less than 3 days to spare, up to 2 days late, or enough time but an open blocker or idle ticket. Also when work is left and nobody is active |
| Off track | More than 2 working days late |
| Shipped, or shipped late | Every ticket is done, compared with the due date |

**A worked example, Mobile approvals on Friday, Oct 30:** 9.5 days of work are left and 3 people are active, so 9.5 ÷ 3 rounds up to 4. Add 1 for testing and 5 for the open blocker: 10 working days, which is Nov 13. Jira says Nov 6. That is 5 working days late, so the verdict is off track.

![The answer for Mobile approvals: off track, a blocker with no ticket, and dates that disagree](images/status-answer.png)

This answer was written without AI, by the rules. A model writes the explanation from the same check results.

## 6. From a meeting to a ticket

This is a second LangGraph graph, in [`statusquo/tickets/graph.py`](../statusquo/tickets/graph.py).

```mermaid
%%{init: {"flowchart": {"rankSpacing": 26, "nodeSpacing": 26}}}%%
flowchart TB
    access["access<br/>any features<br/>at all?"] --> read["read<br/>only this person's<br/>parts of the meeting"]
    access -->|no| refuse["refuse"]
    read -->|nothing visible| refuse
    read --> extract["extract<br/>AI proposes<br/>tickets"]
    extract --> verify["verify<br/>code checks<br/>each one"]
    verify --> save["save<br/>as drafts"]
    save --> person{"A person<br/>decides"}
    person -->|approve, with edits| ticket["Ticket created"]
    person -->|reject| kept["Kept as rejected"]
```

`verify` is where most mistakes are caught. For each proposed ticket, code:

- drops it if it cites no part of the meeting, or is about a feature outside the person's access;
- clears an assignee who can't see that feature;
- marks work that already has a ticket, so it isn't filed twice;
- links a blocker to the ticket it holds up;
- lists blockers it found in the transcript that the AI drafted nothing for.

Edits are checked again on approval, against the access of the person approving. An uploaded transcript (plain text, JSON or Word, including one downloaded from Google Meet) follows the same rules, and parts about features the uploader can't see are not saved.

![A drafted ticket for a revoked key that blocks MOB-103, with the quote it came from, waiting for approval](images/draft-review.png)

## 7. Creating a ticket in the real Jira

Without the Jira file, an approved ticket goes into a mock Jira, which is a table in Postgres. With it, the ticket is created on your site.

The risk is a lost connection: did Jira create the ticket or not? Trying again could make two. StatusQuo writes the approval and an order to create the ticket in one database transaction, and a background worker carries the order out. This pattern is called a **transactional outbox**.

```mermaid
%%{init: {"sequence": {"actorMargin": 24, "width": 120}}}%%
sequenceDiagram
    actor P as Reviewer
    participant A as API
    participant D as Postgres
    participant W as Jira worker
    participant J as Jira Cloud

    P->>A: Approve
    A->>D: save approval + order,<br/>in one transaction
    A-->>P: approved, being created
    loop every 2 seconds
        W->>D: any orders due?
    end
    W->>J: create ticket, labelled<br/>with the draft's id
    alt it worked
        J-->>W: new ticket key
        W->>J: link the ticket it blocks
        W->>D: store key and ticket
        D-->>P: the page shows the key
    else Jira is down or the reply was lost
        W->>D: keep the order for later
        W->>J: before trying again,<br/>look for that label
    else Jira refuses
        W->>D: store Jira's reason
        D-->>P: reason, and Try again
    end
```

The worker also reads changes every minute and everything once an hour, which is how it notices deleted tickets.

## 8. Which AI writes the answer

The question decides first, in [`statusquo/agent/router.py`](../statusquo/agent/router.py), after the access check and before anything is read:

| Question | Answered by |
|---|---|
| Status, blockers, dates, idle tickets, "what should I work on first?" | Code. It works out every part of these itself, for free |
| Anything else: why, compare, who, what somebody is doing or said | AI |

Code only takes a question when it knows every word of it. One word it doesn't know sends the question to AI, so a doubtful question costs time, not a wrong answer. `data/evals/routing.json` has 83 labelled questions that check this. The labels and the router have the same author, so this shows that the rules do what was intended, not how they do on real users' questions.

Only a question that needs AI looks for a model, in [`statusquo/api/engine.py`](../statusquo/api/engine.py). Drafting tickets always does.

```mermaid
flowchart TD
    start["A question arrives"] --> need{"Does it<br/>need AI?"}
    need -->|no| rules
    need -->|yes| on{"Are models<br/>turned on?"}
    on -->|no| rules["Rules, no AI"]
    on -->|yes| which{"Which one is<br/>set up?"}
    which -->|"local (the default)"| local{"Is LM Studio running<br/>with a suitable model?"}
    which -->|"Gemini (the Gemini file)"| gem{"Credentials found and<br/>budget left?"}
    local -->|yes| slot{"Fewer than 16 answers<br/>being written?"}
    gem -->|yes| slot
    local -->|no| rules
    gem -->|no| rules
    slot -->|no| rules
    slot -->|yes| write["The model writes it"]
    write -->|it fails| rules
```

- A local model that is switched off is **never** replaced by Gemini, so developing can't cost money by accident.
- When the rules step in, the answer says so and why.
- Every model call's tokens and cost are logged. The API stops using Gemini after $1.00 per run of the server, unless you change `API_MAX_COST_USD`.

"Rules" means ordinary code turns the check results into an answer. It is good at status, blockers and "what first?". Any other question gets a status report and a line saying it needs a model.

## 9. What is stored

Four groups of tables (Postgres calls a group a schema). The main ones:

```mermaid
erDiagram
    PEOPLE ||--o{ FEATURE_ACCESS : has
    FEATURES ||--o{ FEATURE_ACCESS : "granted by"
    EVIDENCE ||--o{ CHUNKS : "split into"

    EVIDENCE {
        text id "shown as the source"
        text source "meeting, slack..."
        date day
        text_array scope "its features"
        text text
    }
    CHUNKS {
        text_array scope "same as evidence"
        vector embedding "768 numbers"
    }
```

An approved draft becomes one of two things: a row in the mock Jira, or an order for the real one.

```mermaid
erDiagram
    RUNS ||--o{ DRAFTS : produces
    DRAFTS ||--o| MOCK_ISSUES : "mock Jira"
    DRAFTS ||--o| JIRA_OUTBOX : "real Jira"
    JIRA_OUTBOX ||--o| JIRA_ISSUES : creates

    DRAFTS {
        text_array scope "its features"
        text quote "the line it came from"
        text status "draft, approved..."
        text decided_by
    }
    JIRA_OUTBOX {
        jsonb payload "ticket as approved"
        text state "pending, created..."
    }
```

| Schema | Holds | When sample data is reloaded |
|---|---|---|
| `sq` | People, access, and the sample company's evidence, vectors and ticket facts | Rebuilt |
| `conn` | What was read from the real GitHub, Jira and Slack, with vectors for Slack, in the same shape as `sq` | Kept |
| `tix` | Uploads, drafts, the mock Jira | Kept |
| `jira` | Facts about each real ticket, and orders to create tickets | Kept |

When a real Jira or Slack is connected, its rows are read in place of the sample ones.

In these four, every table that holds text about the work has `scope` and row-level security. There are two logins: the owner loads and syncs data, and the app login, which answers questions, can't skip that security. A fifth schema, `synth`, holds the sample data's raw rows, and the app login can't open it.

The sample company has 1,360 evidence items: 748 meeting parts, 423 commits and pull requests, 72 calendar events, 59 tickets, 38 Slack threads and 20 Figma threads. They are stored as 1,387 chunks.

## 10. Where the sample data comes from

There is no real company to test on, so the project makes one: **Kestrel**, with 3 teams, 20 people and 6 features over 4 weeks. The true story is written first, in code. The messy text is made from it, so every test question has a known right answer.

```mermaid
flowchart TB
    world["1. World<br/>people, teams,<br/>features, access"] --> truth["2. Truth<br/>what happened each day,<br/>with planted problems"]
    truth --> art["3. Artifacts<br/>code makes the tickets,<br/>Gemini writes the talk"]
    art --> val["4. Validation<br/>does each text say what<br/>it had to, and no more?"]
    truth --> gold["Test questions<br/>and right answers"]
    val --> tests["Tests compare StatusQuo's<br/>answers with the truth"]
    gold --> tests
```

The planted problems are two blockers with no ticket, two idle tickets and two features whose dates drift. There are also features with nothing wrong, to catch false alarms. The data is generated once from a fixed seed and saved in the repository, so running the app costs nothing.

## 11. What is real and what is sample

| Source | Today |
|---|---|
| Jira | The sample tickets by default. Your real Jira Cloud site with `docker-compose.jira.yml` |
| GitHub | Sample activity for Kestrel, plus one real repository: this one, read only |
| Meetings | Sample transcripts, plus any you upload to draft tickets from |
| Slack | The sample threads by default. The public channels you choose in your own workspace with `docker-compose.slack.yml`, which also needs the real Jira |
| Figma, calendar | Sample data only |
| Sign-in | 20 sample users picked from a "Sign in as" list, on Firebase's local emulator |

## 12. Where to find things in the code

| To see how... | Open |
|---|---|
| a request comes in, and which addresses exist | `statusquo/api/app.py` |
| the server knows who is asking | `statusquo/api/auth.py` |
| access rules work | `statusquo/access.py`, `db/app_schema.sql` |
| text gets its scope | `statusquo/corpus.py` |
| permitted rows are read and searched | `statusquo/db_retrieval.py`, `statusquo/db.py` |
| a question is answered, step by step | `statusquo/agent/graph.py` |
| a question is sent to code or to AI | `statusquo/agent/router.py` |
| blockers, idle tickets, dates and verdicts are found | `statusquo/agent/checks.py` |
| the AI is told what to do | `statusquo/agent/llm.py` (status), `statusquo/tickets/extract.py` (tickets) |
| people's text is marked as quotes | `statusquo/untrusted.py` |
| tickets are drafted and approved | `statusquo/tickets/graph.py`, `statusquo/tickets/repo.py` |
| Jira is read and written | `statusquo/jira/sync.py`, `statusquo/jira/deliver.py` |
| GitHub and Slack are read | `statusquo/github/sync.py`, `statusquo/slack/sync.py` |
| what every connected tool shares | `statusquo/connectors/` |
| an uploaded transcript is read | `statusquo/tickets/upload.py`, `statusquo/tickets/word.py` |
| the web page works | `statusquo/web/app.js` |
| the sample company is made | `synth/world.py`, `synth/timeline.py`, `synth/artifacts/` |
| answers are scored | `statusquo/evals.py`, `statusquo/agent/evals.py`, `statusquo/tickets/evals.py`, `statusquo/agent/attacks.py` |

To follow one question through the code, read `ask()` in `statusquo/api/app.py`, then the six steps in `statusquo/agent/graph.py` from top to bottom.

## 13. What isn't built

StatusQuo runs on one machine with sample users. It isn't ready for a real company's private data. Known gaps:

- **Sign-in and people:** no company sign-in. People and their access are in a committed file, so a new hire means a new release. A signed-in user's token isn't checked for being revoked.
- **Running it for others:** no hosting, HTTPS, backups, monitoring or limits on requests per person. Local passwords are in the Compose file. Reloading sample data rebuilds the `sq` tables, and there are no step-by-step database upgrades.
- **Chat:** each question stands alone, so "and what about Billing?" doesn't work as a follow-up. Uploaded meetings can be turned into tickets, but the chat doesn't read them.
- **Sources:** Figma, calendar and meetings aren't connected to real accounts. Transcripts are uploaded by hand.
- **Testing:** the rules were written while looking at this sample company, and there is no second one to test on. Good scores here don't prove good results elsewhere.

## 14. Words used here

| Word | Meaning |
|---|---|
| Agent | A program that takes several steps to do a job, some of them with an AI model |
| Chunk | A piece of text small enough to turn into one vector |
| Citation | The id of the exact message, ticket or meeting part a claim comes from |
| Evidence | One thing StatusQuo can quote: a ticket, a commit, a Slack thread, part of a meeting |
| LangGraph | The library that runs the steps in order and passes results between them |
| Leak guard | Code that looks for names of features a person may not see |
| pgvector | A Postgres add-on that stores vectors and finds similar ones |
| Row-level security | A Postgres rule that hides rows from a login, whatever the query says |
| Scope | The set of features a text is about. It decides who may see it |
| Vector, embedding | A list of numbers for a text's meaning. Similar texts have similar numbers |
