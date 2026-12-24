"""Causal risk-appetite features from same-session prices."""

import pandas as pd

from quant_system.quality.prices import price_quality_mask

_QUALITY_COLUMNS = (
    "open",
    "high",
    "low",
    "volume",
    "is_stale",
    "price_quality_pass",
    "quality_flags",
)
RISK_SYMBOLS = ("^VIX", "^VIX3M", "HYG", "IEF")


def build_risk_appetite_features(
    prices: pd.DataFrame, *, sessions: pd.DatetimeIndex
) -> pd.DataFrame:
    """Return one row per exchange session; a session without a valid input is NaN, not skipped.

    ``credit_ratio_ma50`` needs 50 calendar-consecutive valid sessions.
    """
    columns = {"symbol", "session_date_ny", "close"}
    missing = columns - set(prices.columns)
    if missing:
        raise ValueError(f"prices are missing required columns: {sorted(missing)}")

    keep = ["symbol", "session_date_ny", "close", *(c for c in _QUALITY_COLUMNS if c in prices)]
    frame = prices.loc[:, keep].copy()
    frame["symbol"] = frame["symbol"].astype("string").str.upper()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    if sessions.hasnans or not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError("sessions must be unique, increasing, and nonmissing")
    sessions = pd.DatetimeIndex(sessions)
    if sessions.tz is not None:
        sessions = sessions.tz_localize(None)
    # Bars failing the quality mask count as missing but keep their session row.
    valid = frame.loc[price_quality_mask(frame)]
    closes = (
        valid.loc[valid["symbol"].isin(RISK_SYMBOLS)]
        .pivot(index="session_date_ny", columns="symbol", values="close")
        .reindex(index=sessions, columns=RISK_SYMBOLS)
    )
    closes = closes.where(closes.gt(0))
    credit_ratio = closes["HYG"] / closes["IEF"]
    return pd.DataFrame(
        {
            "session_date_ny": sessions,
            "vix_term": (closes["^VIX"] / closes["^VIX3M"]).to_numpy(),
            "credit_ratio": credit_ratio.to_numpy(),
            "credit_ratio_ma50": credit_ratio.rolling(50, min_periods=50).mean().to_numpy(),
        }
    )
