"""Sentiment board (D-S6): price and GEX / DIX indicators plus weekly surveys, display only.

Prices come from ``DuckDBAnalytics.query_price_history`` (cutoff-respecting, availability
filtered before dedup). A missing latest-session bar is ``stale`` (as-of = last valid session),
never a carried-forward value; no data at all is ``missing``.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.events.calendar import report_session
from quant_system.features.percentile import (
    INSUFFICIENT_HISTORY,
    LATEST_MISSING,
    is_extreme,
    trailing_percentile,
)
from quant_system.features.relative_strength import build_relative_strength_features
from quant_system.features.risk_appetite import build_risk_appetite_features
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.universe.config import RotationConfig

LOOKBACK_DAYS = 2200  # > 1260 sessions plus the 126-session feature warm-up
SURVEY_MIN_WEEKS = 156
CNN_SERIES = "CNN_FEAR_GREED"
EXTRA_SYMBOLS = (
    "XLY", "XLP", "SPHB", "SPLV", "SOXX", "SPY", "^VIX", "^VIX3M", "HYG", "IEF", "^VVIX", "^SKEW",
)  # fmt: skip
SURVEY_SERIES = (
    "COT_ES_LEV_NET", "COT_ES_AM_NET", "COT_ES_LEV_NET_PCT_OI",
    "COT_VIX_LEV_NET", "COT_VIX_AM_NET", "COT_VIX_LEV_NET_PCT_OI",
    "NAAIM_EXPOSURE", "AAII_BULLISH", "AAII_NEUTRAL", "AAII_BEARISH",
)  # fmt: skip
RATIOS = {
    "xly_xlp": ("XLY", "XLP"),
    "sphb_splv": ("SPHB", "SPLV"),
    "soxx_spy": ("SOXX", "SPY"),
}
SOURCES = {
    "vix_term": "daily_prices:^VIX/^VIX3M",
    "credit_ratio": "daily_prices:HYG/IEF",
    "breadth": "daily_prices:rotation breadth_members above MA50",
    "xly_xlp": "daily_prices:XLY/XLP",
    "sphb_splv": "daily_prices:SPHB/SPLV",
    "soxx_spy": "daily_prices:SOXX/SPY",
    "vvix": "daily_prices:^VVIX",
    "skew": "daily_prices:^SKEW",
    "gex": "SqueezeMetrics https://squeezemetrics.com/monitor/static/DIX.csv",
    "dix": "SqueezeMetrics https://squeezemetrics.com/monitor/static/DIX.csv",
}
SQUEEZE_SERIES = {"gex": "SQZME_GEX", "dix": "SQZME_DIX"}
LEVELS = {"vvix": "^VVIX", "skew": "^SKEW"}


def _ratio(prices: pd.DataFrame, num: str, den: str, sessions: pd.DatetimeIndex) -> pd.Series:
    frame = prices.copy()
    frame["symbol"] = frame["symbol"].astype("string").str.upper()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    frame = frame.loc[price_quality_mask(frame) & frame["symbol"].isin((num, den))]
    closes = frame.pivot(index="session_date_ny", columns="symbol", values="close").reindex(
        index=sessions, columns=[num, den]
    )
    closes = closes.astype(float).where(closes.astype(float).gt(0))
    return closes[num] / closes[den]


def _level(prices: pd.DataFrame, symbol: str, sessions: pd.DatetimeIndex) -> pd.Series:
    frame = prices.copy()
    frame["symbol"] = frame["symbol"].astype("string").str.upper()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    frame = frame.loc[price_quality_mask(frame) & (frame["symbol"] == symbol)]
    closes = frame.set_index("session_date_ny")["close"].astype(float)
    closes = closes[~closes.index.duplicated(keep="last")].reindex(sessions)
    return closes.where(closes.gt(0))


def indicator_entry(name: str, series: pd.Series | None) -> dict[str, Any]:
    """One board row from a session-indexed series (last position = report session)."""
    entry: dict[str, Any] = {
        "name": name, "value": None, "as_of_date": None, "percentile_5y": None,
        "extreme": False, "source": SOURCES[name], "flags": [],
    }  # fmt: skip
    if series is None or series.dropna().empty:
        entry["flags"] = ["missing"]
        return entry
    result = trailing_percentile(series)
    entry["value"] = result.value
    entry["percentile_5y"] = result.percentile
    entry["as_of_date"] = pd.Timestamp(series.dropna().index[-1]).date().isoformat()
    flags = []
    if LATEST_MISSING in result.flags:
        flags.append("stale")
    if INSUFFICIENT_HISTORY in result.flags:
        flags.append("insufficient_history")
    entry["flags"] = flags
    entry["extreme"] = "stale" not in flags and is_extreme(result.percentile)
    return entry


def price_indicators(
    prices: pd.DataFrame, *, sessions: pd.DatetimeIndex, rotation: RotationConfig
) -> list[dict[str, Any]]:
    series: dict[str, pd.Series | None] = {}
    if not prices.empty:
        risk = build_risk_appetite_features(prices, sessions=sessions).set_index("session_date_ny")
        series["vix_term"] = risk["vix_term"]
        series["credit_ratio"] = risk["credit_ratio"]
        strength = build_relative_strength_features(
            prices,
            sector_symbols=rotation.sector_etfs,
            sessions=sessions,
            breadth_symbols=rotation.breadth_members,
            rank_change_lookback=rotation.rank_change_lookback,
        )
        series["breadth"] = strength.groupby("session_date_ny")["breadth"].first()
        for name, (num, den) in RATIOS.items():
            series[name] = _ratio(prices, num, den, sessions)
        for name, symbol in LEVELS.items():
            series[name] = _level(prices, symbol, sessions)
    return [
        indicator_entry(name, series.get(name)) for name in SOURCES if name not in SQUEEZE_SERIES
    ]


def squeeze_indicators(
    observations: pd.DataFrame, *, sessions: pd.DatetimeIndex
) -> list[dict[str, Any]]:
    """GEX / DIX aligned to sessions; GEX may be negative, so nothing is filtered by sign."""
    rows = []
    for name, series_id in SQUEEZE_SERIES.items():
        series = None
        if len(observations):
            group = observations.loc[observations["series_id"] == series_id]
            values = group["value"].astype(float)
            values.index = pd.to_datetime(group["observation_date"])
            series = values.reindex(sessions)
        rows.append(indicator_entry(name, series))
    return rows


def survey_entries(observations: pd.DataFrame) -> list[dict[str, Any]]:
    rows = []
    for series_id in SURVEY_SERIES:
        group = observations.loc[observations["series_id"] == series_id] if len(
            observations
        ) else observations
        if group.empty:
            rows.append({
                "series": series_id, "value": None, "observation_date": None,
                "fetched_at_utc": None, "percentile_own_history": None, "flags": ["missing"],
            })  # fmt: skip
            continue
        group = group.sort_values("observation_date")
        latest = group.iloc[-1]
        flags = sorted({f for fs in group["quality_flags"] for f in fs}) if (
            "quality_flags" in group
        ) else []
        percentile = None
        if len(group) >= SURVEY_MIN_WEEKS:
            percentile = trailing_percentile(
                group["value"], window=len(group), min_obs=SURVEY_MIN_WEEKS
            ).percentile
        else:
            flags.append(INSUFFICIENT_HISTORY)
        rows.append({
            "series": series_id, "value": float(latest["value"]),
            "observation_date": pd.Timestamp(latest["observation_date"]).date().isoformat(),
            "fetched_at_utc": pd.Timestamp(latest["fetched_at_utc"]).isoformat(),
            "percentile_own_history": percentile, "flags": flags,
        })  # fmt: skip
    return rows


def cnn_entry(market: pd.DataFrame) -> dict[str, Any] | None:
    if market.empty:
        return None
    rows = market.loc[market["series_id"] == CNN_SERIES]
    if rows.empty:
        return None
    latest = rows.sort_values("observed_at_utc").iloc[-1]
    return {
        "series": CNN_SERIES, "value": float(latest["value"]),
        "observed_at_utc": pd.Timestamp(latest["observed_at_utc"]).isoformat(),
        "fetched_at_utc": pd.Timestamp(latest["fetched_at_utc"]).isoformat(),
        "label": None if pd.isna(latest["label"]) else str(latest["label"]),
    }  # fmt: skip


def build_board(
    analytics: DuckDBAnalytics, *, cutoff: datetime, rotation: RotationConfig
) -> dict[str, Any]:
    session = report_session(cutoff)
    calendar = NyseSessionClock().calendar
    start = max(date(2000, 1, 1), session - timedelta(days=LOOKBACK_DAYS))
    sessions = pd.DatetimeIndex(calendar.sessions_in_range(start, session)).tz_localize(None)
    symbols = tuple(dict.fromkeys((*rotation.sector_etfs, rotation.benchmark, *EXTRA_SYMBOLS)))
    analytics.refresh_views()
    analytics.refresh_macro_views()
    prices = analytics.query_price_history(
        symbols, start_date=start, end_date=session, cutoff_utc=cutoff
    )
    observations = analytics.query_survey_observations(cutoff_utc=cutoff)
    return {
        "cutoff_utc": cutoff.isoformat(),
        "session": session.isoformat(),
        "indicators": [
            *price_indicators(prices, sessions=sessions, rotation=rotation),
            *squeeze_indicators(observations, sessions=sessions),
        ],
        "surveys": survey_entries(observations),
        "cnn_fear_greed": cnn_entry(analytics.query_market_observations(cutoff_utc=cutoff)),
    }


def write_board(board: dict[str, Any], reports_dir: Path) -> Path:
    out = reports_dir / "sentiment" / board["session"]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "board.json"
    path.write_text(json.dumps(board, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return path
