"""Shared structure layer: extra causal columns and confirmed swing pivots."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.technical import average_true_range

_PIVOT_COLUMNS = [
    f"pivot_{side}_{field}"
    for side in ("low", "high")
    for field in ("confirmed", "value", "date")
]

_REQUIRED = ["symbol", "session_date_ny", "open", "high", "low", "close", "volume", "ma20"]


def add_structure_features(features: pd.DataFrame, *, atr_period: int = 14) -> pd.DataFrame:
    """Append atr14, ma20_slope5, vol_ma20, lower_wick_ratio, drawdown60 (per symbol).

    Input requirements: columns symbol, session_date_ny, open, high, low, close, volume,
    ma20; within each symbol, rows ordered by strictly increasing session_date_ny
    (symbols may interleave). Violations raise ValueError.
    """
    missing = [c for c in _REQUIRED if c not in features.columns]
    if missing:
        raise ValueError(f"add_structure_features missing columns: {missing}")
    dates = pd.to_datetime(features["session_date_ny"])
    if not dates.groupby(features["symbol"], sort=False).apply(
        lambda d: d.is_monotonic_increasing and d.is_unique
    ).all():
        raise ValueError("session_date_ny must be strictly increasing within each symbol")
    frame = features.copy()
    grouped = frame.groupby("symbol", sort=False)
    frame["atr14"] = average_true_range(frame, atr_period)
    frame["ma20_slope5"] = frame["ma20"] - grouped["ma20"].shift(5)
    frame["vol_ma20"] = grouped["volume"].transform(
        lambda v: v.shift(1).rolling(20, min_periods=20).mean()
    )
    span = frame["high"] - frame["low"]
    wick = (frame[["open", "close"]].min(axis=1) - frame["low"]) / span.where(span != 0)
    frame["lower_wick_ratio"] = wick.where(span != 0, 0.0)
    high60 = grouped["high"].transform(lambda v: v.rolling(60, min_periods=60).max())
    frame["drawdown60"] = 1 - frame["close"] / high60
    return frame


def pivot_columns(
    features: pd.DataFrame, *, pivot_l: int = 3, clock: NyseSessionClock | None = None
) -> pd.DataFrame:
    """Per row t, the pivot confirmed that day (pivot day t-L); same index as input."""
    clock = clock or NyseSessionClock()
    out = pd.DataFrame(index=features.index, columns=_PIVOT_COLUMNS, dtype=object)
    for side in ("low", "high"):
        out[f"pivot_{side}_confirmed"] = False
        out[f"pivot_{side}_value"] = np.nan
        out[f"pivot_{side}_date"] = pd.NaT
    sessions = clock.calendar.sessions
    for _, group in features.groupby("symbol", sort=False):
        group = group.sort_values("session_date_ny")
        dates = pd.DatetimeIndex(group["session_date_ny"])
        n = len(group)
        if n <= 2 * pivot_l:
            continue
        out_of_range = dates[(dates < sessions[0]) | (dates > sessions[-1])]
        if len(out_of_range):
            raise ValueError(
                f"dates outside calendar range {sessions[0].date()}..{sessions[-1].date()}: "
                f"{[d.date().isoformat() for d in out_of_range]}"
            )
        ordinal = sessions.get_indexer(dates)
        idx = np.arange(2 * pivot_l, n)  # t positions
        # window [t-2L, t] must be consecutive sessions; unknown dates (-1) never qualify
        contiguous = (ordinal[idx] - ordinal[idx - 2 * pivot_l] == 2 * pivot_l) & (
            ordinal[idx - 2 * pivot_l] >= 0
        )
        for side, column, left_ok, right_ok in (
            ("low", "low", np.less, np.less_equal),
            ("high", "high", np.greater, np.greater_equal),
        ):
            v = group[column].to_numpy(float)
            j = idx - pivot_l
            ok = contiguous.copy()
            for k in range(1, pivot_l + 1):
                ok &= left_ok(v[j], v[j - k]) & right_ok(v[j], v[j + k])
            rows = group.index[idx[ok]]
            out.loc[rows, f"pivot_{side}_confirmed"] = True
            out.loc[rows, f"pivot_{side}_value"] = v[j[ok]]
            out.loc[rows, f"pivot_{side}_date"] = dates[j[ok]]
    for side in ("low", "high"):
        out[f"pivot_{side}_confirmed"] = out[f"pivot_{side}_confirmed"].astype(bool)
        out[f"pivot_{side}_value"] = out[f"pivot_{side}_value"].astype(float)
        out[f"pivot_{side}_date"] = pd.to_datetime(out[f"pivot_{side}_date"])
    return out


def confirmed_pivots(
    frame: pd.DataFrame,
    symbol: str,
    as_of,
    *,
    pivot_l: int = 3,
    clock: NyseSessionClock | None = None,
) -> pd.DataFrame:
    """All pivots confirmed on or before as_of; uses only rows dated <= as_of.

    For single-point queries and reports only. Day-by-day replay must compute
    `pivot_columns` once and slice, not call this per day.
    """
    cutoff = pd.Timestamp(as_of)
    dates = pd.to_datetime(frame["session_date_ny"])
    rows = frame[(frame["symbol"].astype(str).str.upper() == symbol.upper()) & (dates <= cutoff)]
    rows = rows.assign(session_date_ny=pd.to_datetime(rows["session_date_ny"]))
    cols = pivot_columns(rows, pivot_l=pivot_l, clock=clock)
    parts = []
    for kind in ("low", "high"):
        hit = cols[cols[f"pivot_{kind}_confirmed"]]
        parts.append(
            pd.DataFrame(
                {
                    "kind": kind,
                    "pivot_date": hit[f"pivot_{kind}_date"],
                    "value": hit[f"pivot_{kind}_value"],
                    "confirmed_on": rows.loc[hit.index, "session_date_ny"],
                }
            )
        )
    result = pd.concat(parts, ignore_index=True)
    return result.sort_values(["confirmed_on", "kind"]).reset_index(drop=True)
