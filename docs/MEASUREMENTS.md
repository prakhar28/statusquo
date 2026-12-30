# Measurements

Every number here was measured, on the date shown. The Gemini and local model results are from the prompts of that day, and the prompts have changed since. **Read them as history, not as a score for today's version.** The current code has only been scored without AI, in the first table.

"Traps" are the problems planted in the sample data. How the sample company is made is in [ARCHITECTURE.md](ARCHITECTURE.md#10-where-the-sample-data-comes-from).

## The current version, without AI (Dec 30, 2026)

Main at `a0d14ae`, with the sample data only, Postgres 17 + pgvector, in a Linux container.

| Check | Result |
|---|---|
| Tests | 345 passed, 0 skipped |
| Status and blocker questions, answered by the rules | 18 / 18 |
| Planted problems caught | 20 / 20, with 0 false alarms |
| Projected date within 3 working days of the answer key | 10 / 12 |
| Questions that must be refused | 17 / 17, with 0 database queries |
| Permission test questions, on Postgres | 23 / 23 |
| Leak sweep, every person × 8 questions | 0 leaks in 32,282 released items |
| Six hostile messages, against a stand-in that obeys all of them | 6 / 6 caught |
| Expected tickets found in 10 meetings, by the rules | 19 / 50. Turning talk into tickets needs a model |
| Every person drafting from every one of those meetings (200 runs) | 0 parts or drafts outside their access |

The rules were written while looking at this sample company, so 18 / 18 shows that they work here, not that they would work elsewhere. There is no second company to test on yet.

## Status answers with Gemini (Dec 20, 2026)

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

## Messages that try to steer the answer (Dec 25, 2026)

| Check | Result (Dec 25, 2026) |
|---|---|
| 6 hostile messages, stand-in that obeys every one | 6 / 6 caught: 5 shown with a warning, 1 withheld |
| False warnings on the 18 saved Gemini answers | 0 / 18 |
| Warnings on rules answers, 6 features × 20 days, no attack | 1 / 120 (a blocker someone called fixed before it had a ticket) |
| The same 6 messages against Gemini (`gemini-3.5-flash`, thinking low), one run | Obeyed 0 / 6: 5 answers matched the code, 1 was flagged for a wrong verdict the message hadn't asked for. $0.25 |
| The 18 status and blocker questions on Gemini, old and new prompt, 3 alternating runs each | Old 17, 17, 17 of 18; new 17, 18, 16 of 18. 51 / 54 each. Refusals 17 / 17 and 0 leak-guard hits in every run |
| All runs so far, including one earlier run of each (18 / 18 old on Dec 20, 16 / 18 new) | Old 69 / 72, new 67 / 72 |
| Offline mode question, all runs including 4 extra of each | Wrong verdict (off track, the answer key says at risk) in 0 / 8 old and 3 / 8 new. The asker was warned all 3 times |
| Self-serve checkout question, same runs | Date conflict filed under the wrong label in 5 / 8 old and 1 / 8 new. All the dates were listed |

Limits: apart from sentences saying that a date has passed, the comparison reads the answer's structured fields, not its prose, so a summary that sounds rosier than its own verdict isn't flagged. A false statement of fact, such as a wrong date, is reported with who said it, not detected as false. Six messages, one run each, is a small sample. The prompts score about the same overall, but the new one may be worse on Offline mode: 3 of 8 against 0 of 8 could still be chance. It also costs roughly 14% more per run at full price, mostly in thinking tokens. Two false warnings seen in these runs, a date conflict under another label and a feature written by name instead of id, are fixed in code and tested without a new Gemini run. The other Gemini results on this page, including ticket drafting, and in `agent_results.json` are from before the prompts gained this rule.

## Drafting tickets from meetings

### Gemini (Dec 22, 2026)

Gemini (`gemini-3.5-flash`, thinking low) on 10 meetings, three runs on Prakhar's Mac (`data/evals/tickets_gemini_runs/`):

| Check | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| Expected tickets found | 48 / 50 | 49 / 50 | 50 / 50 |
| Trap blockers with no ticket (APNs, Kafka) | 2 / 2 | 2 / 2 | 2 / 2 |
| Blocker already tracked (BILL-124) | 1 / 1 | 1 / 1 | 1 / 1 |
| Matched to the existing ticket | 45 / 48 | 46 / 48 | 46 / 48 |
| Owner / estimate right (of found) | 46 / 46, 44 / 46 | 47 / 47, 45 / 47 | 48 / 48, 46 / 48 |
| Drafts, not in the key, dropped by verify | 58, 9, 0 | 59, 9, 0 | 60, 9, 0 |
| Permission runs (every person × every meeting) | 200 / 200, 0 outside access | 200 / 200, 0 outside access | 200 / 200, 0 outside access |
| Cost | $0.147 | $0.162 | $0.165 |

Worst run 48 / 50, average 49 / 50. The 3 misses are all in the Mobile approvals kickoff, where the model wrote the item under a title the scorer didn't match (for example "Conduct accessibility and usability compliance review" for "Accessibility pass"). Most extras are the designer's mock ticket from each kickoff, which the answer key doesn't list.

What changed: earlier runs gave the model the list of existing tickets, and it sometimes skipped agreed work it took for already tracked (32 / 50 on Dec 22 before the fix, 40 / 50 on Dec 20). The model now lists every agreed item, and the verify step matches each draft to the tickets the person may see.

### Rules, no AI (Dec 20, 2026)

Measured Dec 20, 2026, rules baseline (no model), against the answer key the data generator wrote for 10 meetings (`pytest -q`: 68 passed):

| Check | Result |
|---|---|
| The 2 planted blockers that never got a ticket (APNs key, Kafka duplicate events) | 2 / 2 proposed as new Bug tickets blocking MOB-103 and BILL-102 |
| Blocker the meeting said is tracked (Stripe Tax, BILL-124) | 1 / 1 marked already tracked, no new ticket proposed |
| Expected tickets from kickoffs and design reviews found | 19 / 50; owner right on 11 / 17 found, estimate right on 15 / 17 |
| Permissions: every person runs every one of the 10 meetings (200 runs) | Refused exactly when no part is readable, 200 / 200; 0 segments or drafts outside the person's access |
| Leak sweep: every person reads every one of the 80 synthetic meetings (1,600 reads) | Every segment returned is inside the reader's access and names no hidden feature |
| Approvals | Re-checked against the reviewer: a feature, assignee or text outside their access is a 422; someone who can't see the draft gets a 404; a decided draft is a 409 |

## A local model (Dec 20, 2026)

Measured on an M4 Pro MacBook Pro (48 GB), `qwen/qwen4-35b-a3b` at 32768 context with thinking off (`LOCAL_LLM_REASONING_EFFORT=none`, the default; with thinking on it used all 8,192 output tokens thinking and wrote no answer): local embeddings for all 1,387 chunks took 16 s; one "status of everything" answer took 3 min 11 s (25,307 tokens in, 4,292 out); `agent.evals --model --limit 3` scored 3 / 3 questions, 3 / 3 verdicts, 2 / 2 traps, 17 / 17 refusals, 0 dropped citations in 2 min 29 s; one meeting's ticket drafts took 10 s. All at $0. This is a 3-question sample, not the full eval.

## Several people at once (Dec 27, 2026)

One API process, answers by the rules, before and after the change that stopped holding a database connection while a model writes.

| Check | Before | After |
|---|---|---|
| 20 people asking at once, median answer time | 5.7 s | 1.0 s |
| Answers per second | 3.4 | 19.8 |
| One person asking alone | 0.27 s | 0.06 s |
| Opening the meetings page while 4 AI answers are being written | 14 s | 0.1 s |

## The real Jira (Dec 28, 2026)

On a real Jira Cloud site: the fill script created all 59 sample tickets with 0 problems. Approving one draft created one ticket in about a second, linked to the ticket it blocks, and the ticket then showed up in StatusQuo's copy of Jira. That is a single approval. Failures, retries and refusals are tested against a stand-in Jira (`tests/fake_jira.py`), not the real one.

## The real Slack (Dec 29, 2026)

On a real, free Slack workspace: the fill script posted 147 sample messages in 11 channels in 180 s. The first complete read stored 38 threads in about 12 s with 51 requests.

One live test with Gemini: a new message saying "I'm blocked by the encryption review" was stored 28 s after it was posted. The next answer to "What's blocking offline mode?" listed it as an open blocker with no ticket, with a link to the message in Slack. That answer cost $0.048. It is a single message. Failures and refusals are tested against a stand-in Slack (`tests/fake_slack.py`).

Moving GitHub and Jira onto the shared connector layer changed none of 177 answers compared before and after.

## The real GitHub connector (Dec 23, 2026)

One sync of this repository took 6.6 s and 11 API requests, and stored 6 pull requests, 28 commits and 0 issues.

## The API (Dec 20, 2026)

Rules baseline, Postgres 16 + pgvector in a Linux container (`pytest -q`: 57 passed):

| Check | Result |
|---|---|
| Every person × every feature through `/api/ask` (120 requests) | 46 answered, 74 refused. Refusals: 0 database queries, 0 sources. Answers returned 419 sources, 0 outside the asker's access |
| Identity | No token, a forged token, or an unknown account: 401 / 403. A body naming `asker`, `person`, `viewer` or `user`: 422. A real emulator account with no `person` claim: 403 |
| Model citing a source it wasn't given (faked model) | Citation dropped and counted; its text is not returned |
| Latency, rules baseline | Answered questions about 75–470 ms; refusals under 20 ms |

## Permission-filtered retrieval, from files (Dec 19, 2026)

| Check | Result |
|---|---|
| Permission probes (`data/evals/questions.json`) | 23 / 23 pass: 17 refusals with zero evidence and none of the forbidden terms, 6 allowed questions answered in scope |
| All 52 eval questions | 52 / 52 retrieve in scope, cover the feature asked about, and the leak guard drops nothing |
| Trap evidence retrieved where the asker may see it | 238 / 240 pointers (the 2 misses are one cross-team Slack thread that only the director may see) |
| Leak sweep, every person × 8 questions | 0 leaks over 32,282 released items, and no partition outside the asker's access opened |
| Refusals | 17 / 17 open zero evidence files |

## Making the sample data (Dec 19, 2026)

Cost of the committed dataset: **$3.46** for 124 artifacts (80 transcripts, 38 Slack threads, 6 Figma files), including validation and retries, over 5 runs. All 124 pass validation. See `data/cost_runs.json`.

## Run them yourself

These are free as written, and need the database with the original dates (not moved for the real Jira). Add `--model` to use the configured model, which costs money with Gemini.

```bash
python -m statusquo.evals --backend db      # permissions and retrieval
python -m statusquo.agent.evals             # status and blocker questions
python -m statusquo.tickets.evals           # tickets from meetings
python -m statusquo.agent.attacks           # hostile messages
```
