from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.events import EarningsEvent
from quant_system.strategy.config import PanicReentryConfig, load_panic_reentry_config
from quant_system.strategy.panic_reentry import replay_panic

SESSIONS = NyseSessionClock().calendar.sessions_in_range("2023-01-03", "2025-12-31")
CFG = load_panic_reentry_config(PROJECT_ROOT / "configs/strategy/panic_reentry.yaml")
LOOSE = CFG.model_copy(update={"max_entry_atr": 100.0, "tp_r": 100.0})  # isolates one rule
HEAD = [(0, 100), (20, 110), (30, 95), (35, 80), (41, 90)]  # VIX spike day 30, B ~ 79.7 (day 35)
HOLD_PATH = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95), (85, 112), (130, 130)]


def path(points, n=None):
    xs, ys = zip(*points, strict=True)
    return np.interp(np.arange(n or xs[-1] + 1), xs, ys)


def bars(symbol, close, volume=None, wick=0.3):
    n = len(close)
    open_ = np.r_[close[0], close[:-1]]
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
    frame["ma50"] = frame["close"].rolling(50, min_periods=1).mean()
    return frame


def world(closes, *, vix_days=((30, 35.0),), volume=None, vix=None):
    """closes: {symbol: close array}. ^VIX is 15 except on the given days."""
    n = len(next(iter(closes.values())))
    if vix is None:
        vix = np.full(n, 15.0)
        for d, v in vix_days:
            vix[d] = v
    parts = [bars(s, c, volume) for s, c in closes.items()]
    return pd.concat([*parts, bars("^VIX", vix)], ignore_index=True)


def edit(frame, symbol, day, **cols):
    frame.loc[
        (frame["symbol"] == symbol) & (frame["session_date_ny"] == SESSIONS[day]), list(cols)
    ] = list(cols.values())
    return frame


def go(frame, *, cfg=CFG, symbols=("SOXX",), signal_map=None, earnings=None, start=0, end=None):
    last = frame["session_date_ny"].max()
    return replay_panic(
        frame, cfg, symbols=symbols,
        signal_map=signal_map or {s: "SOXX" for s in symbols},
        start=SESSIONS[start].date(), end=(SESSIONS[end].date() if end else last.date()),
        earnings=earnings,
    )  # fmt: skip


def etf_world(points, *, vol_days=(), **kw):
    close = path(points)
    volume = np.full(len(close), 1e6)
    volume[list(vol_days)] = 3e6
    return world({"SOXX": close}, volume=volume, **kw)


def entries(res):
    return res.fills[res.fills["kind"] == "entry"]


def exits(res):
    return res.fills[res.fills["kind"] == "exit"]


def day(row_date):
    return SESSIONS.get_loc(pd.Timestamp(row_date))


def decisions(res):
    d = res.daily_state
    return d[d["decision"] != ""][["session_date", "trigger", "decision"]]


# ---- signal layer -----------------------------------------------------------------------------


def test_config_batch_pcts_must_sum_to_one(tmp_path):
    text = (PROJECT_ROOT / "configs/strategy/panic_reentry.yaml").read_text()
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace("[0.3, 0.3, 0.4]", "[0.3, 0.3, 0.3]"))
    with pytest.raises(ValueError, match="sum to 1"):
        load_panic_reentry_config(bad)
    assert isinstance(CFG, PanicReentryConfig) and CFG.batch_pcts == (0.3, 0.3, 0.4)


def test_alert_arm_freeze_and_entry_window_end():
    res = go(etf_world([*HEAD, (46, 84), (130, 95)]))
    ep = res.signal_episodes.iloc[0]
    assert ep["alert_date"] == SESSIONS[30].date()
    armed = day(ep["armed_date"])
    assert 36 <= armed <= 40
    states = res.signal_states.set_index("session_date")
    assert states.loc[SESSIONS[29].date(), "state"] == "IDLE"
    assert states.loc[SESSIONS[30].date(), "state"] == "ALERT"  # the ALERT day never arms
    assert states.loc[SESSIONS[armed].date(), "state"] == "ARMED"
    frozen = states.loc[SESSIONS[armed].date() : SESSIONS[89].date(), "B_sig"]
    assert frozen.nunique() == 1 and ep["B_sig"] == frozen.iloc[0]
    assert ep["end_reason"] == "entry_window" and ep["end_date"] == SESSIONS[90].date()


def test_b_sig_freezes_at_arming_even_if_a_later_wick_goes_lower():
    frame = etf_world([*HEAD, (46, 84), (130, 95)])
    edit(frame, "SOXX", 60, low=70.0)  # wick below B_sig, close stays above
    res = go(frame)
    ep = res.signal_episodes.iloc[0]
    assert ep["B_sig"] > 79 and ep["end_reason"] == "entry_window"


def test_structure_fail_ends_signal_episode_and_blocks_entries():
    res = go(etf_world([*HEAD, (46, 84), (50, 78), (130, 78)]))
    ep = res.signal_episodes.iloc[0]
    assert ep["end_reason"] == "structure_fail" and ep["armed_date"] is not None
    assert entries(res).empty


def test_alert_timeout_without_rebound():
    res = go(etf_world([(0, 100), (30, 95), (130, 40)]))
    ep = res.signal_episodes.iloc[0]
    assert ep["armed_date"] is None and ep["end_reason"] == "alert_timeout"
    assert ep["end_date"] == SESSIONS[70].date()  # 40 sessions after the ALERT day


def test_panic_condition_b_needs_drawdown_volume_and_wick():
    close = path([(0, 100), (59, 72), (80, 72)])
    base = world({"SOXX": close}, vix_days=())
    assert go(base).signal_episodes.empty
    for with_volume in (True, False):
        frame = base.copy()
        edit(frame, "SOXX", 60, open=72.0, high=72.4, low=60.0, close=71.5,
             volume=5e6 if with_volume else 1e6)  # fmt: skip
        hit = not go(frame).signal_episodes.empty
        assert hit is with_volume
    frame = base.copy()
    edit(frame, "SOXX", 60, open=72.0, high=72.4, low=71.2, close=71.5, volume=5e6)  # no wick
    assert go(frame).signal_episodes.empty
    frame = world({"SOXX": path([(0, 100), (59, 95), (80, 95)])}, vix_days=())
    edit(frame, "SOXX", 60, open=95.0, high=95.4, low=80.0, close=94.5, volume=5e6)
    assert go(frame).signal_episodes.empty  # drawdown below 25%


def test_rearm_is_required_at_start_and_after_every_end():
    cfg = CFG.model_copy(update={"rearm_cooldown": None})  # rule (a) only
    n = 140
    vix = np.full(n, 15.0)
    vix[0:20] = 35.0  # panic already on when the replay starts
    frame = world({"SOXX": path([(0, 100), (130, 40)])}, vix=vix)
    assert go(frame, cfg=cfg).signal_episodes.empty
    vix[20:25] = 15.0
    vix[25:80] = 35.0  # one calm stretch, then a new panic: one ALERT, ended by timeout
    frame = world({"SOXX": path([(0, 100), (130, 40)])}, vix=vix)
    eps = go(frame, cfg=cfg).signal_episodes
    assert list(eps["alert_date"]) == [SESSIONS[25].date()]
    assert eps.iloc[0]["end_date"] == SESSIONS[65].date()  # panic stays on: no second ALERT
    vix[80:83] = 15.0
    vix[83:] = 35.0  # calm again -> a second episode is allowed
    frame = world({"SOXX": path([(0, 100), (130, 40)])}, vix=vix)
    assert list(go(frame, cfg=cfg).signal_episodes["alert_date"]) == [
        SESSIONS[25].date(), SESSIONS[83].date(),
    ]  # fmt: skip


def cooldown_world(*, vix_from=25, n=140):
    vix = np.full(n, 15.0)
    vix[vix_from:] = 35.0  # panic never lets go: only the cooldown can open the next ALERT
    return world({"SOXX": path([(0, 100), (n - 1, 40)])}, vix=vix)


@pytest.mark.parametrize("cooldown", [4, 5, 6])
def test_cooldown_opens_the_next_alert_exactly_at_end_plus_cooldown(cooldown):
    cfg = CFG.model_copy(update={"rearm_cooldown": cooldown})
    eps = go(cooldown_world(), cfg=cfg).signal_episodes
    assert eps.iloc[0]["end_date"] == SESSIONS[65].date()  # day 0 of the cooldown
    assert eps.iloc[1]["alert_date"] == SESSIONS[65 + cooldown].date()  # not a day earlier


def test_cooldown_none_is_the_old_rule_row_for_row_and_never_reopens_under_constant_panic():
    frame = cooldown_world()
    old = go(frame, cfg=CFG.model_copy(update={"rearm_cooldown": None}))
    huge = go(frame, cfg=CFG.model_copy(update={"rearm_cooldown": 10_000}))
    assert list(old.signal_episodes["alert_date"]) == [SESSIONS[25].date()]
    pd.testing.assert_frame_equal(old.signal_states, huge.signal_states)
    pd.testing.assert_frame_equal(old.signal_episodes, huge.signal_episodes)
    pd.testing.assert_frame_equal(old.daily_state, huge.daily_state)


def test_cooldown_with_calm_day_inside_it_alerts_on_first_panic_day_before_end_plus_cooldown():
    vix = np.full(140, 15.0)
    vix[25:] = 35.0
    vix[67:69] = 15.0  # calm days inside the cooldown (end is day 65, cooldown 5)
    vix[69:] = 35.0
    cfg = CFG.model_copy(update={"rearm_cooldown": 5})
    eps = go(world({"SOXX": path([(0, 100), (139, 40)])}, vix=vix), cfg=cfg).signal_episodes
    assert eps.iloc[0]["end_date"] == SESSIONS[65].date()
    assert eps.iloc[1]["alert_date"] == SESSIONS[69].date()  # rule (a): calm, then first panic day


def test_cooldown_does_not_apply_before_the_first_episode():
    frame = world({"SOXX": path([(0, 100), (130, 40)])}, vix=np.full(140, 35.0))
    assert go(frame).signal_episodes.empty  # initial state: still needs a calm day (a)


def test_cooldown_invalid_bars_do_not_open_an_alert_but_the_calendar_advances():
    cfg = CFG.model_copy(update={"rearm_cooldown": 5})
    frame = cooldown_world()
    frame["price_quality_pass"] = True
    frame["critical_prices_available"] = True
    edit(frame, "^VIX", 70, price_quality_pass=False)  # day end+5 itself is invalid
    eps = go(frame, cfg=cfg).signal_episodes
    assert eps.iloc[1]["alert_date"] == SESSIONS[71].date()  # next valid bar (position 6)
    frame = cooldown_world()
    frame["critical_prices_available"] = True
    for d in (66, 67, 68):  # invalid bars inside the cooldown are not calm days either
        edit(frame, "SOXX", d, critical_prices_available=False)
    eps = go(frame, cfg=cfg).signal_episodes
    assert eps.iloc[1]["alert_date"] == SESSIONS[70].date()


def test_cooldown_chain_of_structure_failures_each_episode_has_its_own_b_sig():
    vix = np.full(200, 15.0)
    vix[30:] = 35.0
    pts = [*HEAD, (46, 84), (50, 78), (55, 70), (62, 90), (68, 65), (75, 60), (82, 85), (90, 50),
           (130, 50)]  # fmt: skip
    res = go(world({"SOXX": path(pts)}, vix=vix[:131]), cfg=CFG)
    eps = res.signal_episodes
    assert list(eps["end_reason"][:3]) == ["structure_fail"] * 3 and len(eps) == 4
    assert list(eps["B_sig"].round(1)[:4]) == [79.7, 69.7, 59.7, 49.7]
    ends = [day(d) for d in eps["end_date"][:3]]
    assert [day(d) for d in eps["alert_date"][1:]] == [e + 5 for e in ends]


def test_cooldown_old_position_leaves_only_by_its_own_b_sig_pos_after_the_chain():
    vix = np.full(200, 15.0)
    vix[30:] = 35.0
    soxx = path([*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95), (94, 100), (100, 100),
                 (110, 112), (115, 90), (140, 70), (160, 70)])  # fmt: skip
    cfg = LOOSE.model_copy(
        update={"stall_timeout": 400, "max_hold_sessions": 400, "trail_atr": 100}
    )
    ev = {"MU": [EarningsEvent(SESSIONS[10].date(), datetime(2023, 1, 17, 21, tzinfo=UTC))]}
    res = go(world({"SOXX": soxx, "MU": soxx * 0.5}, vix=vix[:161]), cfg=cfg, symbols=("MU",),
             signal_map={"MU": "SOXX", "SOXX": "SOXX"}, earnings=ev)  # fmt: skip
    eps, pos = res.signal_episodes, res.episodes.iloc[0]
    assert list(eps["end_reason"][:2]) == ["entry_window", "structure_fail"]
    assert eps.iloc[1]["B_sig"] > 99  # the second episode runs on its own, much higher B_sig
    assert pos["B_sig_pos"] == pytest.approx(eps.iloc[0]["B_sig"])
    assert day(pos["exit_signal_session"]) > day(eps.iloc[1]["end_date"])  # survived its failure
    assert day(pos["exit_signal_session"]) == 126
    assert day(pos["exit_session"]) == 127 and pos["exit_reason"] == "stop"


def test_signal_layer_ignores_the_trading_symbol_set():
    soxx = path(HOLD_PATH)
    frame = world({"SOXX": soxx, "MU": soxx * 0.5, "AMD": soxx[::-1].copy()})
    one = go(frame, symbols=("SOXX",))
    many = go(frame, symbols=("SOXX", "MU", "AMD"), signal_map={"SOXX": "SOXX", "MU": "SOXX",
                                                                 "AMD": "SOXX"})  # fmt: skip
    pd.testing.assert_frame_equal(one.signal_states, many.signal_states)
    pd.testing.assert_frame_equal(one.signal_episodes, many.signal_episodes)


# ---- batches ------------------------------------------------------------------------------------


def test_hold_higher_low_and_trend_batches():
    res = go(etf_world(HOLD_PATH), cfg=LOOSE)
    e = entries(res).set_index("batch")
    assert list(e["trigger"]) == ["hold", "higher_low", "trend"]
    assert list(e["weight"]) == [0.3, 0.3, 0.4]
    assert all(e["fill_session"] > e["signal_session"])  # filled the session after the signal
    first = e.loc[1]
    assert first["earliest_order_time_utc"] == pd.Timestamp(
        NyseSessionClock().session_open_utc(NyseSessionClock().next_session(first["signal_session"]))
    )
    ep = res.episodes.iloc[0]
    assert ep["batch1_trigger"] == "hold" and ep["B_sig_pos"] == ep["B_sym"]
    # S: Z lower edge minus 0.5 atr at the first fill, then lifted by the batch-2 swing low
    s1, s2 = e.loc[1, "S"], e.loc[2, "S"]
    assert s2 > s1 > 0 and e.loc[3, "S"] == s2


def test_breakout_needs_volume_then_hold_after_breakout_is_20pct():
    pts = [*HEAD, (46, 87.5), (50, 93), (56, 90.3), (57, 91.5), (70, 100), (90, 105)]
    quiet = go(etf_world(pts), cfg=LOOSE)
    assert "breakout" not in set(entries(quiet)["trigger"])
    res = go(etf_world(pts, vol_days=(47, 48, 49, 50)), cfg=LOOSE)
    e = entries(res).set_index("batch")
    assert e.loc[2, "trigger"] == "breakout" and e.loc[1, "trigger"] == "hold"
    assert e.loc[2, "fill_session"] < e.loc[1, "fill_session"] and e.loc[1, "weight"] == 0.2


def test_trigger_is_a_cross_not_a_level():
    # price stays above H1 for many days after the breakout: only one batch-2 fill
    pts = [*HEAD, (46, 87.5), (50, 93), (130, 100)]
    res = go(etf_world(pts, vol_days=(47, 48, 49, 50)), cfg=LOOSE)
    assert (entries(res)["batch"] == 2).sum() == 1


def test_batch_pcts_zero_skips_the_batch():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.0, 0.5, 0.5)})
    res = go(etf_world(HOLD_PATH), cfg=cfg)
    assert 1 not in set(entries(res)["batch"])


def test_rejected_trigger_is_consumed_chased():
    cfg = CFG.model_copy(update={"max_entry_atr": 0.01})
    res = go(etf_world(HOLD_PATH), cfg=cfg)
    assert entries(res).empty
    d = decisions(res)
    assert set(d["decision"]) == {"chased"}
    assert len(d) == len(set(zip(d["session_date"], d["trigger"], strict=True)))  # no refires


def test_earnings_blackout_for_stocks_etf_exempt_and_available_time():
    mu = path(HOLD_PATH) * 0.5
    frame = world({"SOXX": path(HOLD_PATH), "MU": mu})
    sm = {"SOXX": "SOXX", "MU": "SOXX"}

    def ev(i, avail=None):
        d = SESSIONS[i].date()
        return EarningsEvent(d, avail or datetime(d.year, d.month, d.day, 21, tzinfo=UTC))

    none = go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings=None)
    assert entries(none).empty and set(decisions(none)["decision"]) == {"earnings"}  # unknown
    near = go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings={"MU": [ev(5)]})
    assert entries(near).empty  # fills 63..86 sit inside E=5's window [60, 88]
    far = go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings={"MU": [ev(20)]})
    assert not entries(far).empty  # window opens at day 75, after the hold fill
    etf = go(frame, cfg=LOOSE, symbols=("SOXX",), signal_map=sm, earnings=None)
    assert not entries(etf).empty  # ETF exempt
    late = datetime(2023, 4, 4, 21, tzinfo=UTC)  # published after the hold signal day
    leak = go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm,
              earnings={"MU": [ev(20), ev(63, late)]})  # fmt: skip
    # E=63 only becomes known after day 63: days up to the hold fill must not notice it
    upto = lambda r: r.daily_state[r.daily_state["session_date"] <= SESSIONS[63].date()]  # noqa: E731
    pd.testing.assert_frame_equal(upto(far), upto(leak))
    assert "hold" in set(entries(leak)["trigger"])


def test_gap_below_stop_voids_the_entry():
    frame = etf_world(HOLD_PATH)
    edit(frame, "SOXX", 63, open=82.0, low=81.9)
    res = go(frame, cfg=LOOSE)
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[63].date(), "fill"] == "batch1:stop_void"
    assert "hold" not in set(entries(res)["trigger"])


def test_invalid_entry_bar_does_not_fill():
    frame = etf_world(HOLD_PATH)
    frame["critical_prices_available"] = True
    edit(frame, "SOXX", 63, critical_prices_available=False)
    res = go(frame, cfg=LOOSE)
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[63].date(), "fill"] == "batch1:entry_invalid"
    assert "hold" not in set(entries(res)["trigger"])


def test_low_volume_pullback_option_blocks_a_heavy_pullback():
    frame = etf_world(HOLD_PATH, vol_days=(62,))  # the hold day itself trades heavy
    cfg = LOOSE.model_copy(update={"require_low_vol_pullback": True})
    assert "hold" not in set(entries(go(frame, cfg=cfg))["trigger"])
    assert "hold" in set(entries(go(frame, cfg=LOOSE))["trigger"])


def test_new_low_before_first_fill_reanchors():
    frame = etf_world([*HEAD, (46, 87.5), (130, 95)])
    edit(frame, "SOXX", 47, low=75.0)  # wick below B_sym; close stays above B_sig
    res = go(frame, cfg=LOOSE)
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[46].date(), "B_sym"] > 79
    assert d.loc[SESSIONS[47].date(), "B_sym"] == 75.0  # re-anchored
    assert res.signal_episodes.iloc[0]["B_sig"] > 79  # the signal layer is untouched
    # pivots before the new anchor no longer count: no breakout of the old H1 (day 41)
    assert entries(res).empty and decisions(res).empty
    quiet = etf_world([*HEAD, (46, 87.5), (130, 95)], vol_days=range(74, 82))
    edit(quiet, "SOXX", 47, low=75.0)
    assert entries(go(quiet, cfg=LOOSE)).empty
    base = etf_world([*HEAD, (46, 87.5), (130, 95)], vol_days=range(74, 82))  # no new low
    assert "breakout" in set(entries(go(base, cfg=LOOSE))["trigger"])  # old H1 does break out


TP_PATH = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (70, 95), (76, 98), (80, 80.5),
           (100, 80)]  # fmt: skip


def test_consumed_cross_is_cleared_when_b_sym_re_anchors():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.0, 1.0, 0.0)})
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95), (80, 100), (86, 94),
           (90, 97), (91, 95.5), (92, 96.7), (130, 105)]  # fmt: skip
    frame = etf_world(pts)
    edit(frame, "SOXX", 65, open=82.0, low=81.9)  # first higher_low gaps below its stop
    edit(frame, "SOXX", 66, low=75.0)  # new low before any fill: re-anchor
    res = go(frame, cfg=cfg)
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[65].date(), "fill"] == "batch2:stop_void"
    assert d.loc[SESSIONS[66].date(), "B_sym"] == 75.0
    e = entries(res)
    hl = e[e["trigger"] == "higher_low"]
    assert list(hl["signal_session"]) == [pd.Timestamp("2023-05-11").date()]  # fires again


def test_stop_levels_and_h0_are_the_hand_computed_numbers():
    res = go(etf_world(HOLD_PATH), cfg=LOOSE)
    e = entries(res).set_index("batch")
    # S1 = pivot low 83.7 - zone 0.5 atr - 0.5 atr, atr14 = 1.419468 on the hold signal day
    assert e.loc[1, "S"] == pytest.approx(83.7 - 1.419468, abs=1e-5)
    assert e.loc[1, "price"] == pytest.approx(85.6 * 1.0005)
    # S2 = pivot low 84.2 (day 61) - 0.5 atr, atr14 = 1.40619 on the higher-low signal day
    assert e.loc[2, "S"] == pytest.approx(84.2 - 0.5 * 1.40619, abs=1e-5)
    assert e.loc[3, "S"] == e.loc[2, "S"]  # the stop never moves down; batch 3 keeps it
    # H0 = swing high 110.3 (day 20): the trend cross is the first close above it
    assert e.loc[3, "signal_session"] == SESSIONS[85].date()
    assert e.loc[3, "price"] == pytest.approx(112.0 * 1.0005)
    ep = res.episodes.iloc[0]
    assert ep["risk"] == pytest.approx(0.1261, abs=1e-4) and ep["B_sym"] == pytest.approx(79.7)


def test_h0_falls_back_to_the_window_high_without_a_swing_high():
    pts = [(0, 100), (35, 80), (41, 90), (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95),
           (85, 112), (130, 130)]  # fmt: skip
    res = go(world({"SOXX": path(pts)}, vix_days=((30, 35.0),)), cfg=LOOSE)
    e = entries(res).set_index("batch")
    # window = days 5..34, falling all the way: H0 = high of day 5 = 98.0143
    assert e.loc[3, "signal_session"] == SESSIONS[77].date()  # close 98.4 > H0 >= close 96.7


def test_partial_take_profit_threshold_boundary():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.5, 0.5, 0.0), "tp_r": 2.0})
    # two fills (85.6428 / 87.993975, S 82.280532 / 83.465778): floating >= 2 * risk needs
    # close >= (2 * 0.04535975 + 1) / (0.5 / 85.6428 + 0.5 / 87.993975) = 94.67715
    for close, fires in ((94.67715 + 1e-4, True), (94.67715 - 1e-4, False)):
        frame = etf_world(TP_PATH)
        edit(frame, "SOXX", 70, close=close)
        d = go(frame, cfg=cfg).daily_state.set_index("session_date")
        assert (d.loc[SESSIONS[70].date(), "exit_signal"] == "take_profit") is fires


def test_multi_batch_partial_take_profit_return_and_r_are_hand_computed():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.5, 0.5, 0.0), "tp_r": 2.0})
    res = go(etf_world(TP_PATH), cfg=cfg)
    ep = res.episodes.iloc[0]
    assert ep["partial_tp_session"] == SESSIONS[71].date() and ep["exit_reason"] == "stop"
    # fills 85.6428 and 87.993975 (weights 0.5); a third leaves at the open 95 less 5 bps
    # (94.9525), the rest at the open 80.5 less 5 bps (80.45975); commission 2 bps per side:
    # ret = sum_f 0.5 * (1/3 (94.9525/p - 1 - c 94.9525/p) + 2/3 (80.45975/p - 1 - c 80.45975/p)
    #                  - c)
    assert ep["return_pct"] == pytest.approx(-0.0178131, abs=1e-7)
    assert ep["risk"] == pytest.approx(0.04535975, abs=1e-8)
    assert ep["r_multiple"] == pytest.approx(-0.3927072, abs=1e-6)


JUMP = [*HEAD, (70, 108), (84, 100), (130, 100)]  # no pullback low: batch 2 stays open


def jump_world():
    frame = etf_world(JUMP, vol_days=(85,))
    return edit(frame, "SOXX", 85, close=112.0, high=112.3)  # over H1 (108.3) and H0 (110.3)


def test_same_day_breakout_wins_over_trend():
    res = go(jump_world(), cfg=LOOSE.model_copy(update={"batch_pcts": (0.0, 0.5, 0.5)}))
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[85].date(), "trigger"] == "breakout"
    assert list(entries(res)["trigger"]) == ["breakout"]  # the trend cross is gone next day


def test_same_day_vetoes_report_the_highest_priority_trigger():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.0, 0.5, 0.5), "max_entry_atr": 0.01})
    d = go(jump_world(), cfg=cfg).daily_state.set_index("session_date")
    row = d.loc[SESSIONS[85].date()]
    assert (row["trigger"], row["decision"]) == ("breakout", "chased")


def test_exit_is_deferred_over_an_invalid_bar():
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.5, 0.5, 0.0), "tp_r": 2.0})
    frame = etf_world(TP_PATH)
    frame["critical_prices_available"] = True
    edit(frame, "SOXX", 81, critical_prices_available=False)  # the day the stop would fill
    res = go(frame, cfg=cfg)
    stop = exits(res)[exits(res)["trigger"] == "stop"]
    assert set(stop["fill_session"]) == {SESSIONS[82].date()}
    assert set(stop["signal_session"]) == {SESSIONS[80].date()}
    assert stop["price"].iloc[0] == pytest.approx(80.475 * (1 - 5e-4))


def test_earn_pre_must_equal_the_shared_lead(tmp_path):
    text = (PROJECT_ROOT / "configs/strategy/panic_reentry.yaml").read_text()
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace("earn_pre: 3", "earn_pre: 4"))
    with pytest.raises(ValueError, match="earn_pre"):
        load_panic_reentry_config(bad)


def test_etf_exemption_is_an_explicit_set():
    frame = world({"SOXX": path(HOLD_PATH), "MU": path(HOLD_PATH) * 0.5})
    sm = {"SOXX": "SOXX", "MU": "SOXX"}
    assert entries(go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm)).empty  # a stock
    ext = replay_panic(frame, LOOSE, symbols=("MU",), signal_map=sm, start=SESSIONS[0].date(),
                       end=frame["session_date_ny"].max().date(), etf_symbols=("mu",))  # fmt: skip
    assert not entries(ext).empty
    spy = world({"SPY": path(HOLD_PATH)})
    res = go(spy, cfg=LOOSE, symbols=("SPY",), signal_map={"SPY": "SPY"})
    assert not entries(res).empty  # SPY is in the explicit set


def test_invalid_vix_bar_cannot_raise_an_alert():
    frame = etf_world(HOLD_PATH)
    frame["price_quality_pass"] = True
    assert not go(frame).signal_episodes.empty
    edit(frame, "^VIX", 30, price_quality_pass=False)
    assert go(frame).signal_episodes.empty


def test_invalid_signal_etf_bar_does_not_drop_the_stock_tracker():
    soxx = path(HOLD_PATH)
    ev = {"MU": [EarningsEvent(SESSIONS[10].date(), datetime(2023, 1, 17, 21, tzinfo=UTC))]}
    sm = {"MU": "SOXX", "SOXX": "SOXX"}
    base = world({"SOXX": soxx, "MU": soxx * 0.5})
    base["critical_prices_available"] = True
    ref = go(base, cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings=ev)
    assert not entries(ref).empty
    frame = base.copy()
    edit(frame, "SOXX", 50, critical_prices_available=False)  # an ARMED day before any entry
    res = go(frame, cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings=ev)
    pd.testing.assert_frame_equal(entries(res), entries(ref))
    d = res.daily_state.set_index("session_date")
    assert d.loc[SESSIONS[50].date(), "state"] == "watch"  # carried, not deleted
    assert d.loc[SESSIONS[50].date(), "signal_state"] == "ARMED"


def test_overlapping_episodes_trade_independently_and_replay_consistently():
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95), (130, 130), (138, 128),
           (150, 72), (156, 70), (162, 80), (167, 74), (181, 77), (182, 74.5), (183, 75.6),
           (196, 85), (230, 100)]  # fmt: skip
    vix = np.full(231, 15.0)
    vix[30] = vix[145] = 35.0
    frame = world({"SOXX": path(pts)}, vix=vix)
    res = go(frame)  # default config, not FAST
    assert len(res.signal_episodes) == 2
    old, new = SESSIONS[30].date(), SESSIONS[145].date()
    eps = res.episodes.set_index("alert_date")
    assert eps.loc[old, "exit_reason"] == "stop"
    assert eps.loc[new, "status"] == "open" and not pd.isna(eps.loc[new, "batch1_price"])
    d = res.daily_state
    both = d[d["session_date"] == SESSIONS[146].date()]
    assert set(both["alert_date"]) == {old, new}  # the old position holds while the new one watches
    assert set(both["state"]) == {"holding", "watch"}
    part = go(frame, start=100)  # starts after the old episode: only the new one exists
    rows = lambda r: r.daily_state[r.daily_state["alert_date"] == new].drop(  # noqa: E731
        columns="sig_episode").reset_index(drop=True)
    pd.testing.assert_frame_equal(rows(res), rows(part))
    as_rows = lambda df: df.astype(object).fillna("NA").to_dict("records")  # noqa: E731
    assert as_rows(res.episodes[res.episodes["alert_date"] == new]) == as_rows(part.episodes)


# ---- exits --------------------------------------------------------------------------------------


def only_exit(res):
    return list(exits(res)["trigger"])


def test_stop_close_below_s_fills_next_open():
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (66, 86), (70, 81), (100, 85.8)]
    res = go(etf_world(pts), cfg=LOOSE)
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "stop" and ep["exit_session"] > ep["exit_signal_session"]


def test_gap_down_through_stop_fills_at_the_open():
    frame = etf_world([*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (70, 86), (100, 86)])
    edit(frame, "SOXX", 69, close=78.0, low=77.5, open=86.0)  # close below S and B
    edit(frame, "SOXX", 70, open=70.0, low=69.0, close=70.5, high=71.0)
    res = go(frame, cfg=LOOSE)
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "structure_fail"
    x = exits(res).iloc[0]
    assert x["price"] == pytest.approx(70.0 * (1 - 5e-4))  # the open, minus slippage only


def test_structure_fail_by_signal_etf_and_by_stock_itself():
    soxx = path([*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (70, 90), (110, 100)])
    mu = soxx * 0.5
    ev = {"MU": [EarningsEvent(SESSIONS[10].date(), datetime(2023, 1, 17, 21, tzinfo=UTC))]}
    sm = {"MU": "SOXX", "SOXX": "SOXX"}
    # (a) the signal ETF closes below B_sig_pos while the stock stays above its own B_sym
    s1, m1 = soxx.copy(), mu.copy()
    s1[80:] = 70.0
    res = go(world({"SOXX": s1, "MU": m1}), cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings=ev)
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "structure_fail"
    assert ep["exit_signal_session"] == SESSIONS[80].date()
    # (b) the stock closes below its own B_sym while the ETF is fine
    s2, m2 = soxx.copy(), mu.copy()
    m2[80:] = 30.0
    res = go(world({"SOXX": s2, "MU": m2}), cfg=LOOSE, symbols=("MU",), signal_map=sm, earnings=ev)
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "structure_fail"
    assert ep["exit_signal_session"] == SESSIONS[80].date()


def test_trail_after_batch3_only():
    pts = [*HOLD_PATH[:-1], (100, 130), (110, 118), (130, 118)]
    res = go(etf_world(pts), cfg=LOOSE)
    ep = res.episodes.iloc[0]
    assert ep["batch3_trigger"] == "trend" and ep["exit_reason"] == "trail"
    # same drop without batch 3 (cfg without batch 3) does not trail out
    cfg = LOOSE.model_copy(update={"batch_pcts": (0.5, 0.5, 0.0)})
    res2 = go(etf_world(pts), cfg=cfg)
    assert res2.episodes.iloc[0]["exit_reason"] != "trail"


def test_partial_take_profit_once_one_third_per_batch():
    cfg = CFG.model_copy(update={"max_entry_atr": 100.0, "tp_r": 1.0})
    res = go(etf_world(HOLD_PATH), cfg=cfg)
    tp = exits(res)[exits(res)["trigger"] == "take_profit"]
    assert len(tp) == len(set(tp["batch"])) and np.allclose(tp["fraction"], 1 / 3)
    assert res.episodes.iloc[0]["partial_tp_session"] is not None
    assert len(set(tp["fill_session"])) == 1  # once per episode


def test_s_lifted_above_an_earlier_fill_does_not_trigger_partial_take_profit():
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (68, 87), (70, 90.5), (74, 89.4),
           (79, 91), (130, 91)]  # fmt: skip
    res = go(etf_world(pts), cfg=CFG.model_copy(update={"max_entry_atr": 100.0}))
    e = entries(res).set_index("batch")
    assert e.loc[2, "S"] > e.loc[1, "price"]  # the stop now sits above the batch-1 cost
    assert "take_profit" not in set(exits(res)["trigger"])


def test_stall_exit_when_no_second_batch():
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (63, 85.8), (100, 85.8)]
    res = go(etf_world(pts), cfg=LOOSE)
    ep = res.episodes.iloc[0]
    fill = day(ep["fill_session"])
    assert ep["exit_reason"] == "stall" and day(ep["exit_signal_session"]) == fill + 20


def test_max_hold_exit():
    cfg = LOOSE.model_copy(update={"max_hold_sessions": 15, "stall_timeout": 40})
    res = go(etf_world(HOLD_PATH), cfg=cfg)
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "max_hold"
    assert day(ep["exit_signal_session"]) == day(ep["fill_session"]) + 15


def test_exit_beats_entry_on_the_same_day():
    # stall fires on fill+20; a breakout also crosses on that very day -> only the exit happens
    pts = [*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (63, 85.8), (82, 85.8), (83, 100),
           (130, 100)]  # fmt: skip
    base = go(etf_world(pts, vol_days=(83,)), cfg=LOOSE)
    ep = base.episodes.iloc[0]
    assert ep["exit_reason"] == "stall" and day(ep["exit_signal_session"]) == 83
    assert 2 not in set(entries(base)["batch"])


def test_old_position_keeps_its_own_b_sig_after_the_etf_rearms():
    soxx = path([*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (75, 95), (130, 130),
                 (140, 110), (150, 102), (160, 118), (175, 100), (230, 130)])  # fmt: skip
    mu = soxx * 0.5
    vix = np.full(len(soxx), 15.0)
    vix[30] = 35.0
    vix[140] = 35.0  # a second panic episode on the ETF
    cfg = LOOSE.model_copy(
        update={"stall_timeout": 400, "max_hold_sessions": 400, "trail_atr": 100}
    )
    ev = {"MU": [EarningsEvent(SESSIONS[10].date(), datetime(2023, 1, 17, 21, tzinfo=UTC))]}
    sm = {"MU": "SOXX", "SOXX": "SOXX"}
    frame = world({"SOXX": soxx, "MU": mu}, vix=vix)
    res = go(frame, cfg=cfg, symbols=("MU",), signal_map=sm, earnings=ev)
    eps = res.signal_episodes
    assert len(eps) == 2 and eps.iloc[1]["B_sig"] > 100  # new episode, much higher B_sig
    assert eps.iloc[1]["end_reason"] == "structure_fail"  # closes below the new B_sig ...
    ep = res.episodes.iloc[0]
    assert ep["status"] == "open" and ep["B_sig_pos"] < 80  # ... but the old position stays on
    # it only leaves when the ETF closes below its own old B_sig_pos
    s2 = soxx.copy()
    s2[200:] = 70.0
    res = go(world({"SOXX": s2, "MU": mu}, vix=vix), cfg=cfg, symbols=("MU",), signal_map=sm,
             earnings=ev)  # fmt: skip
    ep = res.episodes.iloc[0]
    assert ep["exit_reason"] == "structure_fail"
    assert ep["exit_signal_session"] == SESSIONS[200].date()


def test_return_and_r_formula():
    res = go(etf_world([*HEAD, (46, 84), (60, 87), (61, 84.5), (62, 85.6), (66, 86), (70, 81),
                        (100, 85.8)]), cfg=LOOSE)  # fmt: skip
    ep = res.episodes.iloc[0]
    e, x = entries(res).iloc[0], exits(res).iloc[0]
    comm = 2e-4
    ratio = x["price"] / e["price"]
    ret = e["weight"] * ((ratio - 1) - comm * ratio - comm)
    risk = e["weight"] * (e["price"] - e["S"]) / e["price"]
    assert ep["return_pct"] == pytest.approx(ret) and ep["r_multiple"] == pytest.approx(ret / risk)


# ---- properties ---------------------------------------------------------------------------------


def random_world(seed, n=330, spikes=0.04, spike_until=None):
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0004, 0.02, n)) + 0.15 * np.sin(np.arange(n) / 9))
    volume = rng.lognormal(np.log(1e6), 0.4, n)
    vix = np.full(n, 15.0)
    hit = rng.random(n) < spikes
    if spike_until:
        hit[spike_until:] = False
    vix[hit] = 35.0
    return world({"SOXX": close}, volume=volume, vix=vix)


FAST_UPDATE = {
    "alert_timeout": 10, "entry_window": 15, "stall_timeout": 5, "max_hold_sessions": 20,
    "max_entry_atr": 100.0,
}  # fmt: skip
FAST = CFG.model_copy(update=FAST_UPDATE)


def test_every_position_exits_within_max_hold_plus_slack():
    fills = 0
    for seed in range(500):
        res = go(random_world(seed, n=480, spike_until=120), cfg=CFG.model_copy(
            update={"max_entry_atr": 100.0}))  # fmt: skip
        assert not res.episodes.duplicated(["symbol", "alert_date"]).any(), seed  # one per episode
        for ep in res.episodes.itertuples():
            fills += 1
            assert ep.status == "closed", (seed, ep.fill_session)
            gap = day(ep.exit_session) - day(ep.fill_session)
            assert gap <= CFG.max_hold_sessions + 20, (seed, gap)
    assert fills > 50


def test_future_shuffle_does_not_change_the_past():
    checked = 0
    for seed in range(12):
        frame = random_world(seed, n=330, spikes=0.05)
        cut = 200
        shuffled = frame.copy()
        rng = np.random.default_rng(seed + 100)
        for symbol in ("SOXX", "^VIX"):
            mask = (shuffled["symbol"] == symbol) & (shuffled["session_date_ny"] > SESSIONS[cut])
            for col in ("close", "open", "high", "low", "volume"):
                shuffled.loc[mask, col] = rng.permutation(shuffled.loc[mask, col].to_numpy())
            shuffled.loc[mask, "high"] = shuffled.loc[mask, ["open", "high", "close"]].max(axis=1)
            shuffled.loc[mask, "low"] = shuffled.loc[mask, ["open", "low", "close"]].min(axis=1)
        a, b = go(frame, cfg=FAST), go(shuffled, cfg=FAST)
        limit = SESSIONS[cut].date()
        keep = a.daily_state[a.daily_state["session_date"] <= limit].reset_index(drop=True)
        other = b.daily_state[b.daily_state["session_date"] <= limit].reset_index(drop=True)
        pd.testing.assert_frame_equal(keep, other)
        sig_a = a.signal_states[a.signal_states["session_date"] <= limit].reset_index(drop=True)
        sig_b = b.signal_states[b.signal_states["session_date"] <= limit].reset_index(drop=True)
        pd.testing.assert_frame_equal(sig_a, sig_b)
        checked += int((keep["decision"] != "").sum())
    assert checked > 0


def day_rows(res, d):
    """Rows of one session keyed by episode ALERT date (sig_episode numbering depends on start)."""
    rows = res.daily_state
    rows = rows[rows["session_date"] == d].drop(columns="sig_episode").copy()
    rows.loc[rows["decision"] == "pending", "decision"] = "accepted"  # last scan bar: no next bar
    return rows.sort_values("alert_date").astype(object).fillna("NA").to_dict("records")


def shift_inconsistency(window, seeds=30):
    bad = checked = 0
    for seed in range(seeds):
        frame = random_world(seed, n=330, spikes=0.05)
        full = go(frame, cfg=FAST).daily_state
        active = full[(full["state"] != "flat") | (full["decision"] != "")]
        days = sorted({d for d in active["session_date"] if day(d) > window})[:6]
        days.append(SESSIONS[150].date())
        whole = go(frame, cfg=FAST)
        for d in days:
            part = go(frame, cfg=FAST, start=day(d) - window, end=day(d))
            bad += int(day_rows(whole, d) != day_rows(part, d))
            checked += 1
    return bad, checked


def test_replay_start_shift_is_exactly_consistent_for_long_windows():
    bad, checked = shift_inconsistency(60)
    assert checked > 30 and bad == 0  # holds on these random worlds only; see the test below


def test_replay_start_shift_is_detected_for_a_short_window():
    bad, _ = shift_inconsistency(5)
    assert bad > 0  # the check can fail: a 5-session window loses ALERT episodes


def test_replay_from_the_fixed_full_history_start_is_deterministic():
    frame = cooldown_world()
    a, b = go(frame, start=0), go(frame, start=0)
    pd.testing.assert_frame_equal(a.signal_episodes, b.signal_episodes)
    pd.testing.assert_frame_equal(a.daily_state, b.daily_state)


def test_partial_replay_differs_from_full_history_under_cooldown_known_limitation():
    # Known limitation: with the cooldown, a replay that starts inside a surviving panic regime
    # needs a calm day first and never re-arms, while the full history re-opens ALERTs after
    # each end + cooldown. Scans and backtests must therefore replay from FULL_HISTORY_START.
    frame = cooldown_world()
    full = go(frame).signal_episodes
    part = go(frame, start=40).signal_episodes
    assert len(full) >= 2 and part.empty
