"""Day-by-day loop shared by scans and backtests (trend_pullback only in Phase 3).

Per symbol and day the order is: open fills (entry, pending exit) -> exits -> state update
-> routing (regime only) -> entry. Symbols never interact in Phase 3 (regime and the signal
ETF gate are precomputed per date), so one pass per symbol is the same loop. A trade is
simulated when its trigger is accepted by reading forward bars; that read never feeds back
into any decision on an earlier day (checked by the future-shuffle test).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Protocol

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import (
    SKIPPED,
    Bars,
    Exits,
    corporate_action_block,
    corporate_action_positions,
    default_corporate_actions,
    load_common_execution,
    simulate_trade,
    trade_row,
)
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.structure import add_structure_features, pivot_columns
from quant_system.features.technical import average_true_range
from quant_system.strategy.config import ExecutionConfig, TrendPullbackConfig
from quant_system.strategy.trend_pullback import SymbolArrays, filter_masks, replay_symbol
from quant_system.universe.config import (
    BacktestCoreConfig,
    SectorSignalMapConfig,
    load_backtest_core_config,
    load_sector_signal_map,
)

SCAN_REPLAY_SESSIONS = 400


@dataclass
class LoopResult:
    events: pd.DataFrame  # every trigger with its decision (accepted / chased / ...)
    outcomes: pd.DataFrame  # fills and pending signals; entry_status tells them apart
    replay_start: date | None
    symbols: tuple[str, ...] = field(default_factory=tuple)

    def to_json(self) -> str:
        return self.outcomes.to_json(orient="records", date_format="iso")


class _HasPivotL(Protocol):
    @property
    def pivot_l(self) -> int: ...


def prepare_frame(features: pd.DataFrame, cfg: _HasPivotL) -> pd.DataFrame:
    """Add atr14 / vol_ma20 / atr20 and pivot columns once; sorted per symbol by date."""
    frame = features.copy()
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    frame = frame.sort_values(["symbol", "session_date_ny"]).reset_index(drop=True)
    pivot_l = frame.attrs.get("pivot_l")
    if "pivot_low_confirmed" in frame and pivot_l is None:  # externally supplied columns
        want = pivot_columns(frame, pivot_l=cfg.pivot_l)
        if any(
            not np.array_equal(
                frame[f"pivot_{side}_confirmed"].to_numpy(bool),
                want[f"pivot_{side}_confirmed"].to_numpy(bool),
            )
            for side in ("low", "high")
        ):
            raise ValueError(f"pivot columns in the features do not match pivot_l={cfg.pivot_l}")
        pivot_l = cfg.pivot_l
    if "atr14" not in frame:
        frame = add_structure_features(frame)
    if "atr20" not in frame:
        frame["atr20"] = average_true_range(frame, 20)
    if "pivot_low_confirmed" not in frame:
        frame = frame.join(pivot_columns(frame, pivot_l=cfg.pivot_l))
        pivot_l = cfg.pivot_l
    if pivot_l != cfg.pivot_l:
        raise ValueError(f"features were prepared with pivot_l={pivot_l}, cfg has {cfg.pivot_l}")
    frame.attrs["pivot_l"] = pivot_l
    return frame


def replay_start_for_scan(as_of: date, sessions: int = SCAN_REPLAY_SESSIONS) -> date:
    cal = NyseSessionClock().calendar.sessions
    return cal[cal.get_loc(pd.Timestamp(as_of)) - sessions].date()


def _arrays(group, valid, ok, red, reason, action_dates) -> tuple[SymbolArrays, list[int]]:
    dates = pd.DatetimeIndex(group["session_date_ny"])
    n = len(group)
    idx = group.index

    def pivot(side: str):
        conf = group[f"pivot_{side}_confirmed"].to_numpy(bool)
        pos = np.full(n, -1, dtype=int)
        hit = conf & group[f"pivot_{side}_date"].notna().to_numpy()
        pos[hit] = dates.get_indexer(pd.DatetimeIndex(group[f"pivot_{side}_date"])[hit])
        return conf, group[f"pivot_{side}_value"].to_numpy(float), pos

    pl_conf, pl_val, pl_idx = pivot("low")
    ph_conf, ph_val, ph_idx = pivot("high")
    by_date = np.full(n, np.nan)
    ok_hit = ph_conf & (ph_idx >= 0)
    by_date[ph_idx[ok_hit]] = ph_val[ok_hit]
    corp = corporate_action_positions(action_dates)
    return SymbolArrays(
        symbol=str(group["symbol"].iloc[0]),
        dates=dates,
        o=group["open"].to_numpy(float),
        h=group["high"].to_numpy(float),
        l=group["low"].to_numpy(float),
        c=group["close"].to_numpy(float),
        v=group["volume"].to_numpy(float),
        atr14=group["atr14"].to_numpy(float),
        atr20=group["atr20"].to_numpy(float),
        vol_ma20=group["vol_ma20"].to_numpy(float),
        ma200=group["ma200"].to_numpy(float),
        valid=valid.loc[idx].to_numpy(bool),
        ok=ok.loc[idx].to_numpy(bool),
        red=red.loc[idx].to_numpy(bool),
        corp_block=corporate_action_block(dates, corp),
        pl_conf=pl_conf,
        pl_val=pl_val,
        pl_idx=pl_idx,
        ph_conf=ph_conf,
        ph_val=ph_val,
        ph_idx=ph_idx,
        ph_by_date=by_date,
        filter_reason=reason.loc[idx].to_numpy(object),
    ), corp


def run(
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    *,
    start: date,
    end: date,
    exits: Exits = "native",
    replay_start: date | None = None,
    symbols: tuple[str, ...] | None = None,
    sector_map: SectorSignalMapConfig | None = None,
    core: BacktestCoreConfig | None = None,
    themes: dict[str, str | None] | None = None,
    common: ExecutionConfig | None = None,
    corporate_actions: dict[str, list[date]] | None = None,
    clock: NyseSessionClock | None = None,
    suppress_open: bool = True,
) -> LoopResult:
    """Replay from `replay_start` (default `start`) with an empty state; report [start, end].

    Rows after `end` are dropped before replay, so a scan at `end` cannot see the future.
    """
    clock = clock or NyseSessionClock()
    sector_map = sector_map or load_sector_signal_map()
    core = core or load_backtest_core_config(sector_map=sector_map)
    common = common or (load_common_execution() if exits == "common" else None)
    actions = default_corporate_actions() if corporate_actions is None else corporate_actions
    frame = prepare_frame(features, cfg)
    frame = frame[frame["session_date_ny"] <= pd.Timestamp(end)]
    valid, ok, red, reason = filter_masks(
        frame, cfg, sector_map=sector_map, core=core, themes=themes
    )
    entry_ok = valid.copy()  # the entry bar must pass price quality and the critical gate
    if "critical_prices_available" in frame:
        entry_ok &= frame["critical_prices_available"].fillna(False).astype(bool)
    replay_ts = pd.Timestamp(replay_start or start)
    wanted = symbols or tuple(frame["symbol"].unique())
    event_rows: list[dict] = []
    for symbol, group in frame.groupby("symbol", sort=True):
        if symbol not in wanted:
            continue
        arrays, corp = _arrays(group, valid, ok, red, reason, actions.get(symbol, ()))
        bars = Bars(
            arrays.dates, arrays.o, arrays.h, arrays.l, arrays.c, arrays.atr14,
            entry_ok.loc[group.index].to_numpy(bool),
        )  # fmt: skip

        def execute(i, S, bars=bars, arrays=arrays, corp=corp):
            trade = simulate_trade(bars, i, S, arrays.atr20[i], cfg, exits, common, corp)
            trade.row = trade_row(bars, i, trade, cfg, exits, common, clock)
            return trade

        start_i = int(arrays.dates.searchsorted(replay_ts))
        for event in replay_symbol(arrays, cfg, start_i, execute, suppress_open):
            trade = event.pop("_trade", None)
            if trade is not None:
                event.update({k: v for k, v in trade.row.items() if k != "signal_session"})
            event_rows.append(event)
    events = pd.DataFrame(event_rows)
    if events.empty:
        return LoopResult(events, events.copy(), replay_ts.date(), tuple(wanted))
    in_range = pd.to_datetime(events["signal_session"]).between(
        pd.Timestamp(start), pd.Timestamp(end)
    )
    events = events[in_range].reset_index(drop=True)
    # fills plus live signals (entry_status "pending": triggered on the last bar, no fill yet);
    # gap_skip / stop_void / entry_invalid stay in events only
    status = events.get("entry_status", pd.Series("", index=events.index))
    outcomes = events[status.isin(["entered", "pending"])].reset_index(drop=True)
    return LoopResult(events, outcomes, replay_ts.date(), tuple(wanted))


def replay_consistency(
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    sessions: list[date],
    *,
    window: int = SCAN_REPLAY_SESSIONS,
    **kwargs,
) -> float:
    """Share of `sessions` whose day output differs between a `window`-session replay start
    and a full-history replay. The day output is the set of triggers with their decision
    (entry fills need the next bar, which a scan at that day does not have)."""
    frame = prepare_frame(features, cfg)
    first = frame["session_date_ny"].min().date()
    full = run(frame, cfg, start=first, end=frame["session_date_ny"].max().date(), **kwargs)
    cols = ["symbol", "trigger", "S", "decision"]
    # a trigger on the day's last bar is "pending" there but gap_skip etc. in the full replay
    unfilled = {"pending", *SKIPPED}

    def day_output(events: pd.DataFrame, day: date) -> list:
        if events.empty:
            return []
        rows = events[pd.to_datetime(events["signal_session"]) == pd.Timestamp(day)]
        # On day t a scan only knows the trigger passed the strategy rules; whether the next open
        # fills or skips (gap_skip/stop_void/entry_invalid) is decided at t+1, so treat them alike.
        rows = rows[cols].assign(
            decision=rows["decision"].where(~rows["decision"].isin(unfilled), "accepted")
        )
        return sorted(map(tuple, rows.round(8).itertuples(index=False)))

    cal = NyseSessionClock().calendar.sessions
    bad = 0
    for day in sessions:
        begin = cal[max(0, cal.get_loc(pd.Timestamp(day)) - window)].date()
        part = run(frame, cfg, start=begin, end=day, replay_start=begin, **kwargs)
        bad += day_output(full.events, day) != day_output(part.events, day)
    return bad / len(sessions)
