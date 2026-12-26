"""Rebound watch card for the dashboard's first page; display only, no rule reads it.

Definitions: docs/plans/2026-12-26-rebound-watch.md (口径, 观察卡).
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from quant_system.decision.watchlist import PRICE_BREAK_RATIO
from quant_system.quality.prices import price_quality_mask

HIGH_DAYS, DROP, BOUNCE, WATCH_DAYS, ENDED_DAYS = 252, 0.93, 1.03, 60, 5


def rebound_card(prices: pd.DataFrame, sessions: pd.DatetimeIndex) -> dict[str, Any] | None:
    """The latest triggered rebound as of sessions[-1], or None when there is nothing to show."""
    frame = prices.loc[price_quality_mask(prices)]
    closes = (
        frame.assign(session_date_ny=pd.to_datetime(frame["session_date_ny"]))
        .pivot(index="session_date_ny", columns="symbol", values="close")
        .reindex(index=sessions, columns=["QQQ", "SOXX", "^VIX"])
        .astype(float)
    )
    qqq, soxx, vix = (closes[name].to_numpy() for name in closes)
    now = len(sessions) - 1

    event, seen = None, set()
    for day in range(HIGH_DAYS - 1, now + 1):
        window = qqq[day - 10 : day + 1]
        if np.isnan(qqq[day]) or np.isnan(window).all():
            continue
        low = day - 10 + int(np.nanargmin(window))
        # A low older than the first full window may have triggered before the data starts.
        if low == day or low < HIGH_DAYS - 1 or low in seen:
            continue
        if (
            qqq[day] >= qqq[low] * BOUNCE
            and not (qqq[low - 20 : low] < qqq[low]).any()
            and qqq[low] <= np.nanmax(qqq[low - HIGH_DAYS + 1 : low + 1]) * DROP
        ):
            seen.add(low)
            event = low, day
    if event is None:
        return None
    low, trigger = event

    broken = next((d for d in range(trigger, now + 1) if qqq[d] < qqq[low]), None)
    full = trigger + WATCH_DAYS
    if broken is not None and broken <= full:
        status, end = "已跌破", broken
    elif full <= now:
        status, end = "满 60 日未破", full
    else:
        status, end = "低点未破", now
    if now - end >= ENDED_DAYS:
        return None

    card: dict[str, Any] = {
        "status": status,
        "low_date": sessions[low].date().isoformat(),
        "low_close": float(qqq[low]),
        "trigger_date": sessions[trigger].date().isoformat(),
        "days": now - low,
        **dict.fromkeys(
            ("recovered", "above_20", "above_50", "above_200", "vix_off_peak",
             "soxx_off_high", "soxx_above_50")
        ),
    }  # fmt: skip
    if not _complete(qqq, low - HIGH_DAYS + 1, now):
        return card | {"status": "无法判断"}

    high = qqq[low - HIGH_DAYS + 1 : low + 1].max()
    card["recovered"] = float((qqq[now] - qqq[low]) / (high - qqq[low]))
    for days in (20, 50, 200):
        card[f"above_{days}"] = bool(qqq[now] > qqq[now - days + 1 : now + 1].mean())
    peak = vix[low - 10 : low + 1]
    if not np.isnan(peak).any() and not np.isnan(vix[now]):
        card["vix_off_peak"] = float(vix[now] / peak.max() - 1)
    if _complete(soxx, now - HIGH_DAYS + 1, now):
        card["soxx_off_high"] = float(soxx[now] / soxx[now - HIGH_DAYS + 1 : now + 1].max() - 1)
    if _complete(soxx, now - 49, now):
        card["soxx_above_50"] = bool(soxx[now] > soxx[now - 49 : now + 1].mean())
    return card


def _complete(closes: np.ndarray, start: int, end: int) -> bool:
    """No missing bar and no split-basis break between two ETF closes in [start, end]."""
    window = closes[max(start, 0) : end + 1]
    if start < 0 or np.isnan(window).any():
        return False
    step = window[1:] / window[:-1]
    return bool((np.maximum(step, 1 / step) < PRICE_BREAK_RATIO).all())
