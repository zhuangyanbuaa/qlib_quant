"""Closing market indicators for the dashboard's first page; display only, no rule reads them."""

# ruff: noqa: RUF001

from __future__ import annotations

from typing import Any

import pandas as pd

from quant_system.decision.watchlist import PRICE_BREAK_RATIO
from quant_system.quality.prices import price_quality_mask

# (name, symbol, divisor symbol, how to show the daily change)
INDICATORS = (
    ("SPY 标普500", "SPY", None, "percent"),
    ("QQQ 纳指100", "QQQ", None, "percent"),
    ("SOXX 半导体", "SOXX", None, "percent"),
    ("VIX 恐慌指数", "^VIX", None, "points"),
    ("VIX÷VIX3M（大于 1 更紧张）", "^VIX", "^VIX3M", "ratio"),
    ("美国10年期利率（%）", "^TNX", None, "rate"),
    ("HYG÷IEF（升 = 更愿冒险）", "HYG", "IEF", "ratio"),
)
SNAPSHOT_SYMBOLS = tuple(dict.fromkeys(s for _, a, b, _ in INDICATORS for s in (a, b) if s))


def market_snapshot(prices: pd.DataFrame, sessions: pd.DatetimeIndex) -> list[dict[str, Any]]:
    """Latest close per indicator; a change only between the last two exchange sessions."""
    frame = prices.loc[price_quality_mask(prices)]
    closes = (
        frame.assign(session_date_ny=pd.to_datetime(frame["session_date_ny"]))
        .pivot(index="session_date_ny", columns="symbol", values="close")
        .reindex(index=sessions, columns=list(SNAPSHOT_SYMBOLS))
        .astype(float)
    )
    rows = []
    for name, symbol, divisor, unit in INDICATORS:
        series = closes[symbol] / closes[divisor] if divisor else closes[symbol]
        known = series.dropna()
        row = {
            "name": name, "symbol": symbol, "divisor": divisor, "unit": unit, "value": None,
            "change": None, "as_of": None, "stale": False, "price_break": False,
        }  # fmt: skip
        rows.append(row)
        if known.empty:
            continue
        row["value"] = float(known.iloc[-1])
        row["as_of"] = known.index[-1].date().isoformat()
        row["stale"] = known.index[-1] != sessions[-1]
        last, previous = series.iloc[-1], series.iloc[-2]
        if pd.isna(last) or pd.isna(previous):
            continue
        # An ETF never moves this much in a day: the two closes are on different split bases.
        step = last / previous
        if not symbol.startswith("^") and max(step, 1 / step) >= PRICE_BREAK_RATIO:
            row["price_break"] = True
            continue
        row["change"] = float((step - 1) * 100 if unit == "percent" else last - previous)
    return rows
