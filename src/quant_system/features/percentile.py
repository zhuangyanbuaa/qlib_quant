"""Trailing percentile helper (pure function, pandas/numpy only)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

INSUFFICIENT_HISTORY = "insufficient_history"
LATEST_MISSING = "latest_missing"


@dataclass(frozen=True)
class PercentileResult:
    value: float | None
    percentile: float | None
    n_obs: int
    flags: tuple[str, ...] = ()


def trailing_percentile(
    series: pd.Series, window: int = 1260, min_obs: int = 756
) -> PercentileResult:
    """Percent rank (0-100) of the latest value within the trailing window.

    The window is the last ``window`` positions (trading days); NaN values inside
    it are then dropped, so missing values never extend the lookback. ``min_obs``
    applies to the valid count. If the final position is NaN, the result carries
    the ``latest_missing`` flag (value is the last valid one). Ties use average rank, and the
    rank is scaled as (avg_rank - 1) / (n - 1) * 100, so the window minimum is 0
    and the maximum is 100. With a single observation the percentile is 50.
    """
    numeric = pd.to_numeric(series, errors="coerce").astype(float)
    numeric = numeric.iloc[-window:] if window > 0 else numeric.iloc[0:0]
    latest_missing = len(numeric) > 0 and bool(np.isnan(numeric.iloc[-1]))
    clean = numeric.dropna()
    n_obs = len(clean)
    value = float(clean.iloc[-1]) if n_obs else None
    flags: tuple[str, ...] = (LATEST_MISSING,) if latest_missing else ()
    if n_obs == 0 or n_obs < min_obs:
        return PercentileResult(value, None, n_obs, (*flags, INSUFFICIENT_HISTORY))
    if n_obs == 1:
        return PercentileResult(value, 50.0, n_obs, flags)
    values = clean.to_numpy()
    less = float(np.sum(values < values[-1]))
    equal = float(np.sum(values == values[-1]))
    avg_rank = less + (equal + 1) / 2.0
    return PercentileResult(value, (avg_rank - 1) / (n_obs - 1) * 100.0, n_obs, flags)


def is_extreme(percentile: float | None, low: float = 10, high: float = 90) -> bool:
    """True when percentile is at or below ``low`` or at or above ``high``."""
    if percentile is None or np.isnan(percentile):
        return False
    return percentile <= low or percentile >= high
