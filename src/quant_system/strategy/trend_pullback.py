"""Trend-pullback continuation: filters, frozen setup lifecycle and triggers.

Pure per-symbol replay over numpy arrays. Swing pivots come precomputed (pivot_columns);
a setup only reads pivots confirmed on or before the replayed day. Entry/exit simulation is
injected as `execute`, so the strategy layer does not own fill rules.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import SKIPPED
from quant_system.domain.enums import MarketRegime
from quant_system.quality.prices import price_quality_mask
from quant_system.strategy.config import TrendPullbackConfig
from quant_system.strategy.market_regime import classify_market_regime
from quant_system.universe.config import (
    BacktestCoreConfig,
    SectorSignalMapConfig,
    resolve_signal_etf,
)


@dataclass(frozen=True)
class SymbolArrays:
    symbol: str
    dates: pd.DatetimeIndex
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    v: np.ndarray
    atr14: np.ndarray
    atr20: np.ndarray
    vol_ma20: np.ndarray
    ma200: np.ndarray
    valid: np.ndarray  # bar passes price quality: state is updated only on valid bars
    ok: np.ndarray  # 3.1 filters (without regime)
    red: np.ndarray  # market regime is RED or unknown
    corp_block: np.ndarray  # within the corporate-action window
    pl_conf: np.ndarray
    pl_val: np.ndarray
    pl_idx: np.ndarray  # row index of the pivot day, -1 when none
    ph_conf: np.ndarray
    ph_val: np.ndarray
    ph_idx: np.ndarray
    ph_by_date: np.ndarray  # swing-high value stored at the pivot's own row
    filter_reason: np.ndarray | None = None  # first failed 3.1 filter per row, "" when ok


@dataclass
class _Setup:
    PL: float
    pl_idx: int
    t0: int
    K: float | None = None
    k_idx: int = -1
    PL2: float | None = None
    pl2_conf: int = -1


def etf_symbols(sector_map: SectorSignalMapConfig, cfg: TrendPullbackConfig) -> set[str]:
    return {
        *sector_map.sector_signal_etf.values(),
        sector_map.default,
        cfg.benchmark_symbol.upper(),
        *(s.upper() for s in cfg.extra_etf_symbols),
    }


def regime_by_date(frame: pd.DataFrame, cfg: TrendPullbackConfig) -> pd.Series:
    bench = frame.loc[frame["symbol"] == cfg.benchmark_symbol.upper()]
    if bench.empty:
        raise ValueError(f"benchmark missing: {cfg.benchmark_symbol}")
    regime = classify_market_regime(
        bench, yellow_maximum_ma50_decline=cfg.yellow_maximum_ma50_decline
    )
    return pd.Series(regime.to_numpy(), index=pd.DatetimeIndex(bench["session_date_ny"]))


FILTER_REASONS = (
    "price_quality",
    "critical",
    "signal_etf_missing",
    "liquidity",
    "ma200",
    "ma50_slope",
    "relative_strength",
)


def filter_masks(
    frame: pd.DataFrame,
    cfg: TrendPullbackConfig,
    *,
    sector_map: SectorSignalMapConfig,
    core: BacktestCoreConfig,
    themes: dict[str, str | None] | None = None,
) -> tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Row-aligned (valid, ok, red, reason). ok = 3.1 filters except regime, causally.

    reason is the first failed filter ("" when ok). A signal ETF that has no rows or no
    return60 column in the frame raises; only a missing bar on one day filters that day.
    """
    themes = themes or {}
    valid = price_quality_mask(frame)
    dates = pd.DatetimeIndex(frame["session_date_ny"])
    symbols = frame["symbol"].astype(str)
    present = set(symbols.unique())
    good = {
        s: set(dates[(symbols == s).to_numpy() & valid.to_numpy()]) for s in present
    }
    etfs = etf_symbols(sector_map, cfg)
    if "return60" not in frame:
        raise ValueError("frame has no return60 column")
    ret = {
        s: pd.Series(g["return60"].to_numpy(), index=pd.DatetimeIndex(g["session_date_ny"]))
        for s, g in frame[symbols.isin(etfs)].groupby("symbol")
    }
    ok = pd.Series(False, index=frame.index)
    reason = pd.Series("", index=frame.index, dtype=object)
    for symbol, group in frame.groupby("symbol", sort=False):
        etf = resolve_signal_etf(symbol, themes.get(symbol), sector_map=sector_map, core=core)
        if etf not in present:
            raise ValueError(f"signal ETF {etf} of {symbol} is missing from the frame")
        d = pd.DatetimeIndex(group["session_date_ny"])
        if symbol in etfs:
            rs = np.ones(len(group), dtype=bool)
        else:
            ref = ret[etf].reindex(d).to_numpy() if etf in ret else np.full(len(d), np.nan)
            rs = (group["return60"].to_numpy() - ref) >= cfg.minimum_relative_return_60
        critical = (
            group["critical_prices_available"].fillna(False).astype(bool).to_numpy()
            if "critical_prices_available" in group
            else np.ones(len(group), dtype=bool)
        )
        checks = {
            "price_quality": valid.loc[group.index].to_numpy(),
            "critical": critical,
            "signal_etf_missing": d.isin(list(good[etf])),
            "liquidity": (group["avg_dollar_volume20"] >= cfg.min_average_dollar_volume).to_numpy(),
            "ma200": (group["close"] > group["ma200"]).to_numpy(),
            "ma50_slope": (group["ma50_slope20"] >= cfg.minimum_ma50_slope).to_numpy(),
            "relative_strength": rs,
        }
        first = np.full(len(group), "", dtype=object)
        for name in reversed(FILTER_REASONS):
            first[~checks[name]] = name
        reason.loc[group.index] = first
        ok.loc[group.index] = first == ""
    regime = dates.map(regime_by_date(frame, cfg))
    red = pd.Series(
        (pd.isna(regime) | (np.asarray(regime, dtype=object) == MarketRegime.RED)),
        index=frame.index,
    )
    if cfg.allow_red:  # missing critical prices are still blocked by `ok`
        red[:] = False
    return valid, ok, red, reason


Execute = Callable[[int, float], "object"]


def replay_symbol(
    a: SymbolArrays,
    cfg: TrendPullbackConfig,
    start_i: int,
    execute: Execute,
    suppress_open: bool = True,
) -> list[dict]:
    """Replay rows start_i.. from an empty state; return one event per trigger.

    `execute(i, S)` simulates the trade for an accepted trigger and returns an object with
    `free_from` (first row whose close may start a new setup) and `status`.
    With `suppress_open` false a simulated trade never blocks later setups.
    """
    events: list[dict] = []
    setup: _Setup | None = None
    free_from: float = 0
    for t in range(start_i, len(a.c)):
        if not a.valid[t]:
            continue
        if setup is not None:
            if (
                a.c[t] < setup.PL
                or t - setup.t0 > cfg.setup_window
                or (a.pl_conf[t] and a.pl_val[t] <= setup.PL)
            ):
                setup = None
            else:
                if setup.K is None and a.ph_conf[t] and a.ph_idx[t] > setup.pl_idx:
                    setup.K, setup.k_idx = a.ph_val[t], a.ph_idx[t]
                if (
                    setup.K is not None
                    and setup.PL2 is None
                    and a.pl_conf[t]
                    and a.pl_idx[t] > setup.k_idx
                ):
                    setup.PL2, setup.pl2_conf = a.pl_val[t], t
        if setup is not None and t > 0:
            trigger = None
            if (
                setup.K is not None
                and a.c[t] > setup.K >= a.c[t - 1]
                and a.v[t] >= cfg.breakout_volume_mult * a.vol_ma20[t]
            ):
                trigger = "breakout"
            elif (
                setup.PL2 is not None
                and 0 <= t - setup.pl2_conf < cfg.hl_window
                and a.c[t] > a.h[t - 1]
            ):
                trigger = "higher_low"
            if trigger:
                base = setup.PL2 if setup.PL2 is not None else setup.PL
                S = base - cfg.stop_atr_buffer * a.atr14[t]
                event = {
                    "symbol": a.symbol,
                    "signal_session": a.dates[t].date(),
                    "trigger": trigger,
                    "PL": setup.PL,
                    "PL2": setup.PL2,
                    "K": setup.K,
                    "S": S,
                    "signal_close": a.c[t],
                    "atr14": a.atr14[t],
                    "atr20": a.atr20[t],
                }
                setup = None  # any trigger consumes the setup, accepted or not
                if not a.ok[t]:
                    event["decision"] = "filtered"
                    event["filter_reason"] = (
                        a.filter_reason[t] if a.filter_reason is not None else "unspecified"
                    )
                elif a.red[t]:
                    event["decision"] = "regime_red"
                elif a.corp_block[t]:
                    event["decision"] = "corporate_action"
                elif not np.isfinite(S) or S <= 0:
                    event["decision"] = "no_stop"
                elif (a.c[t] - S) / a.atr14[t] > cfg.max_entry_atr:
                    event["decision"] = "chased"
                else:
                    trade = event["_trade"] = execute(t, S)
                    # a trigger that never fills is reported as such, not as accepted
                    event["decision"] = trade.status if trade.status in SKIPPED else "accepted"
                    if suppress_open:
                        free_from = trade.free_from
                events.append(event)
        if setup is None and t >= free_from and a.pl_conf[t] and a.ok[t]:
            d = a.pl_idx[t]
            window = a.ph_by_date[max(0, d - cfg.top_lookback) : d]
            if d - cfg.top_lookback >= 0 and np.isfinite(window).any():
                top, pl = np.nanmax(window), a.pl_val[t]
                if (
                    cfg.pb_min <= (top - pl) / top <= cfg.pb_max
                    and pl > a.ma200[t]
                ):
                    setup = _Setup(pl, d, t)
    return events
