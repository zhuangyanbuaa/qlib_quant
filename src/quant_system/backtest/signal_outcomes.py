"""Single-entry signal outcomes shared by the scan loop and the comparison backtest.

Entry is the next session's open; exits are either `native` (close-judged, next-open fill)
or `common` (the existing Buy-the-Dip intrabar stop / target / time exit).
`simulate_trade` is the only place entry and exit rules live.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Literal

import numpy as np
import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import PROJECT_ROOT
from quant_system.strategy.config import (
    ExecutionConfig,
    TrendPullbackConfig,
    load_buy_the_dip_config,
)

Exits = Literal["native", "common"]
CORPORATE_ACTION_WINDOW = 5
FORWARD_DAYS = (5, 20, 60)
BUY_THE_DIP_CONFIG = PROJECT_ROOT / "configs/strategy/buy_the_dip.yaml"


@dataclass(frozen=True)
class Bars:
    dates: pd.DatetimeIndex
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    atr14: np.ndarray

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> Bars:
        frame = frame.sort_values("session_date_ny")
        atr = frame["atr14"].to_numpy(float) if "atr14" in frame else np.full(len(frame), np.nan)
        return cls(
            pd.DatetimeIndex(pd.to_datetime(frame["session_date_ny"])),
            frame["open"].to_numpy(float),
            frame["high"].to_numpy(float),
            frame["low"].to_numpy(float),
            frame["close"].to_numpy(float),
            atr,
        )


@dataclass
class Trade:
    status: str  # pending | gap_skip | stop_void | entered
    entry_idx: int | None = None
    entry_price: float | None = None
    S: float | None = None
    atr_ref: float | None = None
    exit_signal_idx: int | None = None
    exit_idx: int | None = None
    exit_price: float | None = None
    exit_reason: str | None = None

    @property
    def is_open(self) -> bool:
        return self.status == "entered" and self.exit_idx is None

    @property
    def free_from(self) -> float:
        """First session whose close may start a new setup for this symbol."""
        if self.status in ("gap_skip", "stop_void"):
            return self.entry_idx
        if self.status == "entered" and self.exit_idx is not None:
            return self.exit_idx
        return math.inf


def corporate_action_indices(dates: pd.DatetimeIndex, action_dates) -> list[int]:
    """Row index of the first session on or after each action date inside the data range."""
    out = []
    for d in action_dates:
        ts = pd.Timestamp(d)
        if dates[0] <= ts <= dates[-1]:
            out.append(int(dates.searchsorted(ts)))
    return out


def corporate_action_block(n: int, indices: list[int]) -> np.ndarray:
    block = np.zeros(n, dtype=bool)
    for k in indices:
        block[max(0, k - CORPORATE_ACTION_WINDOW) : k + CORPORATE_ACTION_WINDOW + 1] = True
    return block


def default_corporate_actions() -> dict[str, list[date]]:
    from quant_system.universe.config import load_backtest_core_config

    return {
        m.symbol: [a.date for a in m.corporate_actions]
        for m in load_backtest_core_config().symbols
    }


def load_common_execution() -> ExecutionConfig:
    return load_buy_the_dip_config(BUY_THE_DIP_CONFIG).execution


def simulate_trade(
    b: Bars,
    i: int,
    S: float | None,
    atr_ref: float,
    cfg: TrendPullbackConfig,
    exits: Exits,
    common: ExecutionConfig | None,
    action_indices: list[int] | None = None,
) -> Trade:
    """Entry at i+1 open, then the first exit. Only bars up to each decision are read."""
    n, e = len(b.c), i + 1
    if e >= n:
        return Trade("pending", S=S, atr_ref=atr_ref)
    slip = cfg.slippage_bps / 1e4
    if b.o[e] / b.c[i] - 1 > cfg.max_gap_up:
        return Trade("gap_skip", entry_idx=e, S=S, atr_ref=atr_ref)
    entry = b.o[e] * (1 + slip)
    if S is not None and entry <= S:
        return Trade("stop_void", entry_idx=e, S=S, atr_ref=atr_ref)
    trade = Trade("entered", e, entry, S, atr_ref)
    forced = next((k - 1 for k in sorted(action_indices or []) if k > e), None)
    if exits == "common":
        common = common or load_common_execution()
        stop = entry - common.stop_atr_multiple * atr_ref
        target = entry + common.target_atr_multiple * atr_ref
        if stop <= 0:
            return Trade("stop_void", entry_idx=e, S=S, atr_ref=atr_ref)
    runmax = -math.inf
    for j in range(e, n):
        runmax = max(runmax, b.c[j])
        if forced is not None and j == forced:
            trade.exit_signal_idx = trade.exit_idx = j
            trade.exit_price = b.c[j] * (1 - slip)
            trade.exit_reason = "corporate_action"
            return trade
        if exits == "common":
            if b.l[j] <= stop:
                raw, reason = min(b.o[j], stop), "stop"
            elif b.h[j] >= target:
                raw, reason = target, "target"
            elif j - e >= common.holding_sessions:
                raw, reason = b.c[j], "time"
            else:
                continue
            trade.exit_signal_idx = trade.exit_idx = j
            trade.exit_price, trade.exit_reason = raw * (1 - slip), reason
            return trade
        if S is not None and b.c[j] < S:
            reason = "stop"
        elif b.c[j] < runmax - cfg.trail_atr * b.atr14[j]:
            reason = "trail"
        elif j - e + 1 >= cfg.max_hold:
            reason = "time"
        else:
            continue
        trade.exit_signal_idx, trade.exit_reason = j, reason
        if j + 1 < n:  # decided at the close, filled at the next open
            trade.exit_idx, trade.exit_price = j + 1, b.o[j + 1] * (1 - slip)
        return trade
    return trade


def trade_row(
    b: Bars,
    i: int,
    trade: Trade,
    cfg: TrendPullbackConfig,
    exits: Exits,
    common: ExecutionConfig | None,
    clock: NyseSessionClock,
) -> dict:
    """Flatten a trade into the 3.5 output record."""
    session = b.dates[i].date()
    nxt = clock.next_session(session)
    row = {
        "signal_session": session,
        "earliest_order_time_utc": clock.session_open_utc(nxt),
        "entry_status": trade.status,
        "entry_session": b.dates[trade.entry_idx].date() if trade.entry_idx is not None else None,
        "entry_price": trade.entry_price,
        "S": trade.S,
        "exit_signal_session": None,
        "exit_session": None,
        "exit_price": trade.exit_price,
        "exit_reason": trade.exit_reason,
        "return_pct": np.nan,
        "r_multiple": np.nan,
        "r_structural": np.nan,
        "open": trade.is_open,
        "truncated": i + max(FORWARD_DAYS) >= len(b.c),
        "exits": exits,
    }
    for k in FORWARD_DAYS:
        row[f"fwd_{k}"] = b.c[i + k] / b.c[i] - 1 if i + k < len(b.c) else np.nan
    if trade.exit_signal_idx is not None:
        row["exit_signal_session"] = b.dates[trade.exit_signal_idx].date()
    if trade.exit_idx is not None:
        row["exit_session"] = b.dates[trade.exit_idx].date()
        comm = cfg.commission_bps / 1e4
        pnl = trade.exit_price - trade.entry_price - comm * (trade.entry_price + trade.exit_price)
        row["return_pct"] = pnl / trade.entry_price
        risk = None
        if exits == "common":
            risk = (common or load_common_execution()).stop_atr_multiple * trade.atr_ref
        elif trade.S is not None:
            risk = trade.entry_price - trade.S
        if risk and risk > 0:
            row["r_multiple"] = pnl / risk
        if trade.S is not None and trade.entry_price > trade.S:
            row["r_structural"] = pnl / (trade.entry_price - trade.S)
    return row


def evaluate_signal_outcomes(
    signals: pd.DataFrame,
    bars: pd.DataFrame,
    config: TrendPullbackConfig,
    exits: Exits = "native",
    *,
    common: ExecutionConfig | None = None,
    corporate_actions: dict[str, list[date]] | None = None,
    clock: NyseSessionClock | None = None,
) -> pd.DataFrame:
    """Outcomes for signals(symbol, signal_session[, S, atr20]) over bars(symbol, OHLC[, atr14]).

    Signals dropped by dedup (an earlier signal of the symbol is still unexited) or by the
    corporate-action window are counted in `result.attrs["dropped"]`.
    """
    clock = clock or NyseSessionClock()
    if exits == "common":
        common = common or load_common_execution()
    actions = default_corporate_actions() if corporate_actions is None else corporate_actions
    dropped = {"dedup": 0, "corporate_action": 0}
    rows = []
    for symbol, sigs in signals.groupby("symbol", sort=True):
        b = Bars.from_frame(bars[bars["symbol"] == symbol])
        idx = corporate_action_indices(b.dates, actions.get(symbol, ()))
        block = corporate_action_block(len(b.c), idx)
        sigs = sigs.assign(_d=pd.to_datetime(sigs["signal_session"])).sort_values("_d")
        free_from = 0.0
        for _, sig in sigs.iterrows():
            i = int(b.dates.get_loc(sig["_d"]))
            if i < free_from:
                dropped["dedup"] += 1
                continue
            if block[i]:
                dropped["corporate_action"] += 1
                continue
            S = sig["S"] if "S" in sig and pd.notna(sig["S"]) else None
            atr_ref = float(sig["atr20"]) if "atr20" in sig and pd.notna(sig["atr20"]) else np.nan
            trade = simulate_trade(b, i, S, atr_ref, config, exits, common, idx)
            free_from = trade.free_from
            rows.append({"symbol": symbol, **trade_row(b, i, trade, config, exits, common, clock)})
    out = pd.DataFrame(rows)
    out.attrs["dropped"] = dropped
    return out
