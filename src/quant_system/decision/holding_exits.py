"""Exit rules for holdings that do not follow the Buy-the-Dip plan.

Days are exchange sessions: indicators are prepared on the bars that exist, then the bars from
entry to as_of are aligned to the calendar, a missing day being a bar nothing can be judged on.
Every verdict is judged at the close through `native_exit`.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import Bars, native_exit
from quant_system.backtest.workflow import load_feature_history
from quant_system.decision.journal import OpenPosition, recorded_date_ny
from quant_system.decision.panic_scan import _mixed_basis
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import PriceDataBlocked
from quant_system.storage.parquet import ParquetRepository
from quant_system.strategy import daily_loop
from quant_system.strategy.config import TrendPullbackConfig

CASH_SYMBOLS = ("SGOV", "BIL")
LEVERAGED_MAX_SESSIONS = 5  # the entry session is day 1
BACKFILL_NOTE = "补录前触发，未核实"  # noqa: RUF001
_ACTIONS = {"stop": "EXIT_STOP", "trail": "EXIT_TRAIL", "time": "EXIT_TIME"}
_REASONS = {"stop": "stop_broken", "trail": "trail_broken", "time": "max_sessions_reached"}


def fill_session(filled: datetime) -> pd.Timestamp:
    """First session whose close comes after the fill: day 1, and when its stop takes effect."""
    day = pd.Timestamp(filled).tz_convert("America/New_York").date()
    clock = NyseSessionClock()
    first = clock.calendar.date_to_session(day, direction="next")
    if first.date() == day and filled >= clock.session_close_utc(day):
        first = clock.calendar.next_session(first)
    return first


def sessions_since_entry(position: OpenPosition, as_of: date) -> pd.DatetimeIndex:
    calendar = NyseSessionClock().calendar
    first = fill_session(position.entry_time_utc)
    if first > pd.Timestamp(as_of):
        return pd.DatetimeIndex([])
    return calendar.sessions_in_range(first, as_of)


def load_session_bars(
    *,
    repository: ParquetRepository,
    database_path: Path,
    symbol: str,
    sessions: pd.DatetimeIndex,
    as_of: date,
    cfg: TrendPullbackConfig,
) -> tuple[Bars | None, str | None]:
    """One row per session with atr14, and why the loaded prices mix split bases, if they do.

    Bars are None when there is nothing usable to load.
    """
    if sessions.empty:  # nothing to judge yet, but today's data must still be checked
        sessions = pd.DatetimeIndex([as_of])
    try:
        features = load_feature_history(
            repository=repository,
            database_path=database_path,
            symbols=(symbol,),
            benchmark_symbol=cfg.benchmark_symbol,
            start=sessions[0].date(),
            end=as_of,
            critical_gap_policy="block_historical",
        )
    except (PriceDataBlocked, ValueError):
        return None, None
    if features.empty or symbol not in set(features["symbol"]):
        return None, None
    features = features[features["symbol"] == symbol]
    # the whole loaded window (warmup included) feeds the indicators, so all of it must agree
    loaded = NyseSessionClock().calendar.sessions_in_range(features["session_date_ny"].min(), as_of)
    mixed = _mixed_basis(features, as_of, lookback_sessions=len(loaded)).get(symbol)
    frame = daily_loop.prepare_frame(features, cfg)
    aligned = frame.set_index("session_date_ny").reindex(sessions)
    return Bars.from_frame(aligned.rename_axis("session_date_ny").reset_index()), mixed


def cash_check(position: OpenPosition, *, close: float | None) -> dict[str, Any]:
    missing = close is None
    return _result(
        "cash",
        "REVIEW_MISSING_PLAN" if missing else "HOLD",
        "missing_price_bar" if missing else "cash_no_exit_check",
        close=close,
    )


def core_check(position: OpenPosition, *, close: float | None) -> dict[str, Any]:
    """Index base holdings have no exit rule; only a missing price needs a look."""
    missing = close is None
    return _result(
        "core",
        "REVIEW_MISSING_PLAN" if missing else "HOLD",
        "missing_price_bar" if missing else "core_no_exit_check",
        close=close,
    )


def trail_check(
    position: OpenPosition, bars: Bars | None, *, as_of: date, cfg: TrendPullbackConfig
) -> dict[str, Any]:
    """Ratcheted ATR trail from entry; a recorded stop counts from its own fill's session."""
    sessions = sessions_since_entry(position, as_of)
    close, judged = None, np.zeros(len(sessions), bool)
    if bars is not None:
        judged = bars.valid & np.isfinite(bars.atr14)
        if bars.dates[-1].date() == as_of and judged[-1]:
            close = float(bars.c[-1])
    unchecked = [d.date() for d, ok in zip(sessions, judged, strict=False) if not ok]
    unchecked = [d for d in unchecked if d < as_of]
    common = {"close": close, "max_sessions": cfg.max_hold}
    if not position.stops:
        return _result("trail", "REVIEW_MISSING_PLAN", "missing_stop", **common)
    stops = [(fill_session(filled), stop) for filled, stop in position.stops]
    j, why, line = (None, None, math.nan)
    if bars is not None and len(sessions):
        floors = [max((s for on, s in stops if on <= d), default=math.nan) for d in sessions]
        j, why, line = native_exit(bars, 0, np.array(floors), cfg)
    # without a usable bar the line still includes every stop in effect
    cutoff = max(pd.Timestamp(as_of), fill_session(position.entry_time_utc))
    line = float(np.fmax(line, max((s for on, s in stops if on <= cutoff), default=math.nan)))
    common["stop_line"] = line if math.isfinite(line) else None
    if close is not None and math.isfinite(line):
        common["distance_pct"] = 100 * (close - line) / close
    if j is not None:
        day = sessions[j].date()
        return _result(
            "trail",
            _ACTIONS[why],
            f"{_REASONS[why]}:{day}",
            unchecked=[d for d in unchecked if d < day],
            notes=[BACKFILL_NOTE] if day < recorded_date_ny(position) else [],
            **common,
        )
    action, reason = "HOLD", "exit_rules_not_triggered"
    if close is None:
        action, reason = "REVIEW_MISSING_PLAN", "missing_price_bar"
    return _result("trail", action, reason, unchecked=unchecked, **common)


def leveraged_check(
    position: OpenPosition,
    underlying_bars: Bars | None,
    *,
    underlying: str,
    stop: float | None,
    close: float | None,
    as_of: date,
    cfg: TrendPullbackConfig,
    problem: str | None = None,
) -> dict[str, Any]:
    """Underlying closes below the signal stop, or the session cap; the product chart is unused."""
    sessions = sessions_since_entry(position, as_of)
    if problem is not None:  # S and the underlying prices cannot be compared; only time counts
        underlying_bars, stop_line = None, None
    else:
        stop_line = stop
    window = sessions[:LEVERAGED_MAX_SESSIONS]
    usable = np.zeros(len(sessions), bool) if underlying_bars is None else underlying_bars.valid
    today_usable = (
        underlying_bars is not None
        and underlying_bars.dates[-1].date() == as_of
        and bool(usable[-1])
    )
    hit = None
    if underlying_bars is not None and stop is not None:
        head = Bars(
            window,
            *(
                values[: len(window)]
                for values in (
                    underlying_bars.o,
                    underlying_bars.h,
                    underlying_bars.l,
                    underlying_bars.c,
                )
            ),
            np.ones(len(window)),
            usable[: len(window)],
        )
        # an infinitely wide trail leaves only the stop; time is judged below without prices
        rule = cfg.model_copy(update={"trail_atr": math.inf, "max_hold": LEVERAGED_MAX_SESSIONS})
        j, why, _ = native_exit(head, 0, stop, rule)
        hit = (j, "stop") if why == "stop" else None
    if hit is None and len(sessions) >= LEVERAGED_MAX_SESSIONS:
        hit = (LEVERAGED_MAX_SESSIONS - 1, "time")
    unchecked = [d.date() for d, ok in zip(window, usable, strict=False) if not ok]
    common = {
        "close": close,
        "max_sessions": LEVERAGED_MAX_SESSIONS,
        "stop_line": stop_line,
        "stop_symbol": underlying,
    }
    if stop is not None and today_usable:
        last = float(underlying_bars.c[-1])
        common["distance_pct"] = 100 * (last - stop) / last
    if hit is not None:
        j, why = hit
        day = sessions[j].date()
        notes = [BACKFILL_NOTE] if day < recorded_date_ny(position) else []
        if stop is None:
            notes.append("缺止损记录")
        if problem is not None:
            notes.append(problem)
        if close is None or (problem is None and not today_usable):
            notes.append("缺当天行情")
        return _result(
            "leveraged",
            _ACTIONS[why],
            f"{_REASONS[why]}:{day}",
            unchecked=[d for d in unchecked if d < min(day, as_of)],
            notes=notes,
            **common,
        )
    action, reason = "HOLD", "exit_rules_not_triggered"
    if problem is not None:
        action, reason = "REVIEW_MISSING_PLAN", problem
    elif stop is None:
        action, reason = "REVIEW_MISSING_PLAN", "missing_signal_stop"
    elif close is None:
        action, reason = "REVIEW_MISSING_PLAN", "missing_price_bar"
    elif not today_usable:
        action, reason = "REVIEW_MISSING_PLAN", "missing_underlying_bar"
    return _result(
        "leveraged", action, reason, unchecked=[d for d in unchecked if d < as_of], **common
    )


def _result(
    rule: str,
    action: str,
    reason: str,
    *,
    close: float | None,
    max_sessions: int | None = None,
    stop_line: float | None = None,
    stop_symbol: str | None = None,
    distance_pct: float | None = None,
    unchecked: list[date] | None = None,
    notes: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "exit_rule": rule,
        "recommended_action": action,
        "primary_reason": reason,
        "close": close,
        "max_sessions": max_sessions,
        "stop_line": stop_line,
        "stop_symbol": stop_symbol,
        "distance_pct": distance_pct,
        "unchecked": unchecked or [],
        "notes": "；".join(notes or []),  # noqa: RUF001
    }

