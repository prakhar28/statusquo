"""Uploaded transcripts: parse, then split into segments tagged exactly like the synthetic
meetings (corpus._Builder), so the same access rule applies to both.

Accepted formats, one utterance per line:
    [00:01] Jae Park: I have a blocker on MOB-103.
    00:01 Jae Park: ...
    Jae Park: ...
or JSON: {"lines": [{"t": "00:01", "speaker": "Jae Park", "text": "..."}]}.
A line that doesn't start with a speaker continues the previous utterance.
A Google Meet transcript works as downloaded (plain text, or Word through word.py): its title
and attendees are skipped, a time stamp on a line of its own goes to the next utterance, and
Google's closing note is dropped.

Speech-to-text writes "MOB 103" or "mob 103" for a ticket number. Those become MOB-103, because
the tagging that decides who may see a line reads ticket numbers in that form.

The uploader picks a context (one of their features, or their team) that unlabelled talk
belongs to. Segments about any feature outside the uploader's access are not saved: the
uploader keeps their own copy, and nothing they couldn't see enters the system under
their name. Fail closed: a segment whose topic can't be placed gets every feature in its
scope (corpus rule), so only the director could see it, and for anyone else it's dropped.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass

from ..access import Viewer
from ..corpus import Tagger, _Builder

MAX_CHARS = 200_000
MAX_LINES = 3_000
LINE = re.compile(r"^\s*(?:\[?(?P<t>\d{1,2}:\d{2}(?::\d{2})?)\]?\s+)?(?P<speaker>[A-Z][\w.'’-]*(?: [A-Z][\w.'’-]*){0,3})\s*:\s+(?P<text>\S.*)$")


STAMP = re.compile(r"^\s*\[?(\d{1,2}:\d{2}(?::\d{2})?)\]?\s*$")
# Google Meet's closing note. Whole lines only, so nothing a person said is ever dropped.
CLOSING = re.compile(r"^\s*(?:Meeting ended after \d{1,2}:\d{2}(?::\d{2})?\W*"
                     r"|This editable transcript was computer generated and might contain errors\."
                     r"(?: People can also change the text after it was created\.)?\s*)$")


class UploadError(ValueError):
    pass


def parse(text: str) -> list[dict]:
    text = text.lstrip("\ufeff").replace("\r\n", "\n").strip()
    if len(text) > MAX_CHARS:
        raise UploadError(f"transcript is longer than {MAX_CHARS:,} characters")
    d = None
    if text.startswith("{") or text.startswith("[{"):
        try:
            d = json.loads(text)
        except json.JSONDecodeError as e:
            raise UploadError(f"not valid JSON: {e.msg}") from None
    if d is not None:
        if isinstance(d, dict):
            raw = d.get("lines") or (d.get("content") or {}).get("lines") or []
        else:
            raw = d
        lines = [{"t": str(x.get("t", "")), "speaker": str(x["speaker"]).strip(), "text": str(x["text"]).strip()}
                 for x in raw if isinstance(x, dict) and x.get("speaker") and x.get("text")]
    else:
        lines = []
        stamp = ""
        for row in _without_meet_header(text.split("\n")):
            if not row.strip() or CLOSING.match(row):
                continue
            alone = STAMP.match(row)
            if alone:
                stamp = alone.group(1)
                continue
            m = LINE.match(row)
            if m:
                t, stamp = m.group("t") or stamp, ""
                lines.append({"t": t, "speaker": m.group("speaker").strip(), "text": m.group("text").strip()})
            elif lines:
                lines[-1]["text"] += " " + row.strip()
    if not lines:
        raise UploadError("no utterances found: use one 'Speaker: text' line per utterance")
    if len(lines) > MAX_LINES:
        raise UploadError(f"more than {MAX_LINES:,} utterances")
    return lines


def _without_meet_header(rows: list[str]) -> list[str]:
    """Meet opens with the title, "Attendees", their names, then "Transcript". A title like
    "Mobile: weekly sync" would otherwise read as someone called Mobile speaking."""
    top = [r.strip() for r in rows[:30]]
    if "Attendees" in top:
        start = top.index("Attendees")
        if "Transcript" in top[start:]:
            return rows[top.index("Transcript", start) + 1:]
    return rows


def fix_ticket_keys(text: str, projects: set[str], known: set[str]) -> str:
    """ "MOB 103", "MOB103" and "mob 103" -> "MOB-103". In capitals the project's key is enough. In
    lower case it must be a ticket that exists, because "bill 30 customers" is ordinary English."""
    def fix(m: re.Match) -> str:
        key = f"{m.group(1).upper()}-{m.group(2)}"
        return key if m.group(1).isupper() or key in known else m.group(0)
    if not projects:
        return text
    return re.sub(rf"\b({'|'.join(map(re.escape, sorted(projects)))})[ \u00a0\u2010-\u2013-]?(\d{{1,5}})\b", fix, text,
                  flags=re.I)


@dataclass
class Segmented:
    meeting_id: str
    kept: list[dict]          # segments inside the uploader's access
    dropped: int              # segments outside it (not saved)
    lines: int


def segment(world: dict, ticket_feature: dict, viewer: Viewer, title: str, started_at: str,
            context: str | None, lines: list[dict], visible: set[str] = frozenset()) -> Segmented:
    """visible: tickets the uploader can see that the sample data doesn't have (real Jira, approved drafts)."""
    projects, known = {t["jira_key"] for t in world["teams"]}, set(ticket_feature) | set(visible)
    lines = [{**x, "text": fix_ticket_keys(x["text"], projects, known)} for x in lines]
    teams = {t["id"] for t in world["teams"]}
    feats = {f["id"]: f for f in world["features"]}
    m: dict = {"id": "U-" + secrets.token_hex(5), "title": title, "kind": "upload", "start": started_at,
               "attendees": [], "content": {"lines": lines}}
    if context in feats:
        m["feature"] = context
    elif context in teams:
        m["team"] = context
    elif context:
        raise UploadError("unknown context")
    items = _Builder(world, Tagger(world, ticket_feature)).meetings([m])
    kept, dropped = [], 0
    for n, e in enumerate(items):
        if not e.scope or not e.scope <= viewer.features:
            dropped += 1
            continue
        kept.append({"id": "upload:" + e.id.split(":", 1)[1], "seq": n, "scope": sorted(e.scope),
                     "speakers": sorted(e.people), "title": title, "text": e.text})
    return Segmented(m["id"], kept, dropped, len(lines))
