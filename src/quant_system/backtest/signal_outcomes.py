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
from quant_system.quality.prices import price_quality_mask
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
_SESSIONS = NyseSessionClock().calendar.sessions
SKIPPED = ("gap_skip", "stop_void", "entry_invalid")  # accepted triggers that never fill


@dataclass(frozen=True)
class Bars:
    dates: pd.DatetimeIndex
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    atr14: np.ndarray | None  # None: the frame had no atr14 column (native trail then raises)
    valid: np.ndarray | None = None  # bar passes price quality; None means all bars are valid

    @classmethod
    def from_frame(cls, frame: pd.DataFrame) -> Bars:
        frame = frame.sort_values("session_date_ny")
        atr = frame["atr14"].to_numpy(float) if "atr14" in frame else None
        valid = price_quality_mask(frame)
        if "critical_prices_available" in frame:
            valid &= frame["critical_prices_available"].fillna(False).astype(bool)
        return cls(
            pd.DatetimeIndex(pd.to_datetime(frame["session_date_ny"])),
            frame["open"].to_numpy(float),
            frame["high"].to_numpy(float),
            frame["low"].to_numpy(float),
            frame["close"].to_numpy(float),
            atr,
            valid.to_numpy(bool),
        )


@dataclass
class Trade:
    status: str  # pending | gap_skip | stop_void | entry_invalid | entered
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
        if self.status in SKIPPED:
            return self.entry_idx
        if self.status == "entered" and self.exit_idx is not None:
            return self.exit_idx
        return math.inf


def buy_fill(open_price: float, slippage: float) -> float:
    """Next-open buy price including one-sided slippage (shared by every strategy)."""
    return open_price * (1 + slippage)


def sell_fill(price: float, slippage: float) -> float:
    return price * (1 - slippage)


def session_positions(dates: pd.DatetimeIndex) -> np.ndarray:
    """Exchange-calendar position of each date (independent of which rows the data holds)."""
    return _SESSIONS.searchsorted(dates)


def corporate_action_positions(action_dates) -> list[int]:
    """Calendar position of the first session on or after each configured action date.

    Action dates are announced configuration, so they apply even beyond the data cutoff.
    """
    return [int(_SESSIONS.searchsorted(pd.Timestamp(d))) for d in action_dates]


def corporate_action_block(dates: pd.DatetimeIndex, positions: list[int]) -> np.ndarray:
    pos = session_positions(dates)
    block = np.zeros(len(dates), dtype=bool)
    for k in positions:
        block |= np.abs(pos - k) <= CORPORATE_ACTION_WINDOW
    return block


def default_corporate_actions() -> dict[str, list[date]]:
    from quant_system.universe.config import load_backtest_core_config

    return {
        m.symbol: [a.date for a in m.corporate_actions]
        for m in load_backtest_core_config().symbols
    }


def load_common_execution() -> ExecutionConfig:
    return load_buy_the_dip_config(BUY_THE_DIP_CONFIG).execution


def fill_params(
    cfg: TrendPullbackConfig, exits: Exits, common: ExecutionConfig | None
) -> tuple[float, float, float, float]:
    """(slippage, commission, max gap up, max gap down). `common` uses only Buy-the-Dip's."""
    if exits == "common":
        common = common or load_common_execution()
        return (
            common.slippage_bps / 1e4,
            common.commission_bps / 1e4,
            common.maximum_gap_up,
            common.maximum_gap_down,
        )
    return cfg.slippage_bps / 1e4, cfg.commission_bps / 1e4, cfg.max_gap_up, math.inf


def native_exit(
    b: Bars,
    e: int,
    S: float | np.ndarray | None,
    cfg: TrendPullbackConfig,
    forced: int | None = None,
) -> tuple[int | None, str | None, float]:
    """First native exit, judged at the close, of a position entered at row `e`.

    Returns (exit signal row, reason, stop level on that row). While still open the row and
    reason are None and the level is the latest bar's. `forced` is the calendar position of a
    corporate-action exit. `S` may be one stop per row (NaN: none yet).
    """
    if b.atr14 is None:
        raise ValueError("native exits need an atr14 column")
    pos = session_positions(b.dates)
    floors = np.broadcast_to(np.asarray(math.nan if S is None else S, float), b.c.shape)
    runmax, line = -math.inf, math.nan
    level = float(floors[e]) if e < len(b.c) else math.nan
    for j in range(e, len(b.c)):
        usable = b.valid is None or bool(b.valid[j])
        # ratchet: a bad bar or missing ATR neither exits nor moves the stop
        judged = not cfg.trail_ratchet or (usable and np.isfinite(b.atr14[j]))
        if usable or not cfg.trail_ratchet:
            runmax = max(runmax, b.c[j])
        if judged:
            today = runmax - cfg.trail_atr * b.atr14[j]
            line = np.fmax(line, today) if cfg.trail_ratchet else today
            level = float(np.fmax(floors[j], line))
        if forced is not None and pos[j] >= forced:
            return j, "corporate_action", level
        if not judged:
            continue
        if b.c[j] < floors[j]:
            return j, "stop", level
        if b.c[j] < line:
            return j, "trail", level
        if j - e + 1 >= cfg.max_hold:
            return j, "time", level
    return None, None, level


def simulate_trade(
    b: Bars,
    i: int,
    S: float | None,
    atr_ref: float,
    cfg: TrendPullbackConfig,
    exits: Exits,
    common: ExecutionConfig | None,
    action_positions: list[int] | None = None,
) -> Trade:
    """Entry at i+1 open, then the first exit. Only bars up to each decision are read."""
    if exits == "native" and b.atr14 is None:
        raise ValueError("native exits need an atr14 column")
    n, e = len(b.c), i + 1
    if e >= n:
        return Trade("pending", S=S, atr_ref=atr_ref)
    slip, _, gap_up, gap_down = fill_params(cfg, exits, common)
    if not np.isfinite(b.o[e]) or (b.valid is not None and not b.valid[e]):
        return Trade("entry_invalid", entry_idx=e, S=S, atr_ref=atr_ref)
    gap = b.o[e] / b.c[i] - 1
    if gap > gap_up or gap < -gap_down:
        return Trade("gap_skip", entry_idx=e, S=S, atr_ref=atr_ref)
    entry = buy_fill(b.o[e], slip)
    if S is not None and entry <= S:
        return Trade("stop_void", entry_idx=e, S=S, atr_ref=atr_ref)
    trade = Trade("entered", e, entry, S, atr_ref)
    pos = session_positions(b.dates)
    forced = next((k - 1 for k in sorted(action_positions or []) if k > pos[e]), None)
    if exits == "native":
        j, reason, _ = native_exit(b, e, S, cfg, forced)
        if j is None:
            return trade
        trade.exit_signal_idx, trade.exit_reason = j, reason
        if reason == "corporate_action":
            trade.exit_idx, trade.exit_price = j, sell_fill(b.c[j], slip)
        elif j + 1 < n:  # decided at the close, filled at the next open
            trade.exit_idx, trade.exit_price = j + 1, sell_fill(b.o[j + 1], slip)
        return trade
    common = common or load_common_execution()
    stop = entry - common.stop_atr_multiple * atr_ref
    target = entry + common.target_atr_multiple * atr_ref
    if stop <= 0:
        return Trade("stop_void", entry_idx=e, S=S, atr_ref=atr_ref)
    for j in range(e, n):
        if forced is not None and pos[j] >= forced:
            raw, reason = b.c[j], "corporate_action"
        elif b.l[j] <= stop:
            raw, reason = min(b.o[j], stop), "stop"
        elif b.h[j] >= target:
            raw, reason = target, "target"
        elif j - e + 1 >= common.holding_sessions:  # entry day is day 1, as in engine.py
            raw, reason = b.c[j], "time"
        else:
            continue
        trade.exit_signal_idx = trade.exit_idx = j
        trade.exit_price, trade.exit_reason = sell_fill(raw, slip), reason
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
    _, comm, _, _ = fill_params(cfg, exits, common)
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
        "r_floor": np.nan,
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
            atr = b.atr14[i] if b.atr14 is not None else np.nan
            if np.isfinite(atr) and atr > 0:  # floor keeps a tight stop from inflating R
                row["r_floor"] = pnl / max(trade.entry_price - trade.S, 0.5 * atr)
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
        idx = corporate_action_positions(actions.get(symbol, ()))
        block = corporate_action_block(b.dates, idx)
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
