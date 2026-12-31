"""Point-in-time relative strength and breadth for a caller-supplied ETF universe."""

import numpy as np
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


def build_relative_strength_features(
    prices: pd.DataFrame,
    *,
    sector_symbols: tuple[str, ...],
    sessions: pd.DatetimeIndex,
    breadth_symbols: tuple[str, ...] | None = None,
    rank_change_lookback: int = 20,
) -> pd.DataFrame:
    """Use cutoff-filtered prices and a complete, ordered exchange session index.

    Missing prices stay missing, and bars failing ``price_quality_mask`` count as
    missing. A missing bar or incomplete window for any member makes the
    cross-sectional metrics at t unavailable; the SPY comparison is independent.
    Rank 1 is strongest; ``composite_rank`` ties go to higher return126, then to
    ``sector_symbols`` order.
    """
    missing = {"symbol", "session_date_ny", "close"} - set(prices.columns)
    if missing:
        raise ValueError(f"prices are missing required columns: {sorted(missing)}")

    members = tuple(symbol.strip().upper() for symbol in sector_symbols)
    if not members or "" in members or "SPY" in members or len(set(members)) != len(members):
        raise ValueError("sector_symbols must contain distinct nonempty ETFs, excluding SPY")
    if sessions.hasnans or not sessions.is_unique or not sessions.is_monotonic_increasing:
        raise ValueError("sessions must be unique, increasing, and nonmissing")

    breadth_members = (
        members
        if breadth_symbols is None
        else tuple(symbol.strip().upper() for symbol in breadth_symbols)
    )
    if (
        not breadth_members
        or len(set(breadth_members)) != len(breadth_members)
        or not set(breadth_members) <= set(members)
    ):
        raise ValueError("breadth_symbols must be distinct and a subset of sector_symbols")

    keep = ["symbol", "session_date_ny", "close", *(c for c in _QUALITY_COLUMNS if c in prices)]
    frame = prices.loc[:, keep].copy()
    frame = frame.loc[price_quality_mask(frame), ["symbol", "session_date_ny", "close"]].copy()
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
    composite_score, composite_rank = _composite(rank63, rank126, sector_return126)
    rank_change = composite_rank - composite_rank.shift(rank_change_lookback)
    spy_return = return126["SPY"]

    breadth_closes = closes.loc[:, list(breadth_members)]
    ma50 = breadth_closes.rolling(50, min_periods=50).mean()
    breadth = (
        breadth_closes.gt(ma50)
        .mean(axis=1)
        .where(ma50.notna().all(axis=1) & closes.loc[:, list(members)].notna().all(axis=1))
    )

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
                    "composite_score": composite_score[symbol].to_numpy(),
                    "composite_rank": composite_rank[symbol].to_numpy(),
                    "composite_rank_change20": rank_change[symbol].to_numpy(),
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


def _composite(
    rank63: pd.DataFrame, rank126: pd.DataFrame, return126: pd.DataFrame
) -> tuple[pd.DataFrame, pd.DataFrame]:
    score = (rank63 + rank126) / 2
    rank = pd.DataFrame(np.nan, index=score.index, columns=score.columns)
    order_tiebreak = np.arange(score.shape[1])
    for row, complete in enumerate(score.notna().all(axis=1).to_numpy()):
        if complete:
            order = np.lexsort(
                (order_tiebreak, -return126.iloc[row].to_numpy(), score.iloc[row].to_numpy())
            )
            rank.iloc[row, order] = np.arange(1, score.shape[1] + 1)
    return score, rank
