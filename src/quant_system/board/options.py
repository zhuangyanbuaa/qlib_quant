"""Options board (D-O4 / D-O5): ATM IV, earnings implied move and own-history IV rank.

Display only. Pure metric functions work on the raw rows of one run for one
(symbol, quote_session, expiry, purpose); the reader (``query_option_quotes``) already
guarantees that rows never mix runs. A missing or empty latest run is ``missing``.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.percentile import trailing_percentile
from quant_system.storage.duckdb import DuckDBAnalytics

PURPOSE_ATM = "atm_30d"
PURPOSE_POST_EARNINGS = "post_earnings"
MAX_SPREAD_FRACTION = 0.5
IV_MIN, IV_MAX = 0.01, 3.0
ATM_BAND = 0.025
HISTORY_SESSIONS = 252
HISTORY_MIN = 200
MARKER_LOOKBACK_DAYS = 14

NO_USABLE_ATM = "no_usable_atm"
INSUFFICIENT_HISTORY = "insufficient_history"
FLAT_HISTORY = "flat_history"
MISSING = "missing"


def _num(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def usable_quote(bid: object, ask: object, iv: object) -> bool:
    """bid > 0, ask >= bid, (ask - bid) / mid <= 0.5 and 0.01 <= IV <= 3.0."""
    b, a, v = _num(bid), _num(ask), _num(iv)
    if b is None or a is None or v is None or b <= 0 or a < b:
        return False
    if (a - b) / ((a + b) / 2) > MAX_SPREAD_FRACTION:
        return False
    return IV_MIN <= v <= IV_MAX


@dataclass(frozen=True)
class AtmResult:
    atm_iv: float | None = None
    straddle_mid: float | None = None
    implied_move_pct: float | None = None
    strike: float | None = None
    flags: tuple[str, ...] = field(default=())


def atm_metrics(rows: pd.DataFrame, *, purpose: str | None = None) -> AtmResult:
    """Metrics of one chain (columns right, strike, bid, ask, implied_volatility,
    underlying_price). The ATM strike is the listed strike nearest to the underlying and must
    be within 2.5% of it with a usable call and put; otherwise ``no_usable_atm`` (no fallback).
    ``implied_move_pct`` is only produced for ``purpose == post_earnings``.
    """
    if rows.empty:
        return AtmResult(flags=(NO_USABLE_ATM,))
    underlying = _num(rows["underlying_price"].iloc[0])
    strikes = sorted({s for s in (_num(v) for v in rows["strike"]) if s is not None and s > 0})
    if underlying is None or underlying <= 0 or not strikes:
        return AtmResult(flags=(NO_USABLE_ATM,))
    strike = min(strikes, key=lambda s: (abs(s - underlying), s))
    if abs(strike - underlying) / underlying > ATM_BAND:
        return AtmResult(flags=(NO_USABLE_ATM,))
    legs: dict[str, tuple[float, float]] = {}
    for record in rows.loc[rows["strike"] == strike].to_dict("records"):
        right = str(record["right"]).upper()
        if right in legs or not usable_quote(
            record["bid"], record["ask"], record["implied_volatility"]
        ):
            continue
        legs[right] = (
            (float(record["bid"]) + float(record["ask"])) / 2,
            float(record["implied_volatility"]),
        )
    if "C" not in legs or "P" not in legs:
        return AtmResult(flags=(NO_USABLE_ATM,))
    straddle = legs["C"][0] + legs["P"][0]
    move = straddle / underlying if purpose == PURPOSE_POST_EARNINGS else None
    return AtmResult(
        atm_iv=(legs["C"][1] + legs["P"][1]) / 2,
        straddle_mid=straddle,
        implied_move_pct=move,
        strike=strike,
    )


@dataclass(frozen=True)
class IvRank:
    iv_rank: float | None
    iv_percentile: float | None
    n_obs: int
    flags: tuple[str, ...] = ()


def iv_rank_percentile(values: Sequence[float]) -> IvRank:
    """Rank / percent rank of the last value among the last 252 own 30-day ATM IV snapshots.

    Needs at least 200 observations; max == min gives ``iv_rank`` None with ``flat_history``.
    """
    clean = [float(v) for v in values if _num(v) is not None][-HISTORY_SESSIONS:]
    if len(clean) < HISTORY_MIN:
        return IvRank(None, None, len(clean), (INSUFFICIENT_HISTORY,))
    current, low, high = clean[-1], min(clean), max(clean)
    percentile = trailing_percentile(
        pd.Series(clean), window=HISTORY_SESSIONS, min_obs=HISTORY_MIN
    ).percentile
    if high == low:
        return IvRank(None, percentile, len(clean), (FLAT_HISTORY,))
    return IvRank((current - low) / (high - low) * 100.0, percentile, len(clean))


def _flags(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    try:
        return [str(f) for f in value]  # type: ignore[attr-defined]
    except TypeError:
        return []


def _group_flags(rows: pd.DataFrame) -> set[str]:
    flags: set[str] = set()
    if "quality_flags" in rows:
        for value in rows["quality_flags"]:
            flags.update(_flags(value))
    return flags


def _iso(value: object) -> str | None:
    if value is None or bool(pd.isna(value)):
        return None
    return pd.Timestamp(value).isoformat()


def _date_iso(value: object) -> str | None:
    if value is None or bool(pd.isna(value)):
        return None
    return pd.Timestamp(value).date().isoformat()


def _pick_expiry(rows: pd.DataFrame, session: date) -> pd.DataFrame:
    """One expiry per (session, purpose): the one nearest to 30 days when several exist."""
    expiries = sorted({pd.Timestamp(e).date() for e in rows["expiry"]})
    if len(expiries) <= 1:
        return rows
    best = min(expiries, key=lambda e: (abs((e - session).days - 30), e))
    return rows.loc[pd.to_datetime(rows["expiry"]).dt.date == best]


def iv_history(quotes: pd.DataFrame, *, symbol: str, session: date) -> tuple[list[float], bool]:
    """30-day ATM IV per quote session within the last 252 sessions, oldest first.

    Sessions whose snapshot is flagged ``stale_quote`` or has no usable ATM are skipped. The
    boolean tells whether the last point is the report session itself.
    """
    if quotes.empty:
        return [], False
    clock = NyseSessionClock(availability_delay=timedelta(0))
    start = clock.overlap_start(session, HISTORY_SESSIONS - 1)
    frame = quotes.loc[(quotes["symbol"] == symbol) & (quotes["purpose"] == PURPOSE_ATM)]
    values: list[float] = []
    last_is_current = False
    for quote_session, group in sorted(
        frame.groupby(pd.to_datetime(frame["quote_session"]).dt.date), key=lambda kv: kv[0]
    ):
        if quote_session < start or quote_session > session:
            continue
        if "stale_quote" in _group_flags(group):
            continue
        result = atm_metrics(_pick_expiry(group, quote_session), purpose=PURPOSE_ATM)
        if result.atm_iv is None:
            continue
        values.append(result.atm_iv)
        last_is_current = quote_session == session
    return values, last_is_current


def symbol_row(
    quotes: pd.DataFrame, *, symbol: str, session: date, source_version: str | None
) -> dict[str, Any]:
    """One board row for a symbol whose latest report-session run is ``ok``."""
    today = quotes.loc[
        (quotes["symbol"] == symbol)
        & (pd.to_datetime(quotes["quote_session"]).dt.date == session)
    ]
    flags = _group_flags(today)
    atm_rows = today.loc[today["purpose"] == PURPOSE_ATM]
    atm = (
        atm_metrics(_pick_expiry(atm_rows, session), purpose=PURPOSE_ATM)
        if not atm_rows.empty
        else AtmResult(flags=(NO_USABLE_ATM,))
    )
    row: dict[str, Any] = {
        "symbol": symbol, "quote_session": session.isoformat(),
        "quote_time_utc": _iso(today["underlying_time_utc"].max()) if not today.empty else None,
        "atm_iv": atm.atm_iv, "atm_expiry": None, "straddle_mid": atm.straddle_mid,
        "iv_rank": None, "iv_percentile": None, "iv_history_n": 0,
        "earnings_date": None, "post_earnings_expiry": None, "implied_move_pct": None,
        "post_earnings_straddle_mid": None,
        "source_version": source_version,
        "fetched_at_utc": _iso(today["fetched_at_utc"].max()) if not today.empty else None,
    }  # fmt: skip
    flags.update(atm.flags)
    if not atm_rows.empty:
        row["atm_expiry"] = _date_iso(_pick_expiry(atm_rows, session)["expiry"].iloc[0])
    if atm.atm_iv is not None:
        values, current_last = iv_history(quotes, symbol=symbol, session=session)
        if not current_last:  # a stale current snapshot is shown but not stored in the history
            values = [*values, atm.atm_iv]
        ranked = iv_rank_percentile(values)
        row["iv_rank"], row["iv_percentile"] = ranked.iv_rank, ranked.iv_percentile
        row["iv_history_n"] = ranked.n_obs
        flags.update(ranked.flags)
    post = today.loc[today["purpose"] == PURPOSE_POST_EARNINGS]
    if not post.empty:
        post = _pick_expiry(post, session)
        result = atm_metrics(post, purpose=PURPOSE_POST_EARNINGS)
        row["earnings_date"] = _date_iso(post["earnings_date"].iloc[0])
        row["post_earnings_expiry"] = _date_iso(post["expiry"].iloc[0])
        row["implied_move_pct"] = result.implied_move_pct
        row["post_earnings_straddle_mid"] = result.straddle_mid
        if result.atm_iv is None:
            flags.add("post_earnings_no_usable_atm")
    row["flags"] = sorted(flags)
    return row


def missing_row(symbol: str, session: date, status: str | None) -> dict[str, Any]:
    flags = [MISSING] if status is None else [MISSING, f"run_{status}"]
    return {
        "symbol": symbol, "quote_session": session.isoformat(), "quote_time_utc": None,
        "atm_iv": None, "atm_expiry": None, "straddle_mid": None, "iv_rank": None,
        "iv_percentile": None, "iv_history_n": 0, "earnings_date": None,
        "post_earnings_expiry": None, "implied_move_pct": None,
        "post_earnings_straddle_mid": None, "source_version": None, "fetched_at_utc": None,
        "flags": flags,
    }  # fmt: skip


def _latest_markers(analytics: DuckDBAnalytics, cutoff: datetime) -> pd.DataFrame:
    return analytics.connection.execute(
        """
        SELECT symbol, quote_session, status, source_version, fetched_at_utc FROM (
            SELECT *, row_number() OVER (
                PARTITION BY symbol, quote_session ORDER BY fetched_at_utc DESC, filename DESC
            ) AS _rn FROM raw_option_fetch_runs
            WHERE fetched_at_utc <= ? AND available_at_utc <= ? AND quote_session IS NOT NULL
        ) WHERE _rn = 1
        """,
        [cutoff, cutoff],
    ).fetchdf()


def build_board(analytics: DuckDBAnalytics, *, cutoff: datetime) -> dict[str, Any]:
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    cutoff = cutoff.astimezone(UTC)
    session = NyseSessionClock(availability_delay=timedelta(0)).latest_completed_session(cutoff)
    analytics.refresh_macro_views()
    markers = _latest_markers(analytics, cutoff)
    quotes = analytics.query_option_quotes(cutoff_utc=cutoff)
    rows: list[dict[str, Any]] = []
    if not markers.empty:
        markers = markers.assign(_day=pd.to_datetime(markers["quote_session"]).dt.date)
        recent = markers.loc[markers["_day"] >= session - timedelta(days=MARKER_LOOKBACK_DAYS)]
        for symbol in sorted(set(recent["symbol"])):
            current = markers.loc[(markers["symbol"] == symbol) & (markers["_day"] == session)]
            if current.empty:
                rows.append(missing_row(symbol, session, None))
                continue
            marker = current.iloc[0]
            if marker["status"] != "ok":
                rows.append(missing_row(symbol, session, str(marker["status"])))
                continue
            version = str(marker["source_version"])
            rows.append(symbol_row(quotes, symbol=symbol, session=session, source_version=version))
    return {"cutoff_utc": cutoff.isoformat(), "session": session.isoformat(), "rows": rows}


def write_board(board: dict[str, Any], reports_dir: Path) -> Path:
    out = reports_dir / "options" / board["session"]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "options.json"
    path.write_text(json.dumps(board, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return path


def earnings_implied_moves(
    quotes: pd.DataFrame, earnings: Iterable[tuple[str, date]]
) -> dict[tuple[str, date], dict[str, Any]]:
    """Latest snapshot per (symbol, report date) whose ``earnings_date`` equals the report date
    and whose expiry is after it; used by the events calendar. Unmatched keys are absent.
    """
    found: dict[tuple[str, date], dict[str, Any]] = {}
    if quotes.empty:
        return found
    post = quotes.loc[quotes["purpose"] == PURPOSE_POST_EARNINGS].copy()
    if post.empty:
        return found
    post["_earn"] = pd.to_datetime(post["earnings_date"]).dt.date
    post["_exp"] = pd.to_datetime(post["expiry"]).dt.date
    post["_qs"] = pd.to_datetime(post["quote_session"]).dt.date
    for symbol, report in set(earnings):
        match = post.loc[
            (post["symbol"] == symbol) & (post["_earn"] == report) & (post["_exp"] > report)
        ]
        if match.empty:
            continue
        latest = match.loc[match["_qs"] == match["_qs"].max()]
        latest = latest.loc[latest["_exp"] == latest["_exp"].min()]
        moved = atm_metrics(latest, purpose=PURPOSE_POST_EARNINGS)
        if moved.implied_move_pct is None:
            continue
        atm = latest.assign(purpose=PURPOSE_ATM)
        found[(symbol, report)] = {
            "implied_move_pct": moved.implied_move_pct,
            "atm_iv": atm_metrics(atm, purpose=PURPOSE_ATM).atm_iv,
            "options_quote_session": latest["_qs"].iloc[0].isoformat(),
        }
    return found
