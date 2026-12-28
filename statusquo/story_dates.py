"""Move the sample company's dates to the present.

The sample work happens Oct 5-30, 2026. A real Jira stamps its tickets with the day they were
loaded, so `jira fill` moves their dates forward by whole weeks. The other sources have to move
by the same amount, or the chat compares October meetings with December tickets. `db load` does
that when the real Jira is on:

    STATUSQUO_STORY_SHIFT_DAYS    a multiple of 7; `jira fill` says which. Weekdays stay true.

This touches sample data only. Synced sources carry their own dates and never pass through here.
Dates are moved wherever they appear: timestamps, "Nov 13", "November 13th", "November
thirteenth", "mid-November", and a bare "the thirteenth". Each keeps the style it was written in.
"""
from __future__ import annotations

import os
import re
from dataclasses import replace
from datetime import date, datetime, timedelta
from typing import Iterable
from zoneinfo import ZoneInfo

from .agent.checks import nearest
from .corpus import Evidence
from .jira.config import ConfigError
from .jira.config import enabled as jira_enabled

HOME = ZoneInfo("America/New_York")      # the company's clock: a 9:30 standup stays at 9:30 after the clocks change

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December"]
ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh",
            "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth",
            "twentieth", "twenty-first", "twenty-second", "twenty-third", "twenty-fourth", "twenty-fifth",
            "twenty-sixth", "twenty-seventh", "twenty-eighth", "twenty-ninth", "thirtieth", "thirty-first"]

_MONTH = "|".join(MONTHS) + "|Sept|" + "|".join(m[:3] for m in MONTHS if m != "May")
_WORD = "|".join(sorted((o.replace("-", "[- ]") for o in ORDINALS), key=len, reverse=True))
DATES = re.compile(
    r"(?P<stamp>\b\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?(?P<offset>[+-]\d\d:\d\d|Z)?)"
    r"|(?P<iso>\b\d{4}-\d\d-\d\d\b)"
    # "Nov 17 back in 1970" and "Nov 17, 1970" are history, not the story's calendar
    rf"|\b(?P<month>{_MONTH})(?P<dot>\.?)\s+(?:(?P<num>\d{{1,2}})(?P<suffix>st|nd|rd|th)?|(?P<word>(?i:{_WORD})))\b"
    r"(?!,?\s+(?:back\s+)?(?:in\s+)?(?:19|20)\d\d\b)"
    rf"|(?P<part>\b(?:early|mid|late)-)?\b(?P<alone>{'|'.join(m for m in MONTHS if m not in ('March', 'May'))})\b"
    r"(?!\.?\s+\d)"
    # "the thirteenth." is a day; "the third floor" is not
    rf"|(?P<the>\bthe\s+)(?P<bare>(?i:{_WORD}))(?=[.,?!;]|$)", re.M)


def shift_from_env(jira: bool | None = None) -> timedelta:
    """jira: whether the real Jira is on; left out, STATUSQUO_JIRA says."""
    raw = os.environ.get("STATUSQUO_STORY_SHIFT_DAYS", "").strip()
    if not (jira_enabled() if jira is None else jira) or not raw:
        return timedelta(0)              # without the real Jira nothing moves: the evals need the original dates
    if not raw.isdigit() or int(raw) % 7:
        raise ConfigError(f"STATUSQUO_STORY_SHIFT_DAYS is {raw!r}: it must be a whole number of weeks in days, like 56")
    return timedelta(days=int(raw))


def move_stamp(at: str, shift: timedelta) -> str:
    """An ISO date or datetime, moved. The hour on the wall stays the same."""
    if not at or not shift:
        return at
    if "T" not in at:
        return str(date.fromisoformat(at) + shift)
    t = datetime.fromisoformat(at)
    if t.tzinfo:
        t = t.astimezone(HOME)
    out = t.replace(tzinfo=None) + shift
    out = out.replace(tzinfo=HOME) if t.tzinfo else out
    return out.isoformat(timespec="minutes" if re.fullmatch(r"[^T]+T\d\d:\d\d([+-].*|Z)?", at) else "seconds")


def _suffix(n: int) -> str:
    return "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")


def _month(new: date, old: str) -> str:
    full = MONTHS[new.month - 1]
    return full if old in MONTHS else full[:3]


def _day_word(d: date, old: str) -> str:
    w = ORDINALS[d.day - 1]
    return w.capitalize() if old[0].isupper() else w


def move_text(text: str, said: date, shift: timedelta, targets: Iterable[date] = ()) -> str:
    """`said` is the day the text was written; `targets` the launch dates "the December date" can mean."""
    if not shift:
        return text
    targets = sorted(targets)

    def one(m: re.Match) -> str:
        if m["stamp"]:
            return move_stamp(m["stamp"], shift)
        if m["iso"]:
            return move_stamp(m["iso"], shift)
        if m["month"]:
            mon = [x[:3] for x in MONTHS].index(m["month"][:3]) + 1
            old = nearest(mon, int(m["num"]) if m["num"] else _ordinal(m["word"]), said)
            if not old:
                return m[0]
            new = old + shift
            day = _day_word(new, m["word"]) if m["word"] else f"{new.day}{_suffix(new.day) if m['suffix'] else ''}"
            return f"{_month(new, m['month'])}{m['dot']} {day}"
        if m["alone"]:
            mon = MONTHS.index(m["alone"]) + 1
            new = next((d for d in targets if d.month == mon), nearest(mon, 15, said)) + shift
            part = ("early-" if new.day <= 10 else "mid-" if new.day <= 20 else "late-") if m["part"] else ""
            return part + MONTHS[new.month - 1]
        n = _ordinal(m["bare"])          # the next such day after it was said
        d = next(d for i in range(62) if (d := said + timedelta(days=i)).day == n)
        return m["the"] + _day_word(d + shift, m["bare"])

    return DATES.sub(one, text)


def _ordinal(word: str) -> int:
    return ORDINALS.index(word.lower().replace(" ", "-")) + 1


def move_evidence(e: Evidence, shift: timedelta, targets: dict[str, date]) -> Evidence:
    """The same item, `shift` later. `targets`: launch date by feature."""
    if not shift:
        return e
    said, mine = date.fromisoformat(e.at[:10]), [targets[f] for f in e.scope if f in targets]
    return replace(e, at=move_stamp(e.at, shift), title=move_text(e.title, said, shift, mine),
                   text=move_text(e.text, said, shift, mine))
