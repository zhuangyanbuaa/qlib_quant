"""Monthly US equity option expirations from the XNYS exchange calendar (pure)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

import exchange_calendars as xcals

CALENDAR_START = "2006-01-01"
CALENDAR_END = "2030-12-31"
RULE = "third_friday_prev_session"


@dataclass(frozen=True)
class OptionExpiration:
    month: str
    expiration_date: date
    rule: str = RULE
    rule_verified: bool = False


@lru_cache(maxsize=1)
def _sessions() -> frozenset[date]:
    cal = xcals.get_calendar("XNYS", start=CALENDAR_START, end=CALENDAR_END)
    return frozenset(d.date() for d in cal.sessions)


def _third_friday(year: int, month: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(4 - first.weekday()) % 7 + 14)


def monthly_expirations(start: date, end: date) -> list[OptionExpiration]:
    """Expirations for every month touched by ``start``..``end`` (inclusive), ascending."""
    lo, hi = date.fromisoformat(CALENDAR_START), date.fromisoformat(CALENDAR_END)
    if start > end:
        raise ValueError("start must not be after end")
    if start < lo or end > hi:
        raise ValueError(f"range {start}..{end} outside calendar {lo}..{hi}")
    sessions = _sessions()
    out: list[OptionExpiration] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        d = _third_friday(y, m)
        while d not in sessions:
            d -= timedelta(days=1)
        out.append(OptionExpiration(f"{y:04d}-{m:02d}", d))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out
