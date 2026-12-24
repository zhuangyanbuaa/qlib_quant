"""Shared daily price gates for historical and current decisions."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import numpy as np
import pandas as pd

from quant_system.domain.clocks import NyseSessionClock

CORE_PRICE_SYMBOLS = ("SPY", "QQQ")


class PriceDataBlocked(RuntimeError):
    """Critical price failure with a machine-readable downstream gate."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        super().__init__("; ".join(report["blocked_reasons"]))


def price_quality_mask(frame: pd.DataFrame) -> pd.Series:
    """Check bar integrity and explicit stale/blocked metadata, retaining lineage."""
    valid = pd.Series(True, index=frame.index)
    if "quality_flags" in frame:
        quality_flags = frame["quality_flags"].map(
            lambda flags: [] if pd.api.types.is_scalar(flags) and pd.isna(flags) else list(flags)
        )
    if "is_stale" in frame:
        stale = frame["is_stale"].fillna(True).astype(bool)
        if "quality_flags" in frame:
            # Migration marked whole old files as stale; it says nothing about the bar itself.
            stale &= ~quality_flags.map(lambda flags: "stale_at_migration" in flags)
        valid &= ~stale
    if "price_quality_pass" in frame:
        valid &= frame["price_quality_pass"].fillna(False).astype(bool)
    columns = [name for name in ("open", "high", "low", "close", "volume") if name in frame]
    if columns:
        values = frame[columns].apply(pd.to_numeric, errors="coerce")
        valid &= pd.Series(np.isfinite(values).all(axis=1), index=frame.index)
        for name in ("open", "high", "low", "close"):
            if name in values:
                valid &= values[name] > 0
        if "volume" in values:
            valid &= values["volume"] >= 0
        if {"open", "high", "low", "close"} <= set(values):
            valid &= values["low"] <= values[["open", "close"]].min(axis=1)
            valid &= values["high"] >= values[["open", "close"]].max(axis=1)
            valid &= values["low"] <= values["high"]
    if "quality_flags" in frame:
        valid &= quality_flags.map(
            lambda flags: (
                not any(
                    str(flag) == "quality_blocked" or str(flag).startswith("invalid_")
                    for flag in flags
                )
            )
        )
    return valid


def critical_symbols(benchmark_symbol: str) -> tuple[str, ...]:
    return tuple(sorted({*CORE_PRICE_SYMBOLS, benchmark_symbol.upper()}))


def require_critical_prices(
    frame: pd.DataFrame,
    *,
    session: date,
    benchmark_symbol: str = "QQQ",
    clock: NyseSessionClock | None = None,
) -> dict[str, Any]:
    """Block when a critical symbol lacks a reliable, visible bar for the session."""
    clock = clock or NyseSessionClock()
    cutoff = clock.available_at_utc(session)
    symbols = critical_symbols(benchmark_symbol)
    reasons: list[str] = []
    latest: dict[str, str | None] = {}
    for symbol in symbols:
        rows = frame.loc[frame["symbol"] == symbol] if "symbol" in frame else pd.DataFrame()
        if not rows.empty and "available_at_utc" in rows:
            rows = rows.loc[pd.to_datetime(rows["available_at_utc"], utc=True) <= cutoff]
        latest[symbol] = (
            str(pd.to_datetime(rows["session_date_ny"]).max().date()) if not rows.empty else None
        )
        today = (
            rows.loc[pd.to_datetime(rows["session_date_ny"]).dt.date == session]
            if not rows.empty
            else rows
        )
        if today.empty:
            reasons.append(f"critical_price_not_current:{symbol}:{session}")
        elif not price_quality_mask(today).all():
            reasons.append(f"critical_price_unreliable:{symbol}:{session}")
    report = {
        "status": "BLOCKED" if reasons else "SUCCESS",
        "signal_session": session.isoformat(),
        "data_cutoff_utc": cutoff.isoformat(),
        "critical_symbols": list(symbols),
        "latest_sessions": latest,
        "blocked_reasons": reasons,
    }
    if reasons:
        raise PriceDataBlocked(report)
    return report


def critical_gap_sessions(
    frame: pd.DataFrame,
    sessions,
    *,
    benchmark_symbol: str = "QQQ",
    clock: NyseSessionClock | None = None,
) -> set[date]:
    """Sessions where `require_critical_prices` would block, computed in one grouped pass."""
    clock = clock or NyseSessionClock()
    sessions = list(sessions)
    symbols = critical_symbols(benchmark_symbol)
    if frame.empty or "symbol" not in frame:
        return set(sessions)
    rows = frame.loc[frame["symbol"].isin(symbols)]
    day = pd.to_datetime(rows["session_date_ny"]).dt.date
    keep = day.isin(set(sessions))
    rows, day = rows.loc[keep], day.loc[keep]
    if "available_at_utc" in rows:
        cutoff = pd.to_datetime(day.map({s: clock.available_at_utc(s) for s in sessions}), utc=True)
        visible = pd.to_datetime(rows["available_at_utc"], utc=True) <= cutoff
        rows, day = rows.loc[visible], day.loc[visible]
    if rows.empty:
        return set(sessions)
    passed = price_quality_mask(rows).groupby([rows["symbol"].to_numpy(), day.to_numpy()]).all()
    good = set(passed[passed].index)
    return {s for s in sessions if any((sym, s) not in good for sym in symbols)}


def split_basis_mismatches(
    latest: pd.DataFrame,
    lookback_sessions: int = 30,
    *,
    as_of: date | None = None,
    clock: NyseSessionClock | None = None,
) -> dict[str, date]:
    """Find recent splits whose earlier history is still on the pre-split price basis.

    `latest` holds the newest version of each (symbol, session). Windows are counted in NYSE
    sessions anchored on `as_of` (default: newest session in `latest`). A split bar s (factor
    k != 1) within the last `lookback_sessions` sessions before `as_of` is a mismatch when any
    adjacent close pair inside [s - lookback_sessions, s] has prev/close within 20% of k:
    overlap refreshes can move the old/new basis seam before s.
    shortcut: a real one-day move near k within 30 sessions of a split is a false positive,
    it disappears when the window expires.
    """
    if latest.empty:
        return {}
    clock = clock or NyseSessionClock()
    frame = latest.assign(_session=pd.to_datetime(latest["session_date_ny"]).dt.date)
    frame = frame.sort_values(["symbol", "_session"])
    as_of = as_of or frame["_session"].max()
    start = as_of - timedelta(days=3 * lookback_sessions + 30)
    sessions = [t.date() for t in clock.calendar.sessions_in_range(start, as_of)]
    position = {session: index for index, session in enumerate(sessions)}
    earliest_split = sessions[max(0, len(sessions) - 1 - lookback_sessions)]
    hits: dict[str, date] = {}
    for symbol, rows in frame.groupby("symbol"):
        rows = rows.reset_index(drop=True)
        ratio = rows["close"].shift(1) / rows["close"]
        for index in rows.index[
            (rows["split_factor"] != 1.0) & (rows["_session"] >= earliest_split)
        ]:
            split_session = rows.at[index, "_session"]
            if split_session not in position:
                continue
            window_start = sessions[max(0, position[split_session] - lookback_sessions)]
            # A pair belongs to the window when both of its bars do; row 0 has no previous bar.
            in_window = (rows["_session"] > window_start) & (rows["_session"] <= split_session)
            k = float(rows.at[index, "split_factor"])
            if (((ratio - k).abs() <= 0.2 * k) & in_window & (rows.index > 0)).any():
                hits[str(symbol)] = split_session
    return hits
