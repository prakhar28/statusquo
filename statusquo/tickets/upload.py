"""Uploaded transcripts: parse, then split into segments tagged exactly like the synthetic
meetings (corpus._Builder), so the same access rule applies to both.

Accepted formats, one utterance per line:
    [00:01] Jae Park: I have a blocker on MOB-103.
    00:01 Jae Park: ...
    Jae Park: ...
or JSON: {"lines": [{"t": "00:01", "speaker": "Jae Park", "text": "..."}]}.
A line that doesn't start with a speaker continues the previous utterance.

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


class UploadError(ValueError):
    pass


def parse(text: str) -> list[dict]:
    text = text.replace("\r\n", "\n").strip()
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
        for row in text.split("\n"):
            if not row.strip():
                continue
            m = LINE.match(row)
            if m:
                lines.append({"t": m.group("t") or "", "speaker": m.group("speaker").strip(), "text": m.group("text").strip()})
            elif lines:
                lines[-1]["text"] += " " + row.strip()
    if not lines:
        raise UploadError("no utterances found: use one 'Speaker: text' line per utterance")
    if len(lines) > MAX_LINES:
        raise UploadError(f"more than {MAX_LINES:,} utterances")
    return lines


@dataclass
class Segmented:
    meeting_id: str
    kept: list[dict]          # segments inside the uploader's access
    dropped: int              # segments outside it (not saved)
    lines: int


def segment(world: dict, ticket_feature: dict, viewer: Viewer, title: str, started_at: str,
            context: str | None, lines: list[dict]) -> Segmented:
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
