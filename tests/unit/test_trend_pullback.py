"""Synthetic-path tests for trend_pullback, signal outcomes and the daily loop."""


import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.signal_outcomes import evaluate_signal_outcomes
from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import PROJECT_ROOT
from quant_system.strategy.config import load_trend_pullback_config
from quant_system.strategy.daily_loop import (
    replay_consistency,
    replay_start_for_scan,
    run,
)
from quant_system.strategy.trend_pullback import SymbolArrays, replay_symbol
from quant_system.universe.config import load_backtest_core_config, load_sector_signal_map

SESSIONS = NyseSessionClock().calendar.sessions_in_range("2023-01-03", "2025-12-31")
CFG = load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback.yaml")
SECTOR_MAP = load_sector_signal_map()
CORE = load_backtest_core_config(sector_map=SECTOR_MAP)
ACTIONS: dict = {}


def path(points, n=None):
    """Linear interpolation through (index, close) points."""
    xs, ys = zip(*points, strict=True)
    n = n or xs[-1] + 1
    return np.interp(np.arange(n), xs, ys)


def bars(symbol, close, volume=None, *, return60=0.2, wick=0.3, open_=None):
    n = len(close)
    open_ = np.r_[close[0], close[:-1]] if open_ is None else open_
    frame = pd.DataFrame(
        {
            "symbol": symbol,
            "session_date_ny": SESSIONS[:n],
            "open": open_,
            "high": np.maximum(open_, close) + wick,
            "low": np.minimum(open_, close) - wick,
            "close": close,
            "volume": 1e6 if volume is None else volume,
        }
    )
    frame["ma20"] = frame["close"].rolling(20, min_periods=1).mean()
    frame["ma200"] = 1.0
    frame["ma50_slope20"] = 0.05
    frame["avg_dollar_volume20"] = 1e9
    frame["return60"] = return60
    return frame


def world(close, volume=None, *, symbol="AAA", extra=(), qqq_slope=0.05, **kw):
    n = len(close)
    qqq = bars("QQQ", np.linspace(100, 200, n), return60=0.1)
    qqq["ma50_slope20"] = qqq_slope
    return pd.concat([bars(symbol, close, volume, **kw), qqq, *extra], ignore_index=True)


def go(frame, *, exits="native", start=None, end=None, symbols=("AAA",), actions=None, **kw):
    first, last = frame["session_date_ny"].min(), frame["session_date_ny"].max()
    return run(
        frame, CFG, start=start or first.date(), end=end or last.date(), exits=exits,
        symbols=symbols, sector_map=SECTOR_MAP, core=CORE, corporate_actions=actions or {}, **kw,
    )  # fmt: skip


# Base path: rise to T=130 (day 30), pullback to PL~120 (day 36), rebound to K~126 (day 42),
# higher low PL2~122 (day 46), then up.
BASE = [(0, 100), (30, 130), (36, 120), (42, 126), (46, 122), (60, 140), (120, 150)]



# ---- lifecycle on hand-built arrays (pivots are given explicitly) -------------------------


class Free:
    """Stand-in trade: an accepted signal blocks new setups until `free_from`."""

    status = "entered"

    def __init__(self, free_from=float("inf")):
        self.free_from = free_from


ATR = 3.0


def arrays(n=80, *, pl=(), ph=(), c=None, h=None, v=None, ok=None, red=None, ma200=1.0,
           corp=None):  # fmt: skip
    """pl / ph: (confirm_day, pivot_day, value) tuples."""
    close = np.full(n, 125.0)
    for day, value in (c or {}).items():
        close[day] = value
    high = close + 0.3
    for day, value in (h or {}).items():
        high[day] = value
    vol = np.full(n, 1e6)
    for day, value in (v or {}).items():
        vol[day] = value
    flags = {}
    for name, side in (("pl", pl), ("ph", ph)):
        conf, val, idx = np.zeros(n, bool), np.full(n, np.nan), np.full(n, -1)
        for confirm, pivot_day, value in side:
            conf[confirm], val[confirm], idx[confirm] = True, value, pivot_day
        flags[name] = (conf, val, idx)
    by_date = np.full(n, np.nan)
    for _, pivot_day, value in ph:
        by_date[pivot_day] = value
    on = np.ones(n, bool)
    for day in ok or ():
        on[day] = False
    bad = np.zeros(n, bool)
    for day in red or ():
        bad[day] = True
    return SymbolArrays(
        "AAA", SESSIONS[:n], close, high, close - 0.3, close, vol, np.full(n, ATR),
        np.full(n, ATR), np.full(n, 1e6), np.full(n, ma200), np.ones(n, bool), on, bad,
        corp if corp is not None else np.zeros(n, bool), *flags["pl"], *flags["ph"], by_date,
    )  # fmt: skip


# T=130 (pivot day 10), PL=120 (pivot day 30, confirmed 33), K=126 (pivot day 36, confirmed 39)
BASE_PH = [(13, 10, 130.0), (39, 36, 126.0)]
BASE_PL = [(33, 30, 120.0)]
CROSS = {39: 125.0, 40: 127.0}  # close crosses K=126 on day 40


def replay(a, start=0, trade=Free):
    return replay_symbol(a, CFG, start, lambda i, S: trade())


def kinds(events):
    return [(e["signal_session"], e["trigger"], e["decision"]) for e in events]


def day(i):
    return SESSIONS[i].date()


def test_breakout_after_setup_and_k():
    events = replay(arrays(pl=BASE_PL, ph=BASE_PH, c=CROSS, v={40: 3e6}))
    assert kinds(events) == [(day(40), "breakout", "accepted")]
    e = events[0]
    assert (e["PL"], e["K"], e["PL2"]) == (120.0, 126.0, None)
    assert e["S"] == 120.0 - CFG.stop_atr_buffer * ATR


def test_breakout_needs_volume():
    assert replay(arrays(pl=BASE_PL, ph=BASE_PH, c=CROSS, v={40: 1.1e6})) == []


def test_no_t_no_setup():
    no_t = arrays(pl=BASE_PL, ph=[BASE_PH[1]], c=CROSS, v={40: 3e6})
    assert replay(no_t) == []
    too_old = arrays(pl=BASE_PL, ph=[(8, 5, 130.0), BASE_PH[1]], c=CROSS, v={40: 3e6})
    assert replay(too_old) == []  # window is [d_PL-20, d_PL) = [10, 30)
    edge = arrays(pl=BASE_PL, ph=BASE_PH, c=CROSS, v={40: 3e6})
    assert len(replay(edge)) == 1  # pivot day 10 is inside the window


def test_pullback_depth_and_ma200_bounds():
    for pl_value in (129.0, 100.0):  # 0.8% and 23% below T
        a = arrays(pl=[(33, 30, pl_value)], ph=BASE_PH, c=CROSS, v={40: 3e6})
        assert replay(a) == []
    assert replay(arrays(pl=BASE_PL, ph=BASE_PH, c=CROSS, v={40: 3e6}, ma200=125.0)) == []


def test_k_is_frozen_at_first_swing_high():
    ph = [*BASE_PH, (41, 38, 135.0)]
    events = replay(arrays(pl=BASE_PL, ph=ph, c=CROSS, v={40: 3e6}))
    assert events[0]["K"] == 126.0


def test_pl2_above_pl_freezes_and_sets_higher_low_stop():
    a = arrays(pl=[*BASE_PL, (40, 37, 122.0)], ph=BASE_PH, c={40: 124.0, 41: 125.0},
               h={40: 124.2})  # fmt: skip
    events = replay(a)
    assert kinds(events) == [(day(41), "higher_low", "accepted")]
    assert events[0]["PL2"] == 122.0 and events[0]["S"] == 122.0 - CFG.stop_atr_buffer * ATR


def test_pl2_not_above_pl_invalidates():
    a = arrays(pl=[*BASE_PL, (40, 37, 119.0)], ph=[BASE_PH[0], (39, 36, 126.0)],
               c={40: 124.0, 41: 125.0, 42: 130.0}, v={42: 3e6}, h={40: 124.2})  # fmt: skip
    assert replay(a) == []  # old setup voided; recreated setup (PL=119) has no K


def test_higher_low_window_is_five_sessions_from_confirmation():
    pl = [*BASE_PL, (40, 37, 122.0)]
    flat = {d: 125.0 for d in range(40, 46)}
    for fire in (44, 45):
        c = {**flat, fire: 126.0}
        h = {d: 125.3 for d in range(40, 46)}
        events = replay(arrays(pl=pl, ph=BASE_PH, c=c, h=h))
        assert bool(events) == (fire == 44)


def test_close_below_pl_voids_but_intraday_pierce_does_not():
    voided = arrays(pl=BASE_PL, ph=BASE_PH, c={36: 119.0, **CROSS}, v={40: 3e6})
    assert replay(voided) == []
    pierce = arrays(pl=BASE_PL, ph=BASE_PH, c=CROSS, v={40: 3e6})
    pierce.l[36] = 118.0
    assert len(replay(pierce)) == 1


def test_new_swing_low_at_or_below_pl_voids_and_recreates_same_day():
    # before K: new pivot low 119.5 (day 34, confirmed 37) replaces PL; K is a later swing high
    a = arrays(pl=[*BASE_PL, (37, 34, 119.5)], ph=[(23, 20, 130.0), (39, 36, 126.0)],
               c=CROSS, v={40: 3e6})  # fmt: skip
    events = replay(a)
    assert [e["PL"] for e in events] == [119.5]
    # after PL2 froze: a later swing low <= PL voids the setup
    kw = {"c": {46: 128.0}, "h": {d: 126.0 for d in range(40, 46)}, "v": {46: 3e6}}
    control = arrays(pl=[*BASE_PL, (40, 37, 122.0)], ph=BASE_PH, **kw)
    assert [e["trigger"] for e in replay(control)] == ["breakout"]
    late = arrays(pl=[*BASE_PL, (40, 37, 122.0), (45, 42, 119.0)], ph=BASE_PH, **kw)
    assert replay(late) == []


def test_setup_expires_after_window():
    for fire, expected in ((53, 1), (54, 0)):  # created day 33, 20 sessions of life
        a = arrays(pl=BASE_PL, ph=BASE_PH, c={fire - 1: 125.0, fire: 127.0}, v={fire: 3e6})
        assert len(replay(a)) == expected


def test_any_trigger_consumes_setup_even_when_rejected():
    c = {**CROSS, 42: 120.5, 43: 127.0, 44: 128.0}  # crosses K again on day 43
    v = {40: 3e6, 43: 3e6}
    cases = {"filtered": {"ok": [40]}, "regime_red": {"red": [40]},
             "corporate_action": {"corp": np.eye(80, dtype=bool)[40]}}  # fmt: skip
    for decision, kw in cases.items():
        events = replay(arrays(pl=BASE_PL, ph=BASE_PH, c=c, v=v, **kw))
        assert [e["decision"] for e in events] == [decision]
    chased = replay(arrays(pl=BASE_PL, ph=BASE_PH, c={**c, 40: 140.0}, v=v))
    assert [e["decision"] for e in chased] == ["chased"]


def test_unexited_signal_blocks_new_setup_until_free():
    second_pl, second_ph = [(63, 60, 120.0)], [(43, 40, 130.0), (69, 66, 126.0)]

    def run_two(free_from):
        a = arrays(pl=BASE_PL + second_pl, ph=BASE_PH + second_ph,
                   c={**CROSS, 69: 125.0, 70: 127.0}, v={40: 3e6, 70: 3e6})  # fmt: skip
        return replay(a, trade=lambda: Free(free_from))

    assert len(run_two(float("inf"))) == 1
    assert len(run_two(60)) == 2
    assert len(run_two(64)) == 1  # still held when the second PL is confirmed at day 63


def test_still_above_k_does_not_retrigger():
    a = arrays(pl=BASE_PL, ph=BASE_PH, c={**CROSS, **{d: 130.0 for d in range(41, 60)}},
               v={40: 3e6, 45: 3e6})  # fmt: skip
    assert len(replay(a, trade=lambda: Free(0))) == 1


# ---- full frames: filters, entry guards, replay state ------------------------------------

PATH = path(BASE)
VOL = np.full(len(PATH), 1e6)


def decisions(res):
    return [
        (e.trigger, e.decision, getattr(e, "entry_status", None)) for e in res.events.itertuples()
    ]


def test_frame_signal_and_entry():
    res = go(world(PATH))
    assert decisions(res) == [("higher_low", "accepted", "entered")]
    row = res.outcomes.iloc[0]
    assert row["signal_session"] == day(49) and row["entry_session"] == day(50)
    assert row["entry_status"] == "entered"
    assert row["earliest_order_time_utc"] > pd.Timestamp(day(49), tz="UTC")
    assert row["exit_reason"] == "time" and not row["open"]
    assert row["exit_session"] > row["entry_session"]
    assert row["S"] < row["entry_price"]


def test_gap_skip_and_entry_at_or_below_stop():
    for new_open, status in ((PATH[49] * 1.05, "gap_skip"), (PATH[49] * 0.9, "stop_void")):
        open_ = np.r_[PATH[0], PATH[:-1]]
        open_[50] = new_open
        res = go(world(PATH, open_=open_))
        assert decisions(res) == [("higher_low", "accepted", status)]
        assert res.outcomes.iloc[0]["exit_reason"] is None


def test_chased():
    close = path([*BASE[:4], (45, 123), (46, 140), (60, 150), (120, 160)])
    res = go(world(close, np.where(np.arange(121) == 46, 3e6, 1e6)))
    assert decisions(res)[0][:2] == ("breakout", "chased")
    assert len(res.events) == 1  # the setup was consumed; staying above K does not retrigger


def test_relative_strength_applies_to_stocks_only_and_etfs_are_exempt():
    assert len(go(world(PATH, return60=0.05)).events) == 0  # stock below its signal ETF (QQQ)
    assert len(go(world(PATH, return60=0.2)).events) == 1
    soxx = go(world(PATH, symbol="SOXX", return60=-0.5), symbols=("SOXX",))
    assert len(soxx.events) == 1  # ETF exempt
    qqq_only = bars("QQQ", PATH, return60=-0.5)
    assert len(go(qqq_only, symbols=("QQQ",)).events) == 1  # QQQ may signal


def test_missing_signal_etf_bar_blocks_the_day():
    soxx = bars("SOXX", np.linspace(100, 150, len(PATH)), return60=0.1)
    ok = go(world(PATH, symbol="NVDA", extra=[soxx]), symbols=("NVDA",))
    assert [e.decision for e in ok.events.itertuples()] == ["accepted"]
    gap = soxx[soxx["session_date_ny"] != SESSIONS[49]]
    res = go(world(PATH, symbol="NVDA", extra=[gap]), symbols=("NVDA",))
    assert [e.decision for e in res.events.itertuples()] == ["filtered"]


def test_regime_red_blocks_and_consumes():
    res = go(world(PATH, qqq_slope=-0.5))
    assert [e.decision for e in res.events.itertuples()] == ["regime_red"]


def test_critical_price_gap_blocks():
    frame = world(PATH)
    frame["critical_prices_available"] = frame["session_date_ny"] != SESSIONS[49]
    assert [e.decision for e in go(frame).events.itertuples()] == ["filtered"]


def test_corporate_action_window_blocks_signal():
    res = go(world(PATH), actions={"AAA": [day(52)]})
    assert [e.decision for e in res.events.itertuples()] == ["corporate_action"]


def test_replay_starts_flat_with_no_setup():
    assert len(go(world(PATH), start=day(0)).events) == 1
    assert len(go(world(PATH), start=day(41)).events) == 0  # the setup (created day 39) is unseen
    assert len(go(world(PATH), start=day(0), replay_start=day(45)).events) == 0


def rand_world(seed, n=330):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.02, n)) + 0.15 * np.sin(np.arange(n) / 9))
    volume = rng.lognormal(np.log(1e6), 0.4, n)
    return world(close, volume, wick=0.6)


def key(res, last=None):
    rows = res.events
    if rows.empty:
        return []
    if last is not None:
        rows = rows[pd.to_datetime(rows["signal_session"]) <= pd.Timestamp(last)]
    return [(e.signal_session, e.trigger, round(e.S, 6), e.decision) for e in rows.itertuples()]


def test_future_shuffle_does_not_change_past_events():
    total = 0
    for seed in range(12):
        frame = rand_world(seed)
        cut = 200
        shuffled = frame.copy()
        rng = np.random.default_rng(seed + 100)
        mask = (shuffled["symbol"] == "AAA") & (shuffled["session_date_ny"] > SESSIONS[cut])
        for col in ("close", "open", "high", "low", "volume"):
            shuffled.loc[mask, col] = rng.permutation(shuffled.loc[mask, col].to_numpy())
        shuffled.loc[mask, "high"] = shuffled.loc[mask, ["open", "high", "close"]].max(axis=1)
        shuffled.loc[mask, "low"] = shuffled.loc[mask, ["open", "low", "close"]].min(axis=1)
        base = key(go(frame), SESSIONS[cut])
        assert base == key(go(shuffled), SESSIONS[cut])
        total += len(base)
    assert total > 0


def test_replay_start_shift_agrees_on_random_paths():
    checked = bad = 0
    for seed in range(200):
        frame = rand_world(seed)
        full = go(frame).events
        days = [d for d in pd.to_datetime(full["signal_session"]).dt.date] if len(full) else []
        days = [*days[:2], SESSIONS[150].date()]  # trigger days plus an ordinary day
        bad += replay_consistency(frame, CFG, days, window=120, symbols=("AAA",)) * len(days)
        checked += len(days)
    assert checked > 200 and bad / checked <= 0.01


def test_replay_start_for_scan_is_400_sessions_back():
    assert SESSIONS.get_loc(pd.Timestamp(replay_start_for_scan(day(500)))) == 100


# ---- signal outcomes ------------------------------------------------------------------------


def ob(close, *, open_=None, high=None, low=None, atr=1.0):
    close = np.asarray(close, float)
    open_ = np.r_[close[0], close[:-1]] if open_ is None else np.asarray(open_, float)
    return pd.DataFrame(
        {
            "symbol": "AAA", "session_date_ny": SESSIONS[: len(close)], "open": open_,
            "high": np.maximum(open_, close) + 0.5 if high is None else high,
            "low": np.minimum(open_, close) - 0.5 if low is None else low,
            "close": close, "atr14": atr,
        }
    )  # fmt: skip


def sig(*days, S=95.0, atr20=2.0):
    return pd.DataFrame(
        {"symbol": "AAA", "signal_session": [day(d) for d in days], "S": S, "atr20": atr20}
    )


def outcome(close, S=95.0, exits="native", actions=None, **kw):
    return evaluate_signal_outcomes(
        sig(10, S=S), ob(close, **kw), CFG, exits,
        corporate_actions=actions or {},
    ).iloc[0]  # fmt: skip


def flat(n=100, value=100.0):
    return np.full(n, value)


def test_native_stop_fills_next_open():
    close = flat()
    close[14:] = 94.0
    row = outcome(close)
    assert (row["exit_reason"], row["exit_signal_session"], row["exit_session"]) == (
        "stop", day(14), day(15))
    assert row["exit_price"] == pytest.approx(94.0 * (1 - CFG.slippage_bps / 1e4))
    assert row["r_multiple"] == pytest.approx(row["r_structural"]) and row["r_multiple"] < 0


def test_native_trail_time_open_truncated_and_forward_returns():
    close = flat()
    close[11:21] = np.linspace(101, 110, 10)
    close[21:] = 106.0  # below runmax 110 - 3 * atr14
    row = outcome(close, S=80.0)
    assert (row["exit_reason"], row["exit_signal_session"]) == ("trail", day(21))
    rising = 100 + np.arange(100) * 0.01
    row = outcome(rising, S=80.0)
    assert (row["exit_reason"], row["exit_signal_session"]) == ("time", day(70))  # 60 closes held
    assert not row["truncated"] and row["fwd_60"] == pytest.approx(rising[70] / rising[10] - 1)
    row = outcome(rising[:40], S=80.0)
    assert row["open"] and row["exit_session"] is None and row["truncated"]
    assert np.isnan(row["fwd_60"]) and not np.isnan(row["fwd_20"])
    last_bar_stop = flat(30)
    last_bar_stop[29] = 90.0
    row = outcome(last_bar_stop)
    assert row["open"] and row["exit_signal_session"] == day(29) and row["exit_session"] is None


def test_gap_skip_in_outcomes():
    open_ = flat()
    open_[11] = 104.0
    row = outcome(flat(), open_=open_)
    assert row["entry_status"] == "gap_skip" and row["entry_session"] == day(11)


def test_dedup_keeps_one_unexited_signal_per_symbol():
    close = flat()
    close[14:] = 94.0  # first signal exits on day 15
    res = evaluate_signal_outcomes(sig(10, 12, 15), ob(close), CFG, "native", corporate_actions={})
    assert list(res["signal_session"]) == [day(10), day(15)]
    assert res.attrs["dropped"]["dedup"] == 1


def test_common_exits_match_buy_the_dip_rules():
    entry = 100.0 * (1 + CFG.slippage_bps / 1e4)
    low = flat() - 0.5
    low[13] = 95.0  # stop = entry - 2 * atr20 = 96.05
    row = outcome(flat(), exits="common", low=low)
    assert (row["exit_reason"], row["exit_session"]) == ("stop", day(13))
    assert row["exit_price"] == pytest.approx((entry - 4) * (1 - CFG.slippage_bps / 1e4))
    assert row["r_multiple"] == pytest.approx(
        ((entry - 4) * (1 - 5e-4) - entry - 2e-4 * (entry + (entry - 4) * (1 - 5e-4))) / 4)
    high = flat() + 0.5
    high[13] = 107.0  # target = entry + 3 * atr20
    assert outcome(flat(), exits="common", high=high)["exit_reason"] == "target"
    row = outcome(flat(), exits="common")
    assert (row["exit_reason"], row["exit_session"]) == ("time", day(16))  # 5 sessions after entry


def test_corporate_action_block_and_forced_exit():
    close = 100 + np.arange(100) * 0.01
    actions = {"AAA": [day(40)]}
    res = evaluate_signal_outcomes(
        sig(30, 36, 45), ob(close), CFG, "native", corporate_actions=actions
    )
    assert list(res["signal_session"]) == [day(30)]  # 36 and 45 are inside +-5 sessions of 40
    row = res.iloc[0]
    assert (row["exit_reason"], row["exit_session"]) == ("corporate_action", day(39))
    assert row["exit_price"] == pytest.approx(close[39] * (1 - CFG.slippage_bps / 1e4))
    assert sum(res.attrs["dropped"].values()) == 2
