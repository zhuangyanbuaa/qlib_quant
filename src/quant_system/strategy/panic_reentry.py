"""Panic re-entry state machine (Phase 5.3): a signal layer and a per-symbol trade layer.

Signal layer: pure function of the signal ETF and ^VIX (IDLE -> ALERT -> ARMED -> end), blind to
which symbols trade. Trade layer: every (symbol, signal episode) is replayed independently from
its ALERT day, whether or not the symbol still holds an earlier episode.
`replay_panic` is the single entry point shared by scans and backtests. Daily order per symbol:
open fills -> exits -> (signal layer, precomputed) -> tracker update -> entry. A day with an
exit never also enters. Fills use `buy_fill` / `sell_fill` of signal_outcomes.
"""

from __future__ import annotations

import json
import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import buy_fill, sell_fill, session_positions
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.events import EarningsEvent, earnings_blackout_series
from quant_system.strategy.config import PanicReentryConfig
from quant_system.universe.config import load_sector_signal_map

IDLE, ALERT, ARMED = 0, 1, 2
STATE_NAMES = {IDLE: "IDLE", ALERT: "ALERT", ARMED: "ARMED"}
# Scans and backtests must both replay the full history from this fixed start. A partial-window
# replay is not guaranteed to match the full history (measured signal-layer drift about 250
# trading days, about 500 including positions), so it must not be used for live signals.
FULL_HISTORY_START = date(2010, 3, 1)
BREAKOUT_VOLUME_MULT = 1.2
WICK_MIN = 0.5
STOP_ATR_BUFFER = 0.5
TP_FRACTION = 1 / 3
REQUIRED = [
    "symbol", "session_date_ny", "open", "high", "low", "close", "volume", "atr14", "vol_ma20",
    "ma50", "ma20_slope5", "lower_wick_ratio", "drawdown60",
]  # fmt: skip


FILL_COLUMNS = [
    "symbol", "signal_symbol", "episode", "kind", "batch", "trigger", "signal_session",
    "earliest_order_time_utc", "fill_session", "price", "weight", "S", "fraction",
]  # fmt: skip
EPISODE_COLUMNS = [
    "symbol", "signal_symbol", "episode", "alert_date", "armed_date", "B_sym", "B_sym_date",
    "B_sig_pos", "signal_session", "earliest_order_time_utc", "fill_session", "status", "weight",
    "exit_signal_session", "exit_session", "exit_reason", "partial_tp_session", "risk",
    "return_pct", "r_multiple",
    *(f"batch{b}_{k}" for b in (1, 2, 3) for k in ("signal_session", "fill_session", "price",
                                                    "trigger")),
    "mtm_return",
]  # fmt: skip
DAILY_COLUMNS = [
    "symbol", "signal_symbol", "alert_date", "session_date", "signal_state", "sig_episode", "state",
    "B_sym",
    "S", "batches", "trigger", "decision", "fill", "exit_signal", "P", "Z_lo", "Z_hi", "H1", "H0",
]  # fmt: skip


# ---- inputs -----------------------------------------------------------------------------------


def prepare_panic_frame(features: pd.DataFrame, cfg: PanicReentryConfig) -> pd.DataFrame:
    """Add structure columns and pivot columns once (same helper as the trend loop)."""
    from quant_system.strategy.daily_loop import prepare_frame

    return prepare_frame(features, cfg)


@dataclass
class _Arr:
    symbol: str
    dates: pd.DatetimeIndex
    cal: np.ndarray  # exchange-calendar position of each row
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray  # noqa: E741
    c: np.ndarray
    v: np.ndarray
    atr14: np.ndarray
    vol_ma20: np.ndarray
    ma50: np.ndarray
    slope5: np.ndarray
    wick: np.ndarray
    dd60: np.ndarray
    valid: np.ndarray
    pl: list = field(default_factory=list)  # (pivot_idx, value, confirm_idx), by confirm order
    ph: list = field(default_factory=list)


def _arrays(group: pd.DataFrame, valid: pd.Series) -> _Arr:
    dates = pd.DatetimeIndex(group["session_date_ny"])
    f = lambda col: group[col].to_numpy(float)  # noqa: E731
    arr = _Arr(
        str(group["symbol"].iloc[0]), dates, session_positions(dates), f("open"), f("high"),
        f("low"), f("close"), f("volume"), f("atr14"), f("vol_ma20"), f("ma50"), f("ma20_slope5"),
        f("lower_wick_ratio"), f("drawdown60"), valid.loc[group.index].to_numpy(bool),
    )  # fmt: skip
    for side, out in (("low", arr.pl), ("high", arr.ph)):
        conf = group[f"pivot_{side}_confirmed"].to_numpy(bool)
        pdate = pd.DatetimeIndex(group[f"pivot_{side}_date"])
        value = group[f"pivot_{side}_value"].to_numpy(float)
        for t in np.flatnonzero(conf):
            out.append((int(dates.get_loc(pdate[t])), float(value[t]), int(t)))
    return arr


# ---- signal layer -----------------------------------------------------------------------------


@dataclass
class SignalSeries:
    symbol: str
    dates: pd.DatetimeIndex
    state: np.ndarray
    episode: np.ndarray  # -1 when idle (the end day still carries the ended episode)
    b_sig: np.ndarray
    end_reason: np.ndarray
    episodes: list[dict]
    valid: np.ndarray

    def frame(self, start_i: int, end_i: int) -> pd.DataFrame:
        sl = slice(start_i, end_i + 1)
        return pd.DataFrame(
            {
                "signal_symbol": self.symbol,
                "session_date": self.dates[sl].date,
                "state": [STATE_NAMES[s] for s in self.state[sl]],
                "episode": self.episode[sl],
                "B_sig": self.b_sig[sl],
                "end_reason": self.end_reason[sl],
            }
        )


def signal_layer(
    arr: _Arr, vix: np.ndarray, cfg: PanicReentryConfig, start_i: int, end_i: int
) -> SignalSeries:
    """Depends only on the signal ETF and ^VIX. Invalid bars carry the state unchanged."""
    n = len(arr.c)
    state = np.zeros(n, np.int8)
    episode = np.full(n, -1)
    b_sig = np.full(n, np.nan)
    end_reason = np.full(n, "", dtype=object)
    cur, rearm, B, e, a_idx = IDLE, True, math.nan, -1, -1
    last_end = -1  # signal-layer bar where the previous episode ended (-1: replay start)
    episodes: list[dict] = []
    for t in range(start_i, end_i + 1):
        ended = ""
        if arr.valid[t]:
            cond_a = vix[t] > cfg.vix_th
            cond_b = (
                arr.dd60[t] >= cfg.dd_th
                and arr.v[t] >= cfg.vol_mult * arr.vol_ma20[t]
                and arr.wick[t] >= WICK_MIN
            )
            panic = bool(cond_a or cond_b)  # NaN comparisons are False
            if cur == IDLE:
                # (b) cooldown: end day is day 0; invalid bars never open an ALERT but the
                # calendar position still advances. Not applicable before the first episode.
                if rearm and panic and cfg.rearm_cooldown is not None and last_end >= 0 and (
                    arr.cal[t] - arr.cal[last_end] >= cfg.rearm_cooldown
                ):
                    rearm = False
                if rearm:
                    rearm = rearm and panic  # (a) needs one calm day, then a fresh panic
                elif panic:
                    e, a_idx, B, cur = e + 1, t, arr.l[t], ALERT
                    episodes.append(
                        {"episode": e, "alert_idx": t, "armed_idx": None, "end_idx": None,
                         "end_reason": None, "B_sig": B}
                    )
            elif t > a_idx:  # the ALERT day itself never arms (conservative)
                age = int(arr.cal[t] - arr.cal[a_idx])
                if cur == ALERT:
                    B = min(B, arr.l[t])
                    if arr.c[t] >= B + cfg.rebound_atr * arr.atr14[t]:
                        cur = ARMED
                        episodes[e].update(armed_idx=t, B_sig=B)
                    elif age >= cfg.alert_timeout:
                        ended = "alert_timeout"
                elif arr.c[t] < B:
                    ended = "structure_fail"
                elif age >= cfg.entry_window:
                    ended = "entry_window"
            if ended:
                episodes[e].update(end_idx=t, end_reason=ended, B_sig=B)
            if ended:
                cur, rearm, last_end = IDLE, True, t
        state[t] = cur
        episode[t] = e if (cur != IDLE or ended) else -1
        b_sig[t] = B if (cur != IDLE or ended) else math.nan
        end_reason[t] = ended
        if not ended and cur == IDLE:
            B = math.nan
    return SignalSeries(arr.symbol, arr.dates, state, episode, b_sig, end_reason, episodes,
                        arr.valid)  # fmt: skip


def signal_episodes(series: SignalSeries) -> pd.DataFrame:
    rows = []
    for ep in series.episodes:
        d = lambda i: series.dates[i].date() if i is not None else None  # noqa: E731
        rows.append(
            {
                "signal_symbol": series.symbol, "episode": ep["episode"],
                "alert_date": d(ep["alert_idx"]), "armed_date": d(ep["armed_idx"]),
                "end_date": d(ep["end_idx"]), "end_reason": ep["end_reason"] or "open",
                "B_sig": ep["B_sig"],
            }
        )
    return pd.DataFrame(rows)


# ---- trade layer ------------------------------------------------------------------------------


@dataclass
class _Fill:
    batch: int
    trigger: str
    signal_idx: int
    fill_idx: int
    price: float
    w: float
    s_fill: float
    rem: float = 1.0


@dataclass
class _Tracker:
    e: int  # signal-layer episode this tracker belongs to
    b_idx: int
    B: float
    hl_used: set = field(default_factory=set)
    fills: list = field(default_factory=list)
    exits: list = field(default_factory=list)  # (batch, signal_idx, fill_idx, price, f, reason)
    S: float = math.nan
    first_cal: int = 0
    max_c: float = -math.inf
    h1_broken: float | None = None
    b_sig_pos: float = math.nan
    partial_done: bool = False
    done: bool = False
    alert_idx: int = 0

    @property
    def batches(self) -> set[int]:
        return {f.batch for f in self.fills}


def _sig_view(sig: SignalSeries, sig_arr: _Arr, cal_dates: pd.DatetimeIndex):
    """Signal-layer arrays aligned to the symbol's rows.

    state / episode carry the latest signal-ETF bar at or before each row (an invalid or missing
    ETF bar keeps the previous state). `ok` marks rows whose own-date ETF bar is valid; only
    entries and the ETF structure check need it. Close is NaN where not ok.
    """
    pos = sig.dates.get_indexer(cal_dates)
    last = sig.dates.searchsorted(cal_dates, side="right") - 1
    has = last >= 0
    safe = np.where(has, last, 0)
    exact = np.where(pos >= 0, pos, 0)
    ok = (pos >= 0) & sig.valid[exact]
    return (
        np.where(has, sig.state[safe], -1),
        np.where(has, sig.episode[safe], -1),
        ok,
        np.where(ok, sig_arr.c[exact], np.nan),
    )


def _replay_symbol(arr, sig, sig_arr, cfg, start_i, end_i, gate_ok, signal_symbol):
    """One independent replay per signal episode; overlapping positions never interact."""
    view = _sig_view(sig, sig_arr, arr.dates)
    out: tuple[list, list, list] = ([], [], [])
    for e in range(len(sig.episodes)):
        a0 = max(int(arr.dates.searchsorted(sig.dates[sig.episodes[e]["alert_idx"]])), start_i)
        for acc, part in zip(
            out,
            _replay_episode(arr, sig, cfg, e, a0, end_i, gate_ok, signal_symbol, view),
            strict=True,
        ):
            acc.extend(part)
    return out


def _replay_episode(arr, sig, cfg, e, a0, end_i, gate_ok, signal_symbol, view):
    n = len(arr.c)
    slip, comm = cfg.slippage_bps / 1e4, cfg.commission_bps / 1e4
    s_state, s_ep, s_ok, s_close = view
    alert_date = sig.dates[sig.episodes[e]["alert_idx"]].date()
    pct = cfg.batch_pcts
    kl = kh = 0
    started = False  # one tracker per episode: after the exit nothing is re-created
    tr: _Tracker | None = None
    pend_entry: dict | None = None
    pend_exit: tuple | None = None
    episodes: list[dict] = []
    fills_out: list[dict] = []
    daily: list[dict] = []

    def finalize(tr: _Tracker, last_idx: int) -> None:
        sig_ep = sig.episodes[tr.e]
        w = {f.batch: f for f in tr.fills}
        tag = f"{arr.symbol}:{arr.dates[tr.alert_idx].date()}"
        risk = sum(f.w * (f.price - f.s_fill) / f.price for f in tr.fills)
        ret = 0.0
        for f in tr.fills:
            legs = [x for x in tr.exits if x[0] == f.batch]
            ret += f.w * (
                sum(x[4] * (x[3] / f.price - 1 - comm * x[3] / f.price) for x in legs) - comm
            )
        closed = tr.done
        last_exit = next((x for x in reversed(tr.exits) if x[5] != "take_profit"), None)
        first = tr.fills[0]
        row = {
            "symbol": arr.symbol, "signal_symbol": signal_symbol, "episode": tag,
            "alert_date": sig.dates[sig_ep["alert_idx"]].date(),
            "armed_date": (
                sig.dates[sig_ep["armed_idx"]].date() if sig_ep["armed_idx"] is not None else None
            ),
            "B_sym": tr.B, "B_sym_date": arr.dates[tr.b_idx].date(), "B_sig_pos": tr.b_sig_pos,
            "signal_session": arr.dates[first.signal_idx].date(),
            "earliest_order_time_utc": _clock.session_open_utc(
                _clock.next_session(arr.dates[first.signal_idx].date())
            ),
            "fill_session": arr.dates[first.fill_idx].date(),
            "status": "closed" if closed else "open",
            "weight": sum(f.w for f in tr.fills),
            "exit_signal_session": (
                arr.dates[last_exit[1]].date() if closed and last_exit else None
            ),
            "exit_session": arr.dates[last_exit[2]].date() if closed and last_exit else None,
            "exit_reason": last_exit[5] if closed and last_exit else None,
            "partial_tp_session": next(
                (arr.dates[x[2]].date() for x in tr.exits if x[5] == "take_profit"), None
            ),
            "risk": risk,
            "return_pct": ret if closed else math.nan,
            "r_multiple": ret / risk if closed and risk > 0 else math.nan,
        }
        for b in (1, 2, 3):
            f = w.get(b)
            row[f"batch{b}_signal_session"] = arr.dates[f.signal_idx].date() if f else None
            row[f"batch{b}_fill_session"] = arr.dates[f.fill_idx].date() if f else None
            row[f"batch{b}_price"] = f.price if f else math.nan
            row[f"batch{b}_trigger"] = f.trigger if f else None
        if not closed:  # mark open positions to the last close (no costs), for reports only
            mtm = sum(
                f.w * f.rem * (arr.c[last_idx] / f.price - 1) for f in tr.fills
            ) + sum(
                f.w * sum(x[4] * (x[3] / f.price - 1) for x in tr.exits if x[0] == f.batch)
                for f in tr.fills
            )
            row["mtm_return"] = mtm
        episodes.append(row)
        for f in tr.fills:
            fills_out.append(_fill_row(arr, signal_symbol, tag, "entry", f.batch, f.trigger,
                                       f.signal_idx, f.fill_idx, f.price, f.w, f.s_fill, None))
        for x in tr.exits:
            fills_out.append(_fill_row(arr, signal_symbol, tag, "exit", x[0], x[5], x[1], x[2],
                                       x[3], None, None, x[4]))

    def fill_exit(t: int) -> None:
        nonlocal pend_exit, tr
        kind, reason, sidx = pend_exit
        pend_exit = None
        price = sell_fill(arr.o[t], slip)
        for f in tr.fills:
            frac = f.rem if kind == "full" else min(f.rem, TP_FRACTION)
            if frac > 0:
                tr.exits.append((f.batch, sidx, t, price, frac, reason))
                f.rem -= frac
        if kind == "full":
            tr.done = True
            finalize(tr, t)
            tr = None  # the episode is over; the loop ends
        else:
            tr.partial_done = True

    for t in range(0, end_i + 1):
        while kl < len(arr.pl) and arr.pl[kl][2] <= t:
            kl += 1
        while kh < len(arr.ph) and arr.ph[kh][2] <= t:
            kh += 1
        if t < a0:
            continue
        fill_note = ""
        bar_ok = bool(arr.valid[t]) and math.isfinite(arr.o[t])
        # 1. open fills: pending exit first, then the pending entry
        if pend_exit is not None and bar_ok:
            fill_note = f"exit:{pend_exit[1]}"
            fill_exit(t)
        if pend_entry is not None:
            p, pend_entry = pend_entry, None
            adjacent = arr.cal[t] - arr.cal[p["signal_idx"]] == 1
            if not (bar_ok and adjacent):
                fill_note = f"batch{p['batch']}:entry_invalid"
            else:
                price = buy_fill(arr.o[t], slip)
                s_new = p["S"] if math.isnan(tr.S) else max(tr.S, p["S"])
                if price <= s_new:
                    fill_note = f"batch{p['batch']}:stop_void"
                else:
                    first = not tr.fills
                    tr.S = s_new
                    tr.fills.append(
                        _Fill(p["batch"], p["trigger"], p["signal_idx"], t, price, p["w"], s_new)
                    )
                    if first:
                        # B_sig is frozen once ARMED, which every first fill requires
                        tr.first_cal, tr.b_sig_pos = int(arr.cal[t]), sig.episodes[tr.e]["B_sig"]
                    if p["trigger"] == "breakout":
                        tr.h1_broken = p["h1"]
                    fill_note = f"batch{p['batch']}:filled"
        row = {
            "symbol": arr.symbol, "signal_symbol": signal_symbol, "alert_date": alert_date,
            "session_date": arr.dates[t].date(),
            "signal_state": STATE_NAMES.get(int(s_state[t]), "NA"),
            "sig_episode": int(s_ep[t]), "state": "flat", "B_sym": math.nan, "S": math.nan,
            "batches": "", "trigger": "", "decision": "", "fill": fill_note, "exit_signal": "",
        }  # fmt: skip
        if not arr.valid[t]:
            row["decision"] = "invalid_bar"
            daily.append(row)
            continue
        # 2. tracker create / update (this episode only)
        live = s_state[t] in (ALERT, ARMED) and int(s_ep[t]) == e
        if tr is None and live and not started:
            started = True
            seg = np.where(arr.valid[a0 : t + 1], arr.l[a0 : t + 1], np.inf)  # NaN-safe anchor
            b = a0 + int(np.argmin(seg))
            tr = _Tracker(e, b, float(arr.l[b]), alert_idx=a0)
        elif tr is not None and not tr.fills and live and arr.l[t] < tr.B:
            # new low before the first fill: re-anchor, consumed crosses are cleared
            tr.b_idx, tr.B, tr.hl_used = t, float(arr.l[t]), set()
        if tr is not None and not tr.fills and not live:
            tr = None  # the signal layer ended before any fill
        exited = False
        # 3. exits (only with a position and no exit already pending)
        if tr is not None and tr.fills and not tr.done and pend_exit is None:
            c = arr.c[t]
            tr.max_c = max(tr.max_c, c)
            atr = arr.atr14[t]
            sig_fail = bool(s_ok[t] and s_close[t] < tr.b_sig_pos)
            age = int(arr.cal[t] - tr.first_cal)
            floating = sum(f.w * (c / f.price - 1) for f in tr.fills)
            risk = sum(f.w * (f.price - f.s_fill) / f.price for f in tr.fills)
            reason = None
            if sig_fail or c < tr.B:
                reason, kind = "structure_fail", "full"
            elif c < tr.S:
                reason, kind = "stop", "full"
            elif 3 in tr.batches and c < tr.max_c - cfg.trail_atr * atr:
                reason, kind = "trail", "full"
            elif not tr.partial_done and risk > 0 and floating >= cfg.tp_r * risk:
                reason, kind = "take_profit", "partial"
            elif 2 not in tr.batches and age >= cfg.stall_timeout:
                reason, kind = "stall", "full"
            elif age >= cfg.max_hold_sessions:
                reason, kind = "max_hold", "full"
            if reason:
                pend_exit, exited = (kind, reason, t), True
                row["exit_signal"] = reason
        # 4. entry
        entering = (
            tr is not None and not tr.done and not exited and pend_entry is None
            and pend_exit is None and s_ok[t] and s_state[t] == ARMED and int(s_ep[t]) == tr.e
            and t >= 1 and np.isfinite(arr.atr14[t])
        )  # fmt: skip
        if entering:
            pend_entry, note = _entry_decision(
                arr, tr, cfg, t, kl, kh, gate_ok, pct, n_last=(t == n - 1)
            )
            row["trigger"], row["decision"] = note
        if tr is not None:
            row["state"] = "holding" if tr.fills else "watch"
            row["B_sym"], row["S"] = tr.B, tr.S
            row["batches"] = "".join(str(b) for b in sorted(tr.batches))
            h1t, _, p, h0 = _levels(arr, tr, cfg, kl, kh)
            row["P"], row["H0"] = p, h0
            row["H1"] = h1t[1] if h1t else None
            if p is not None and math.isfinite(arr.atr14[t]):
                half = cfg.zone_k * arr.atr14[t]
                row["Z_lo"], row["Z_hi"] = p - half, p + half
        daily.append(row)
        if tr is None:
            break
    if tr is not None and tr.fills and not tr.done:
        finalize(tr, min(end_i, n - 1))
    return episodes, fills_out, daily


def _levels(arr, tr, cfg, kl, kh):
    """Key levels at the current bar: (latest swing-high pivot H1, latest swing-low pivot,
    hold pivot P, pre-B high H0). Shared by entry decisions and the daily state."""
    pl, ph = arr.pl, arr.ph
    h1t = ph[kh - 1] if kh and ph[kh - 1][0] > tr.b_idx else None
    low_t = pl[kl - 1] if kl and pl[kl - 1][0] > tr.b_idx else None
    p = tr.h1_broken if tr.h1_broken is not None else (low_t[1] if low_t else None)
    lo = arr.cal[tr.b_idx] - cfg.h0_lookback
    window = np.flatnonzero((arr.cal >= lo) & (np.arange(len(arr.cal)) < tr.b_idx))
    highs = [x[1] for x in ph[:kh] if window.size and window[0] <= x[0] < tr.b_idx]
    h0 = max(highs) if highs else (arr.h[window].max() if window.size else None)
    return h1t, low_t, p, h0


def _entry_decision(arr, tr, cfg, t, kl, kh, gate_ok, pct, n_last):
    """Triggers in priority order (batch 2 cross, hold, trend); a vetoed one is consumed alone.

    The first trigger that fires and passes the chase and earnings checks is accepted; a vetoed
    trigger lets the next priority evaluate on the same day. With no accepted trigger the first
    veto is reported.
    """
    pl, ph = arr.pl, arr.ph
    c, atr = arr.c, arr.atr14[t]
    h1t, low_t, p_hold, h0 = _levels(arr, tr, cfg, kl, kh)
    h1 = h1t[1] if h1t else None
    filled = tr.batches

    def fire_second():
        if 2 in filled or pct[1] <= 0:
            return None
        if (
            h1 is not None and c[t] > h1 >= c[t - 1]
            and arr.v[t] >= BREAKOUT_VOLUME_MULT * arr.vol_ma20[t]
        ):  # fmt: skip
            return "breakout"
        first_high = next((x for x in ph[:kh] if x[0] > tr.b_idx), None)
        hl = None
        if first_high is not None:
            hl = next(
                (x for x in reversed(pl[:kl]) if x[0] > first_high[0] and x[1] > tr.B), None
            )
        if (
            hl is not None and hl[2] not in tr.hl_used
            and 0 <= t - hl[2] < cfg.hl_window and c[t] > arr.h[t - 1]
        ):  # fmt: skip
            tr.hl_used.add(hl[2])
            return "higher_low"
        return None

    def fire_hold():
        if 1 in filled or pct[0] <= 0:
            return None
        p = p_hold
        if p is None:
            return None
        zu, zl = p + cfg.zone_k * atr, p - cfg.zone_k * atr
        hi_idx = h1t[0] if h1t else tr.b_idx

        def hold_at(k: int) -> bool:
            ok = arr.l[k] <= zu and c[k] >= zl and c[k] > tr.B
            ok = ok and (arr.wick[k] >= WICK_MIN or c[k] > arr.o[k])
            if ok and cfg.require_low_vol_pullback:
                ok = bool(np.mean(arr.v[hi_idx : k + 1]) < arr.vol_ma20[k])
            return bool(ok)

        return "hold" if hold_at(t) and not hold_at(t - 1) else None

    def fire_trend():
        if 3 in filled or pct[2] <= 0:
            return None
        if (
            h0 is not None and c[t] > h0 >= c[t - 1] and c[t] > arr.ma50[t] and arr.slope5[t] > 0
        ):  # fmt: skip
            return "trend"
        return None

    swing = low_t[1] - STOP_ATR_BUFFER * atr if low_t else None
    veto = None
    for fire in (fire_second, fire_hold, fire_trend):
        trigger = fire()
        if trigger is None:
            continue
        batch = {"hold": 1, "breakout": 2, "higher_low": 2, "trend": 3}[trigger]
        h1_broken = tr.h1_broken is not None
        w = cfg.stage1_after_breakout_pct if batch == 1 and h1_broken else pct[batch - 1]
        if not filled:  # stop for this fill
            if batch == 1:
                p = tr.h1_broken if h1_broken else low_t[1]
                s_cand = p - cfg.zone_k * atr - STOP_ATR_BUFFER * atr
            else:
                s_cand = swing if swing is not None else tr.B - STOP_ATR_BUFFER * atr
            s_ref = s_cand
        else:
            s_cand = swing if (batch == 2 and swing is not None) else tr.S
            s_ref = max(tr.S, s_cand)
        if (c[t] - s_ref) / atr > cfg.max_entry_atr:
            veto = veto or (trigger, "chased")
        elif not gate_ok[t]:
            veto = veto or (trigger, "earnings")
        elif n_last:
            return None, (trigger, "pending")  # no next bar yet: a live signal, not a fill
        else:
            order = {"batch": batch, "trigger": trigger, "signal_idx": t, "S": s_cand, "w": w,
                     "h1": h1 if trigger == "breakout" else None}  # fmt: skip
            return order, (trigger, "accepted")
    return None, veto or ("", "")


_clock = NyseSessionClock()


def _fill_row(arr, signal_symbol, tag, kind, batch, trigger, sidx, fidx, price, w, s_fill, frac):
    sig_day = arr.dates[sidx].date()
    return {
        "symbol": arr.symbol, "signal_symbol": signal_symbol, "episode": tag, "kind": kind,
        "batch": batch, "trigger": trigger, "signal_session": sig_day,
        "earliest_order_time_utc": _clock.session_open_utc(_clock.next_session(sig_day)),
        "fill_session": arr.dates[fidx].date(), "price": price, "weight": w, "S": s_fill,
        "fraction": frac,
    }  # fmt: skip


# ---- public entry point -----------------------------------------------------------------------


@dataclass
class PanicResult:
    signal_states: pd.DataFrame  # per signal ETF and day
    episodes: pd.DataFrame  # one row per traded symbol episode
    fills: pd.DataFrame  # entry and exit legs (exit legs are per batch)
    daily_state: pd.DataFrame  # per symbol and day: tracker state, trigger, decision
    signal_episodes: pd.DataFrame = field(default_factory=pd.DataFrame)

    def to_json(self) -> str:
        return json.dumps(
            json.loads(self.episodes.to_json(orient="records", date_format="iso")), indent=2
        )


def replay_panic(
    features: pd.DataFrame,
    cfg: PanicReentryConfig,
    *,
    symbols: Sequence[str],
    signal_map: Mapping[str, str],
    start: date,
    end: date,
    earnings: Mapping[str, Sequence[EarningsEvent]] | None = None,
    etf_symbols: Collection[str] = (),
) -> PanicResult:
    """Replay [start, end] from an empty state (every signal layer needs re-arming first).

    Rows after `end` are dropped, so a scan cannot see the future. Symbols outside the explicit
    ETF set (sector signal ETFs, default, SOXX/QQQ/SPY, `etf_symbols`) need `earnings`; without
    events they are never executable (earnings_unknown).
    """
    frame = prepare_panic_frame(features, cfg)
    missing = [c for c in REQUIRED if c not in frame]
    if missing:
        raise ValueError(f"replay_panic missing columns: {missing}")
    frame = frame[frame["session_date_ny"] <= pd.Timestamp(end)]
    valid = price_quality_mask(frame)
    if "critical_prices_available" in frame:
        valid &= frame["critical_prices_available"].fillna(False).astype(bool)
    vix_rows = frame[frame["symbol"] == "^VIX"]
    if vix_rows.empty:
        raise ValueError("replay_panic needs ^VIX rows")
    # an invalid ^VIX bar is NaN: condition A cannot fire on it
    vix_by_date = vix_rows["close"].where(valid.loc[vix_rows.index]).set_axis(
        vix_rows["session_date_ny"]
    )
    groups = {s: g for s, g in frame.groupby("symbol", sort=True)}
    sector_map = load_sector_signal_map()
    etfs = {
        *(s.upper() for s in sector_map.sector_signal_etf.values()), sector_map.default.upper(),
        "SOXX", "QQQ", "SPY", *(s.upper() for s in etf_symbols),
    }  # fmt: skip
    start_ts = pd.Timestamp(start)
    cache: dict[str, tuple[_Arr, SignalSeries, int, int]] = {}

    def signal_of(etf: str):
        if etf not in cache:
            if etf not in groups:
                raise ValueError(f"signal ETF {etf} missing from features")
            arr = _arrays(groups[etf], valid)
            s_i = int(arr.dates.searchsorted(start_ts))
            vix = vix_by_date.reindex(arr.dates).to_numpy(float)
            e_i = len(arr.c) - 1
            cache[etf] = (arr, signal_layer(arr, vix, cfg, s_i, e_i), s_i, e_i)
        return cache[etf]

    sig_frames, sig_eps, eps, fls, days = [], [], [], [], []
    for etf in dict.fromkeys(signal_map[s] for s in symbols):
        arr, series, s_i, e_i = signal_of(etf)
        sig_frames.append(series.frame(s_i, e_i))
        sig_eps.append(signal_episodes(series))
    for symbol in symbols:
        etf = signal_map[symbol]
        if symbol not in groups:
            raise ValueError(f"symbol {symbol} missing from features")
        sig_arr, series, _, _ = signal_of(etf)
        arr = sig_arr if symbol == etf else _arrays(groups[symbol], valid)
        start_i = int(arr.dates.searchsorted(start_ts))
        gate_ok = _earnings_ok(arr, symbol, etfs, earnings)
        e, f, d = _replay_symbol(arr, series, sig_arr, cfg, start_i, len(arr.c) - 1, gate_ok, etf)
        eps += e
        fls += f
        days += d
    return PanicResult(
        pd.concat(sig_frames, ignore_index=True) if sig_frames else pd.DataFrame(),
        pd.DataFrame(eps, columns=EPISODE_COLUMNS),
        pd.DataFrame(fls, columns=FILL_COLUMNS),
        pd.DataFrame(days, columns=DAILY_COLUMNS),
        pd.concat(sig_eps, ignore_index=True) if sig_eps else pd.DataFrame(),
    )


def _earnings_ok(arr, symbol, etfs, earnings) -> np.ndarray:
    """gate_ok[t]: the session after row t is executable, judged with data cut at t's close."""
    nxt = [_clock.next_session(d.date()) for d in arr.dates]
    cut = [_clock.available_at_utc(d.date()) for d in arr.dates]
    series = earnings_blackout_series(
        symbol, nxt, cut, events=(earnings or {}).get(symbol, ()), etf_symbols=etfs
    )
    return np.array(series.executable, dtype=bool)
