"""Point-in-time relative strength and breadth for a caller-supplied ETF universe."""

import numpy as np
import pandas as pd


def build_relative_strength_features(
    prices: pd.DataFrame,
    *,
    sector_symbols: tuple[str, ...],
    sessions: pd.DatetimeIndex,
) -> pd.DataFrame:
    """Use cutoff-filtered prices and a complete, ordered exchange session index.

    Missing prices stay missing. Rank and breadth require the full member set for
    the respective metric; the SPY comparison is independent of the other members.
    """
    missing = {"symbol", "session_date_ny", "close"} - set(prices.columns)
    if missing:
        raise ValueError(f"prices are missing required columns: {sorted(missing)}")

    members = tuple(symbol.strip().upper() for symbol in sector_symbols)
    if not members or "" in members or "SPY" in members or len(set(members)) != len(members):
        raise ValueError("sector_symbols must contain distinct nonempty ETFs, excluding SPY")
    if sessions.hasnans or not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError("sessions must be unique, increasing, and nonmissing")

    frame = prices.loc[:, ["symbol", "session_date_ny", "close"]].copy()
    frame["symbol"] = frame["symbol"].astype("string").str.upper()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    relevant = frame.loc[
        frame["symbol"].isin((*members, "SPY")) & frame["session_date_ny"].isin(sessions)
    ]
    closes = relevant.pivot(index="session_date_ny", columns="symbol", values="close")
    closes = closes.reindex(index=sessions, columns=[*members, "SPY"]).astype(float)
    closes = closes.where(np.isfinite(closes) & closes.gt(0))

    return63 = _session_return(closes, 63).loc[:, list(members)]
    return126 = _session_return(closes, 126)
    sector_return126 = return126.loc[:, list(members)]
    rank63 = _complete_ranks(return63)
    rank126 = _complete_ranks(sector_return126)
    spy_return = return126["SPY"]

    sector_closes = closes.loc[:, list(members)]
    ma50 = sector_closes.rolling(50, min_periods=50).mean()
    breadth = sector_closes.gt(ma50).mean(axis=1).where(ma50.notna().all(axis=1))

    return pd.concat(
        [
            pd.DataFrame(
                {
                    "session_date_ny": sessions,
                    "symbol": symbol,
                    "return63": return63[symbol].to_numpy(),
                    "return126": sector_return126[symbol].to_numpy(),
                    "rank63": rank63[symbol].to_numpy(),
                    "rank126": rank126[symbol].to_numpy(),
                    "absolute_filter": sector_return126[symbol]
                    .gt(spy_return)
                    .astype("boolean")
                    .where(sector_return126[symbol].notna() & spy_return.notna())
                    .array,
                    "breadth": breadth.to_numpy(),
                }
            )
            for symbol in members
        ],
        ignore_index=True,
    ).sort_values(["session_date_ny", "symbol"], ignore_index=True)


def _session_return(closes: pd.DataFrame, lookback: int) -> pd.DataFrame:
    complete = closes.notna().rolling(lookback + 1, min_periods=lookback + 1).sum()
    return (closes / closes.shift(lookback) - 1).where(complete.eq(lookback + 1))


def _complete_ranks(returns: pd.DataFrame) -> pd.DataFrame:
    return returns.rank(axis=1, ascending=False, method="min").where(
        returns.notna().all(axis=1), axis=0
    )
