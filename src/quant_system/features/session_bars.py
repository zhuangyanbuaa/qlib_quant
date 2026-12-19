"""Shared price-input preparation for backtests and live decisions.

Bars are aligned to an explicit exchange-session index (missing sessions become NaN rows, never
filled) and bars failing the price quality mask are blanked, so that every downstream rolling
feature sees a gap instead of a bad or absent price.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.quality.prices import price_quality_mask

BAR_COLUMNS = ("open", "high", "low", "close", "volume")


def prepare_session_bars(
    prices: pd.DataFrame,
    sessions: pd.DatetimeIndex,
    *,
    symbols: list[str] | tuple[str, ...] | None = None,
) -> pd.DataFrame:
    """Return one row per (symbol, session) with OHLCV, NaN where missing or quality-failing.

    ``sessions`` must be the exchange calendar the caller decides on; bars outside it are
    dropped. Rows failing ``price_quality_mask`` (or ``critical_prices_available`` when present)
    count as missing. The result feeds ``build_technical_features`` directly.
    """
    required = {"symbol", "session_date_ny", *BAR_COLUMNS}
    missing = required - set(prices.columns)
    if missing:
        raise ValueError(f"prices are missing required columns: {sorted(missing)}")
    if sessions.hasnans or not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError("sessions must be unique, increasing, and nonmissing")
    sessions = pd.DatetimeIndex(sessions)
    if sessions.tz is not None:
        sessions = sessions.tz_localize(None)

    frame = prices.copy()
    frame["symbol"] = frame["symbol"].astype("string").str.upper()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    if frame.duplicated(["symbol", "session_date_ny"]).any():
        raise ValueError("duplicate (symbol, session) rows in prices")
    usable = price_quality_mask(frame)
    if "critical_prices_available" in frame:
        usable &= frame["critical_prices_available"].fillna(False).astype(bool)
    values = frame[list(BAR_COLUMNS)].apply(pd.to_numeric, errors="coerce")
    values[~usable.to_numpy(bool)] = np.nan
    values.insert(0, "session_date_ny", frame["session_date_ny"])
    values.insert(0, "symbol", frame["symbol"])

    wanted = list(dict.fromkeys(s.upper() for s in symbols)) if symbols else None
    parts = []
    for symbol, part in values.groupby("symbol", sort=True):
        if wanted is not None and symbol not in wanted:
            continue
        aligned = part.set_index("session_date_ny")[list(BAR_COLUMNS)].reindex(sessions)
        aligned.insert(0, "symbol", symbol)
        aligned.insert(0, "session_date_ny", sessions)
        parts.append(aligned.reset_index(drop=True))
    if not parts:
        return pd.DataFrame(columns=["session_date_ny", "symbol", *BAR_COLUMNS])
    return pd.concat(parts, ignore_index=True)


# Sessions (including the current one) that must all be valid for a point-in-time feature.
GAP_WINDOWS = {
    "ma50": 50,
    "ma50_slope20": 70,
    "ma200": 200,
    "ma200_slope20": 220,
    "high_close_252": 252,
    "high_close_50_prior": 51,
}
ATR_RUN = 20


def mask_gap_features(frame: pd.DataFrame, *, atr_run: int = ATR_RUN) -> pd.DataFrame:
    """NaN every feature whose lookback window holds a missing or quality-invalid session.

    ``frame`` is one symbol aligned to the full session index (invalid bars are all-NaN rows) and
    carries the point-in-time feature values, which are kept as-is wherever the window is clean.
    atr20 needs ``atr_run`` consecutive valid sessions ending at t. Nothing is recomputed.
    """
    out = frame.copy()
    valid = np.isfinite(out["close"].to_numpy(float))
    run = np.zeros(len(out), dtype=int)
    count = 0
    for i, ok in enumerate(valid):
        count = count + 1 if ok else 0
        run[i] = count
    for column, window in GAP_WINDOWS.items():
        if column in out:
            out.loc[run < window, column] = np.nan
    if "atr20" in out:
        out.loc[run < atr_run, "atr20"] = np.nan
    return out
