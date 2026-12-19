"""Layer 3b: briefs and Gemini prompts for the messy text artifacts.

Gemini works like a screenwriter from a script outline: it adds realism, it does not
decide the plot. Every fact it must include, and everything it must not say, comes
from the truth timeline.
"""
from __future__ import annotations

from typing import Any

from ..util import content_hash

PROMPT_VERSION = "v2"

LINES_BY_KIND = {"standup": (18, 32), "kickoff": (45, 70), "design_review": (28, 45),
                 "empm_sync": (35, 55), "director_review": (35, 55)}

KIND_LABEL = {"standup": "daily standup", "kickoff": "feature kickoff / planning meeting",
              "design_review": "design review", "empm_sync": "weekly EM/PM sync",
              "director_review": "weekly director status review"}

GLOBAL_DONTS = [
    "Do not invent any other blockers, risks, incidents, dates, deadlines, Jira ticket keys, PR numbers, or people.",
    "Personality shows in tone and word choice only. Nobody raises a new problem, concern, risk, escalation, "
    "dependency or timeline worry that isn't in the facts, not even as a joke or an aside.",
    "Don't say today's date or any weekday/date that isn't in the facts.",
    "Nobody mentions working on any specific task, component or project that isn't in the facts.",
    "Do not state any feature's status, progress percentage, or launch date unless a fact above says so.",
]

TRANSCRIPT_SCHEMA = {
    "type": "object",
    "properties": {"lines": {"type": "array", "items": {
        "type": "object",
        "properties": {"t": {"type": "string", "description": "MM:SS offset from meeting start"},
                       "speaker": {"type": "string"}, "text": {"type": "string"}},
        "required": ["t", "speaker", "text"]}}},
    "required": ["lines"],
}

SLACK_SCHEMA = {
    "type": "object",
    "properties": {"messages": {"type": "array", "items": {
        "type": "object",
        "properties": {"minute": {"type": "integer", "description": "minutes after the thread starts"},
                       "user": {"type": "string"}, "text": {"type": "string"},
                       "reactions": {"type": "array", "items": {"type": "string"}}},
        "required": ["minute", "user", "text"]}}},
    "required": ["messages"],
}

FIGMA_SCHEMA = {
    "type": "object",
    "properties": {"threads": {"type": "array", "items": {
        "type": "object",
        "properties": {"index": {"type": "integer"}, "comments": {"type": "array", "items": {
            "type": "object", "properties": {"user": {"type": "string"}, "text": {"type": "string"}},
            "required": ["user", "text"]}}},
        "required": ["index", "comments"]}}},
    "required": ["threads"],
}


def _people_block(world: dict[str, Any], ids: list[str]) -> str:
    people = {p["id"]: p for p in world["people"]}
    teams = {t["id"]: t["name"] for t in world["teams"]}
    out = []
    for pid in ids:
        p = people[pid]
        team = teams.get(p["team"], "Design" if p["team"] == "design" else "Leadership")
        out.append(f"- {p['name']} ({p['role'].upper()}, {team}): {p['personality']}")
    return "\n".join(out)


def _facts_block(facts: list[dict[str, Any]]) -> str:
    return "\n".join(f"[{f['id']}] {f['text']}" for f in facts) or "(none: this is casual chat)"


def _negs_block(negs: list[dict[str, Any]]) -> str:
    lines = [f"[{n['id']}] {n['text']}" for n in negs]
    lines += [f"- {d}" for d in GLOBAL_DONTS]
    return "\n".join(lines)


def brief_hash(item: dict[str, Any], kind: str) -> str:
    """Hash of the facts only. A prompt wording change doesn't invalidate text that already passed."""
    return content_hash({"kind": kind, "item": item})


def legacy_brief_hashes(item: dict[str, Any], kind: str) -> set[str]:
    """Hashes written by earlier prompt versions, so text that already passed stays cached."""
    return {content_hash({"v": "v1", "kind": kind, "item": item})}


def transcript_prompt(world: dict[str, Any], m: dict[str, Any], feedback: str | None = None) -> str:
    lo, hi = LINES_BY_KIND[m["kind"]]
    company = world["company"]
    p = f"""You are writing a realistic, messy AI-notetaker transcript of a {KIND_LABEL[m['kind']]} at {company['name']}, a {company['kind']} company ({company['tagline']}).

Meeting: "{m['title']}" on {m['date']}, scheduled for {m['minutes']} minutes.
Attendees. Use exactly these full names as speakers; everyone should speak at least once:
{_people_block(world, m['attendees'])}

FACTS THAT MUST COME UP. Each must be clearly conveyed at least once, by the named person when one is named. Paraphrase naturally; don't read them out like a list:
{_facts_block(m['facts'])}

MUST NOT HAPPEN:
{_negs_block(m['must_not'])}

STYLE:
- Real auto-transcript output, not a screenplay. Include at least: 8 filler words (um, uh, like, you know, so yeah), 2 false starts or self-corrections, 2 [crosstalk] marks, one [inaudible], one misheard word, a bit of small talk, and someone briefly off-topic (but harmless).
- Say each fact in the speaker's own casual words. Never copy a fact's wording.
- Keep every ticket key, PR number, date and person's name that appears in the facts intelligible at least once.
- Each person talks in line with their personality. Understated people downplay problems; optimistic people sound upbeat about dates.
- About {lo}-{hi} lines. Timestamps are MM:SS from the start and only go up.

Return JSON: {{"lines": [{{"t": "MM:SS", "speaker": "Full Name", "text": "..."}}]}}"""
    return p + _feedback(feedback)


def slack_prompt(world: dict[str, Any], s: dict[str, Any], feedback: str | None = None) -> str:
    company = world["company"]
    p = f"""You are writing one realistic Slack thread from {company['name']}'s workspace ({company['kind']}, {company['tagline']}).

Channel: {s['channel']}   Date: {s['date']}
Participants. Use exactly these full names as "user"; you may add a short reply from no one else:
{_people_block(world, s['participants'])}

FACTS THAT MUST COME UP. Each must be clearly conveyed, by the named person when one is named:
{_facts_block(s['facts'])}

MUST NOT HAPPEN:
{_negs_block(s['must_not'])}

STYLE:
- Real Slack: short messages, lowercase is fine, a few emoji like :eyes: or :sweat_smile:, links written as <link>, typos now and then.
- Each person writes in line with their personality.
- 3 to 9 messages. "minute" is minutes after the first message and only goes up. Reactions are emoji names without colons.

Return JSON: {{"messages": [{{"minute": 0, "user": "Full Name", "text": "...", "reactions": ["eyes"]}}]}}"""
    return p + _feedback(feedback)


def figma_prompt(world: dict[str, Any], fg: dict[str, Any], feedback: str | None = None) -> str:
    threads = []
    for i, t in enumerate(fg["threads"]):
        threads.append(f"Thread {i} ({t['date']}):\n{_facts_block(t['facts'])}")
    joined = "\n\n".join(threads)
    p = f"""You are writing Figma comment threads on the design file "{fg['file']}" at {world['company']['name']}.

People. Use exactly these full names as "user":
{_people_block(world, fg['participants'])}

Write one comment thread per item below, in order (index 0, 1, ...). Each thread has 1 to 4 comments and must clearly convey its facts:

{joined}

MUST NOT HAPPEN:
{_negs_block(fg['must_not'])}

STYLE: design-review comments pinned to frames. Refer to concrete UI elements (buttons, toggles, spacing, copy). Short and specific.

Return JSON: {{"threads": [{{"index": 0, "comments": [{{"user": "Full Name", "text": "..."}}]}}]}}"""
    return p + _feedback(feedback)


def _feedback(feedback: str | None) -> str:
    if not feedback:
        return ""
    return f"\n\nA previous attempt was rejected by the checker for these reasons. Fix them:\n{feedback}"


def expected_output_tokens(kind: str, item: dict[str, Any]) -> int:
    if kind == "transcript":
        lo, hi = LINES_BY_KIND[item["kind"]]
        return int((lo + hi) / 2 * 28)
    if kind == "slack":
        return 350
    return 120 * len(item["threads"]) * 3
