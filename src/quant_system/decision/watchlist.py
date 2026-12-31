"""Display-only report for the user's Futu watchlist; it gates nothing and feeds no rule."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pandas as pd

from quant_system.decision.reports import DailyReportArtifacts, write_decision_table_report
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.technical import build_technical_features
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import (
    FutuMemberConfig,
    FutuWatchlistConfig,
    RotationLeadersConfig,
)

CHANGE_SESSIONS = (1, 5, 20)
SPARK_POINTS = 60
STALE_AFTER_SESSIONS = 1
NON_US_HOLIDAY_SESSIONS = 5  # extra lag: a non-US market can be closed for a week
HISTORY_DAYS = 460  # about 315 sessions: 252 plus room for the quality mask and holidays
GAP_WINDOWS = (*(n + 1 for n in CHANGE_SESSIONS), 50, 200, 252)  # rows each value spans
# shortcut: a ratio below this (e.g. 3:2 split) is missed and a real overnight move above it is
# a false positive for up to 252 rows; corporate-action data would be the upgrade.
PRICE_BREAK_RATIO = 1.8
_NON_US_SUFFIXES = (".HK", ".SZ", ".SS", ".T")
_NON_US_INDEXES = {"^N225", "^KS11", "^HSI"}


def is_approximate(yahoo_symbol: str | None) -> bool:
    """Non-US bars are stored on NYSE session dates only, so their windows are approximate."""
    symbol = (yahoo_symbol or "").upper()
    return symbol.endswith(_NON_US_SUFFIXES) or symbol in _NON_US_INDEXES


def run_watchlist_workflow(
    *,
    repository: ParquetRepository,
    database_path: Path,
    report_root: Path,
    futu_config: FutuWatchlistConfig,
    leaders: RotationLeadersConfig,
    as_of: date,
    context_prices_status: str | None = None,
    watchlist_prices_status: str | None = None,
    run_id: UUID | None = None,
    generated_at_utc: datetime | None = None,
) -> tuple[dict[str, Any], DailyReportArtifacts]:
    """Read visible bars only (no critical-price gate: nothing here gates anything)."""
    run_id = run_id or uuid4()
    generated_at_utc = (generated_at_utc or datetime.now(UTC)).astimezone(UTC)
    clock = NyseSessionClock()
    cutoff = clock.available_at_utc(as_of)
    members = futu_config.members_by_code()
    symbols = tuple(sorted({m.yahoo_symbol.upper() for m in members.values() if m.yahoo_symbol}))
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        prices = analytics.query_price_history(
            symbols,
            start_date=as_of - timedelta(days=HISTORY_DAYS),
            end_date=as_of,
            cutoff_utc=cutoff,
        )
    rows = build_watchlist_rows(prices, futu_config, leaders.symbols, as_of=as_of, clock=clock)
    counts = {"member_rows": len(rows)}
    counts["price_break"] = sum(row["price_break_session"] is not None for row in rows)
    for status in ("ok", "stale", "insufficient_history", "no_mapping", "no_data"):
        counts[status] = sum(row["data_status"] == status for row in rows)
    report: dict[str, Any] = {
        "metadata": {
            "run_id": str(run_id),
            "as_of_session": as_of.isoformat(),
            "data_cutoff_utc": cutoff.isoformat(),
            "generated_at_utc": generated_at_utc.isoformat(),
            "context_prices_status": context_prices_status,
            "watchlist_prices_status": watchlist_prices_status,
            "source_sha256": futu_config.source_sha256,
            "futu_version": futu_config.version,
            "decision_scope": "DISPLAY_ONLY",
            "leader_review_warnings": list(leaders.stale_reviews(as_of)),
        },
        "counts": counts,
        "groups": [{"key": g.key, "name": g.name, "note": g.note} for g in futu_config.groups],
        "rows": rows,
    }
    artifacts = write_decision_table_report(
        report=report,
        rows=rows,
        report_root=report_root,
        as_of=as_of,
        run_id=run_id,
        stem="watchlist",
        title="Futu Watchlist",
    )
    return report, artifacts


def build_watchlist_rows(
    prices: pd.DataFrame,
    futu_config: FutuWatchlistConfig,
    leader_symbols: frozenset[str],
    *,
    as_of: date,
    clock: NyseSessionClock | None = None,
) -> list[dict[str, Any]]:
    clock = clock or NyseSessionClock()
    states = _symbol_states(prices, as_of=as_of, clock=clock)
    rows: list[dict[str, Any]] = []
    for group in futu_config.groups:
        for member in group.members:
            state = states.get(member.yahoo_symbol.upper()) if member.yahoo_symbol else None
            rows.append(_row(group.key, member, state, member.futu_code in leader_symbols))
    return rows


def latest_price_break(rows: pd.DataFrame) -> str | None:
    """Date of the last overnight break in one symbol's usable bars, sorted by session."""
    recent = rows.tail(252)  # the rows the averages and the 52-week high use
    step = recent["open"].astype(float) / recent["close"].astype(float).shift(1)
    breaks = recent.loc[(step >= PRICE_BREAK_RATIO) | (1 / step >= PRICE_BREAK_RATIO)]
    return None if breaks.empty else breaks["session_date_ny"].iloc[-1].date().isoformat()


def _symbol_states(
    prices: pd.DataFrame, *, as_of: date, clock: NyseSessionClock
) -> dict[str, dict[str, Any]]:
    if prices.empty:
        return {}
    frame = prices.loc[price_quality_mask(prices)].copy()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    frame = frame.loc[frame["session_date_ny"].dt.date <= as_of]
    if frame.empty:
        return {}
    features = build_technical_features(frame)
    states: dict[str, dict[str, Any]] = {}
    for symbol, group in features.groupby("symbol", sort=False):
        group = group.sort_values("session_date_ny")
        last = group.iloc[-1]
        last_session = last["session_date_ny"].date()
        lag = (
            0
            if last_session >= as_of
            else len(clock.calendar.sessions_in_range(last_session + timedelta(days=1), as_of))
        )
        # Masked bars can leave a window spanning months, so its mean / max would be wrong.
        approximate = is_approximate(str(symbol))
        gapped = {n for n in GAP_WINDOWS if _window_gap(group, n, approximate, clock)}
        states[str(symbol).upper()] = {
            "price_break": latest_price_break(group),
            "last_session": last_session,
            "lag": lag,
            "closes": group["close"].astype(float).to_list(),
            "gapped": gapped,
            "ma50": None if 50 in gapped else _number(last["ma50"]),
            "ma200": None if 200 in gapped else _number(last["ma200"]),
            "high_close_252": None if 252 in gapped else _number(last["high_close_252"]),
        }
    return states


def _window_gap(group: pd.DataFrame, n: int, approximate: bool, clock: NyseSessionClock) -> bool:
    """True when the last n rows skip too many NYSE sessions; non-US holidays get extra room."""
    if len(group) < n:
        return False
    first, last = group["session_date_ny"].iloc[-n].date(), group["session_date_ny"].iloc[-1].date()
    allowed = n // 20 + ((7 if n <= 21 else 12) if approximate else 0)
    return len(clock.calendar.sessions_in_range(first, last)) - n > allowed


def _row(
    group_key: str, member: FutuMemberConfig, state: dict[str, Any] | None, leader: bool
) -> dict[str, Any]:
    is_yield = member.kind == "yield"
    row: dict[str, Any] = {
        "group": group_key,
        "futu_code": member.futu_code,
        "yahoo_symbol": member.yahoo_symbol,
        "kind": member.kind,
        "name": member.name,
        "rotation_leader": leader,
        "approximate": is_approximate(member.yahoo_symbol),
        "change_unit": "bp" if is_yield else "pct",
        "last_session": None,
        "close": None,
        "change_1d": None,
        "change_5d": None,
        "change_20d": None,
        "ma50_state": None,
        "ma200_state": None,
        "dist_high_252_pct": None,
        "spark": [],
        "lag_sessions": None,
        "price_break_session": None,
        "data_status": "no_mapping" if member.yahoo_symbol is None else "no_data",
    }
    if state is None:
        return row
    closes = state["closes"]
    close = closes[-1]
    row.update(
        last_session=state["last_session"].isoformat(),
        close=round(close, 4),
        lag_sessions=state["lag"],
        spark=[round(value, 4) for value in closes[-SPARK_POINTS:]],
        ma50_state=_state(close, state["ma50"]),
        ma200_state=_state(close, state["ma200"]),
    )
    for n in CHANGE_SESSIONS:
        if len(closes) > n and n + 1 not in state["gapped"] and closes[-n - 1] > 0:
            base = closes[-n - 1]
            # ^TNX is quoted in percent, so a yield change is (difference) x 100 basis points.
            value = (close - base) * 100 if is_yield else (close / base - 1) * 100
            row[f"change_{n}d"] = round(value, 4)
    high = state["high_close_252"]
    if high and not is_yield:  # a percent distance means nothing for a yield level
        row["dist_high_252_pct"] = round((close / high - 1) * 100, 4)
    if member.kind in {"equity", "etf"}:  # other kinds can really gap this much
        row["price_break_session"] = state["price_break"]
    stale_after = STALE_AFTER_SESSIONS + (NON_US_HOLIDAY_SESSIONS if row["approximate"] else 0)
    if state["lag"] > stale_after:
        row["data_status"] = "stale"
    elif row["price_break_session"]:
        row["data_status"] = "price_break"
    elif any(state[key] is None for key in ("ma50", "ma200", "high_close_252")):
        row["data_status"] = "insufficient_history"
    else:
        row["data_status"] = "ok"
    return row


def _state(close: float, average: float | None) -> str | None:
    if average is None:
        return None
    return "above" if close >= average else "below"


def _number(value: object) -> float | None:
    return None if pd.isna(value) else float(value)
