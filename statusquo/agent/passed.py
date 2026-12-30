"""Has a date passed? Models get this wrong around New Year: on Dec 28 one said that a Jan 1 due
date "has already passed". So the prompt says how far each date is from today, and every sentence
of an answer that calls a date past is checked against the calendar. Models still ignore the
list now and then, so the wrong words are corrected ("has passed" -> "has not yet passed") and the
reader is told. Only the words the calendar settles are touched, never a verdict or a conclusion.

The check favours precision: it reads only the answer's own sentences (not quotes, claims or
citations), and leaves alone what is conditional or about the future ("once Jan 1 has passed").
"""
from __future__ import annotations

import re
from datetime import date

from .checks import DATE_RE, MONTHS, nearest

_ISO = re.compile(r"\b(\d{4})-(\d\d)-(\d\d)\b")
_YEAR = re.compile(r",?\s+(20\d\d)\b")
_PASSED = re.compile(
    r"\b(?:(?:has|have|had|is|are|was|were|'s)\s+(?:now\s+|already\s+|since\s+|long\s+)*(?:passed|past|missed|elapsed|expired|gone by|behind us|"
    r"come and gone|in the past)|(?:already|now)\s+(?:passed|past|missed|elapsed|behind us|in the past)|already-passed|"
    r"(?:past[- ]due|overdue)(?!\s+date))\b"
    r"(?!\s+(?:[\w-]+\s+){0,2}(?:reviews?|tests?|testing|qa|checks?|audit)\b)", re.I)
_DUE = re.compile(r"\b(?:due|target|launch|release|delivery|ship)\s+date\b|\bdeadline\b", re.I)
_NOT_YET = re.compile(r"\b(?:once|until|till|if|when|whenever|after|by the time|before|unless|will|would|could|may|might|not|never|no|"
                      r"hasn't|haven't|isn't|aren't|wasn't)\b|n't\b", re.I)
_OWN_WORDS = {"summary", "reason", "note", "what", "assessment", "action", "why", "text", "not_known"}


def _day(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def dates_in(text: str, today: date) -> list[tuple[int, int, date]]:
    """(start, end, date) of every date written out in full or without its year."""
    out = [(m.start(), m.end(), x) for m in _ISO.finditer(text) if (x := _day(*map(int, m.groups())))]
    for m in DATE_RE.finditer(text):
        if not m.group(1):               # 11/13 may as well be a count, such as 6/12 tickets
            continue
        mon, day, end = MONTHS[m.group(1)[:3].lower()], int(m.group(2)), m.end()
        if y := _YEAR.match(text, end):
            x, end = _day(int(y.group(1)), mon, day), y.end()
        else:
            x = nearest(mon, day, today)
        if x:
            out.append((m.start(), end, x))
    return sorted(out)


def _sentences(node, feature=None):
    """(feature, item, field, offset, sentence) for the prose the answer wrote itself."""
    if isinstance(node, dict):
        feature = node.get("feature") or feature
        for k, v in node.items():
            if isinstance(v, str) and k in _OWN_WORDS:
                text = re.sub(r'"[^"]*"|“[^”]*”', lambda m: " " * len(m[0]), v)
                at = 0
                for gap in [*re.finditer(r"(?<=[.!?;])\s+|\n+", text), None]:
                    yield feature, node, k, at, text[at:gap.start() if gap else None]
                    at = gap.end() if gap else at
            elif isinstance(v, (dict, list)):
                yield from _sentences(v, feature)
    elif isinstance(node, list):
        for v in node:
            yield from _sentences(v, feature)


# "has already passed" can be turned round in place. "3 overdue tickets" or "overdue by 4 days" can't.
_VERB = re.compile(r"(has|have|had|is|are|was|were|'s)\s+(?:(?:now|already|since|long)\s+)*(.+)", re.I | re.S)
_BEFORE = re.compile(r"(?:\b(?:is|are|was|were)|'s)\s+(?:(?:now|already|since|long)\s+)*$", re.I)      # is ... overdue
_HOW_LONG = re.compile(r",?\s*\(?(?:by|since|for|on|\d+|a|one|two|three|four|five|six|seven)\b", re.I)


def _not_yet(words: str, rest: str) -> str | None:
    """The same words saying the opposite, or None if that wouldn't read right."""
    m = _VERB.fullmatch(words)
    if not m or _HOW_LONG.match(rest):
        return None
    verb, what = m.groups()
    if verb.lower() == "'s":
        verb = " has" if re.match(r"passed|missed|elapsed|expired|gone|come", what, re.I) else " is"
    return f"{verb} not yet {what}"


def correct_passed(answer: dict, due: dict[str, tuple[date, list[str]]], today: date) -> list[dict]:
    """Corrects, in the answer, sentences that say a date has passed when it is still ahead. Returns what
    to tell the reader, once per feature and date. due: each feature's Jira due date and its citations,
    for sentences that say only "the due date"."""
    found: dict[tuple, list[tuple]] = {}
    for feature, item, key, at, s in _sentences(answer):
        for m in _PASSED.finditer(s):
            clause = max(s.rfind(c, 0, m.start()) for c in (",", "(", ":", "—", " but ", " and ")) + 1
            if _NOT_YET.search(s, clause, m.end()):
                continue
            named = dates_in(s, today)
            before = [x for x in named if x[1] <= m.start()]
            f = feature or (next(iter(due)) if len(due) == 1 else None)
            if named:
                day = before[-1][2] if before else named[0][2]
            elif _DUE.search(s) and f in due:
                day = due[f][0]
            else:
                continue
            f = f or next((k for k, (x, _) in due.items() if x == day), None)
            if day > today:
                verb = _BEFORE.search(s, 0, m.start())
                start = verb.start() if verb else m.start()
                found.setdefault((f, day), []).append((item, key, at + start, at + m.end(), _not_yet(s[start:m.end()], s[m.end():])))
    fixes = [x for hits in found.values() for x in hits if x[4]]
    for item, key, start, end, words in sorted(fixes, key=lambda x: x[2], reverse=True):     # last first: offsets stay true
        item[key] = item[key][:start] + words + item[key][end:]
    out = []
    for (f, day), hits in found.items():
        n = (day - today).days
        ahead = f"{n} day{'s'[:n != 1]} ahead"
        when, now = f"{day:%b} {day.day}, {day.year}", f"today is {today:%b} {today.day}, {today.year}"
        out.append({"feature": f, "kind": "passed", "citations": due[f][1] if f in due else [],
                    "what": f"The AI wrote that {when} has passed. It is still {ahead} ({now}), so that wording was corrected. "
                            "Check anything it concluded from it." if all(x[4] for x in hits) else
                            f"The answer says {when} has passed. It is still {ahead}: {now}."})
    return out


def against_today(days: set[str], today: date) -> str:
    """The dates in a prompt's check results, each with its distance from today."""
    rows = []
    for x in sorted(filter(None, days)):
        n = (date.fromisoformat(x) - today).days
        rows.append(f"{x}: " + ("today" if n == 0 else f"{abs(n)} day{'s'[:abs(n) != 1]} " + ("ahead" if n > 0 else "ago")))
    return "\n".join(rows)
