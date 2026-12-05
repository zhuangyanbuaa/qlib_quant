"""Earnings reaction days and the shared earnings blackout (scan and backtest).

All windows are measured in NYSE trading sessions. Only records whose
``available_at_utc`` is at or before the cutoff are used.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from functools import lru_cache
from zoneinfo import ZoneInfo

import exchange_calendars as xcals

PERIOD = 63  # sessions between quarterly reports
LEAD = 3  # window opens this many sessions before the estimate (plus tolerance)
CAP = 20  # hard upper bound after the estimate; also the dedupe span of one report
CALENDAR_START = "2006-01-01"
CALENDAR_END = "2030-12-31"
_NY = ZoneInfo("America/New_York")


class EarningsStatus(StrEnum):
    CLEAR = "clear"
    BLOCKED = "blocked"
    UNKNOWN = "earnings_unknown"  # no known report: tagged needs_earnings_date, not executable
    ETF_EXEMPT = "etf_exempt"


_EXECUTABLE = frozenset({EarningsStatus.CLEAR, EarningsStatus.ETF_EXEMPT})  # whitelist


@dataclass(frozen=True)
class EarningsGate:
    status: EarningsStatus
    executable: bool
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class EarningsGateSeries:
    """Batch result: ``status[i]`` / ``executable[i]`` belong to ``fill_sessions[i]``."""

    status: list[EarningsStatus]
    executable: list[bool]


def _gate(status: EarningsStatus) -> EarningsGate:
    tags = ("needs_earnings_date",) if status is EarningsStatus.UNKNOWN else ()
    return EarningsGate(status, status in _EXECUTABLE, tags)


@lru_cache(maxsize=1)
def _calendar():
    return xcals.get_calendar("XNYS", start=CALENDAR_START, end=CALENDAR_END)


@lru_cache(maxsize=1)
def _sessions() -> tuple[tuple[date, ...], dict[date, int]]:
    days = tuple(d.date() for d in _calendar().sessions)
    return days, {d: i for i, d in enumerate(days)}


@lru_cache(maxsize=1)
def _closes() -> dict[date, datetime]:
    """Actual close per session in UTC (13:00 local on early-close days)."""
    return {ts.date(): c.to_pydatetime() for ts, c in _calendar().closes.items()}


def session_position(day: date) -> int:
    """Calendar position of an NYSE session; ValueError when `day` is not one."""
    _, index = _sessions()
    if day not in index:
        raise ValueError(
            f"{day} is not an NYSE session within {CALENDAR_START}..{CALENDAR_END}"
        )
    return index[day]


def reaction_day(accepted_at_utc: datetime) -> date:
    """Session in which the market first reacts to a filing accepted at this time."""
    local = accepted_at_utc.astimezone(_NY).date()
    days, index = _sessions()
    if not days[0] <= local <= days[-1]:
        raise ValueError(f"{local} is outside the calendar {CALENDAR_START}..{CALENDAR_END}")
    # Before the actual close (pre-market or intraday) of a session: same day. At/after the
    # close, or on a weekend/holiday: the next session strictly after.
    if local in index and accepted_at_utc < _closes()[local]:
        return local
    nxt = bisect_left(days, local)
    if nxt < len(days) and days[nxt] == local:
        nxt += 1
    if nxt >= len(days):
        raise ValueError(f"no session after {local} within {CALENDAR_END}")
    return days[nxt]


@dataclass(frozen=True)
class EarningsEvent:
    reaction_day: date
    available_at_utc: datetime


def load_earnings_events(repository, symbol: str) -> tuple[EarningsEvent, ...]:
    """EARNINGS company events for one symbol (latest fetch wins per event_id)."""
    latest: dict[str, dict] = {}
    for row in repository.read_company_events().to_pylist():
        if row["symbol"] != symbol.upper() or row["event_type"] != "EARNINGS":
            continue
        old = latest.get(row["event_id"])
        if old is None or row["fetched_at_utc"] > old["fetched_at_utc"]:
            latest[row["event_id"]] = row
    return tuple(
        sorted(
            (
                EarningsEvent(reaction_day(r["accepted_at_utc"]), r["available_at_utc"])
                for r in latest.values()
            ),
            key=lambda e: (e.reaction_day, e.available_at_utc),
        )
    )


def _anchors(positions: Sequence[int]) -> list[int]:
    """One E per report: of reports within CAP sessions of the kept one, only the first."""
    kept: list[int] = []
    for p in sorted(positions):
        if not kept or p - kept[-1] > CAP:
            kept.append(p)
    return kept


def _decide(anchors: Sequence[int], fi: int, tolerance: int) -> EarningsStatus:
    """Blackout status for session position ``fi`` given sorted, deduplicated anchors."""
    i = bisect_right(anchors, fi)
    if i == 0:
        return EarningsStatus.UNKNOWN
    base = anchors[i - 1]  # E_last; a newer E (<= fi) would already be E_last
    if base == fi:
        return EarningsStatus.BLOCKED
    while True:
        estimate = base + PERIOD
        if fi < estimate - LEAD - tolerance:
            return EarningsStatus.CLEAR
        if fi <= estimate + CAP:
            return EarningsStatus.BLOCKED
        base = estimate  # cap reached without a new E: roll to the next cycle


@dataclass(frozen=True)
class ManualEarnings:
    """Human-entered reaction day E (raw/earnings_schedule); window is [E-3, E]."""

    reaction_day: date
    available_at_utc: datetime


def load_manual_earnings(repository, symbol: str) -> tuple[ManualEarnings, ...]:
    return tuple(
        sorted(
            (
                ManualEarnings(r["reaction_date"], r["available_at_utc"])
                for r in repository.read_earnings_schedule().to_pylist()
                if r["symbol"] == symbol.upper()
            ),
            key=lambda m: (m.reaction_day, m.available_at_utc),
        )
    )


def _manual_decision(visible: Sequence[int], fi: int) -> EarningsStatus | None:
    """Manual verdict, or None to fall back to the estimate.

    Only records with E >= fi count (a passed E is expired) and E within one PERIOD of fi
    (a far-future date must not silence the estimate for the nearer report). Any window
    [E-3, E] containing fi blocks; shortcut: an amended date does not retire the old one.
    """
    live = [e for e in visible if 0 <= e - fi <= PERIOD]
    if not live:
        return None
    return (
        EarningsStatus.BLOCKED if any(e - LEAD <= fi for e in live) else EarningsStatus.CLEAR
    )


def _is_etf(symbol: str, etf_symbols: Collection[str]) -> bool:
    return symbol.upper() in {s.upper() for s in etf_symbols}


def earnings_blackout(
    symbol: str,
    fill_session: date,
    cutoff_utc: datetime,
    *,
    events: Sequence[EarningsEvent],
    etf_symbols: Collection[str] = (),
    tolerance: int = 5,
    manual: Sequence[ManualEarnings] = (),
) -> EarningsGate:
    """Gate for ordering on ``fill_session``; only CLEAR and ETF_EXEMPT are executable.

    A live manual record visible at the cutoff takes priority over the 8-K based estimate.
    """
    if _is_etf(symbol, etf_symbols):
        return _gate(EarningsStatus.ETF_EXEMPT)
    fi = session_position(fill_session)
    cutoff = cutoff_utc.astimezone(UTC)
    anchors = _anchors(
        [session_position(e.reaction_day) for e in events if e.available_at_utc <= cutoff]
    )
    verdict = _manual_decision(
        [session_position(m.reaction_day) for m in manual if m.available_at_utc <= cutoff], fi
    )
    estimate = _decide(anchors, fi, tolerance)
    gate = _gate(verdict or estimate)
    if verdict is EarningsStatus.CLEAR and estimate is EarningsStatus.BLOCKED:
        return EarningsGate(gate.status, gate.executable, (*gate.tags, "manual_overrides_estimate"))
    return gate


def earnings_blackout_series(
    symbol: str,
    fill_sessions: Sequence[date],
    cutoffs_utc: Sequence[datetime],
    *,
    events: Sequence[EarningsEvent],
    etf_symbols: Collection[str] = (),
    tolerance: int = 5,
    manual: Sequence[ManualEarnings] = (),
) -> EarningsGateSeries:
    """Incremental batch version: sessions and cutoffs must be non-decreasing (as in a backtest).

    Events are admitted once, in availability order; the anchor list is rebuilt only when
    a new event becomes visible (shortcut: O(n) rebuild per event, n is ~60 per symbol).
    """
    if len(fill_sessions) != len(cutoffs_utc):
        raise ValueError("fill_sessions and cutoffs_utc must align")
    if _is_etf(symbol, etf_symbols):
        n = len(fill_sessions)
        return EarningsGateSeries([EarningsStatus.ETF_EXEMPT] * n, [True] * n)
    pending = sorted(
        (e.available_at_utc.astimezone(UTC), session_position(e.reaction_day)) for e in events
    )
    pending_manual = sorted(
        (m.available_at_utc.astimezone(UTC), session_position(m.reaction_day)) for m in manual
    )
    visible_manual: list[int] = []
    next_manual = 0
    visible: list[int] = []
    anchors: list[int] = []
    nxt = 0
    status: list[EarningsStatus] = []
    prev_fi, prev_cut = -1, None
    for session, cutoff in zip(fill_sessions, cutoffs_utc, strict=True):
        fi, cut = session_position(session), cutoff.astimezone(UTC)
        if fi < prev_fi or (prev_cut is not None and cut < prev_cut):
            raise ValueError("fill_sessions and cutoffs_utc must be non-decreasing")
        prev_fi, prev_cut = fi, cut
        grew = False
        while nxt < len(pending) and pending[nxt][0] <= cut:
            insort(visible, pending[nxt][1])
            nxt += 1
            grew = True
        if grew:
            anchors = _anchors(visible)
        while next_manual < len(pending_manual) and pending_manual[next_manual][0] <= cut:
            visible_manual.append(pending_manual[next_manual][1])
            next_manual += 1
        status.append(_manual_decision(visible_manual, fi) or _decide(anchors, fi, tolerance))
    return EarningsGateSeries(status, [s in _EXECUTABLE for s in status])


def cik_map(repository, cutoff_utc: datetime | None = None) -> dict[str, str]:
    """Latest symbol -> 10-digit CIK from raw/reference_cik visible at the cutoff."""
    cutoff = (cutoff_utc or datetime.now(UTC)).astimezone(UTC)
    best: dict[str, tuple[datetime, str]] = {}  # deterministic: newest, then highest CIK
    for row in repository.read_reference_cik().to_pylist():
        if row["available_at_utc"] > cutoff:
            continue
        symbol = row["symbol"].upper().replace(".", "-")
        key = (row["available_at_utc"], row["cik"])
        if symbol not in best or key > best[symbol]:
            best[symbol] = key
    return {symbol: cik for symbol, (_, cik) in best.items()}


def cik_for(repository, symbol: str, cutoff_utc: datetime | None = None) -> str | None:
    return cik_map(repository, cutoff_utc).get(symbol.upper().replace(".", "-"))
