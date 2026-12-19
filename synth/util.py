"""Small shared helpers: deterministic RNG, working-day calendar, JSON IO."""
from __future__ import annotations

import hashlib
import json
import random
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

# Oct 2026 is EDT (UTC-4) for the whole window; DST ends Nov 1.
TZ = timezone(timedelta(hours=-4))
START = date(2026, 10, 5)  # Monday, day 1
N_DAYS = 20


def rng(seed: int, *salt: object) -> random.Random:
    """A Random seeded from the global seed plus a salt, so layers don't share streams."""
    h = hashlib.sha256(repr((seed, *salt)).encode()).hexdigest()
    return random.Random(int(h[:16], 16))


def day_to_date(day: int) -> date:
    """Working day number (1-based, Mon-Fri) to a calendar date. Works past day 20 too."""
    if day < 1:
        raise ValueError(day)
    d, n = START, 1
    while n < day:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return d


def date_to_day(d: date) -> int:
    n, cur = 1, START
    if d < START:
        raise ValueError(d)
    while cur < d:
        cur += timedelta(days=1)
        if cur.weekday() < 5:
            n += 1
    return n


def ts(day: int, hh: int, mm: int = 0, ss: int = 0) -> str:
    return datetime.combine(day_to_date(day), time(hh, mm, ss), TZ).isoformat()


def iso(d: date) -> str:
    return d.isoformat()


def short_hash(*parts: object, n: int = 7) -> str:
    return hashlib.sha1(repr(parts).encode()).hexdigest()[:n]


def content_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=False, ensure_ascii=False) + "\n")


def read_json(path: Path) -> Any:
    return json.loads(path.read_text())
