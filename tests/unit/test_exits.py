import numpy as np
import pandas as pd
import pytest

from quant_system.strategy.exits import (
    RULES,
    chandelier,
    first_exit,
    giveback,
    hold_n,
    ma50_break,
    mfe,
    profit_lock,
)


def make_frame(closes, atr=1.0, ma50=100.0, start="2023-01-02"):
    n = len(closes)
    return pd.DataFrame(
        {
            "session_date_ny": pd.bdate_range(start, periods=n),
            "close": [float(c) for c in closes],
            "ma50": np.broadcast_to(np.asarray(ma50, dtype=float), n).copy(),
            "atr20": np.broadcast_to(np.asarray(atr, dtype=float), n).copy(),
        }
    )


def day(frame, i):
    return frame["session_date_ny"].iloc[i]


def run(rule, frame, signal=0, fill=1, t=1, entry=100.0):
    return rule(entry, day(frame, signal), day(frame, fill), frame, day(frame, t))


def test_chandelier_boundary() -> None:
    # HC=110, atr=2, k=3 -> stop 104
    frame = make_frame([100, 110, 104, 103.99], atr=2.0)
    d = run(RULES["chandelier_3"], frame, t=2)
    assert not d.exit and d.stop_level == 104.0
    d = run(RULES["chandelier_3"], frame, t=3)
    assert d.exit and d.reason == "chandelier_3" and d.stop_level == 104.0
    assert not run(RULES["chandelier_4"], frame, t=3).exit  # stop 102


def test_chandelier_hc_starts_at_fill_session() -> None:
    frame = make_frame([200, 100, 100, 95], atr=2.0)
    assert run(RULES["chandelier_3"], frame, t=2).stop_level == 94.0


def test_ma50_break_single_day_holds_two_days_exit() -> None:
    frame = make_frame([101, 101, 99, 101, 99, 98], ma50=100.0)
    assert not run(ma50_break, frame, fill=1, t=2).exit
    assert not run(ma50_break, frame, fill=1, t=3).exit
    d = run(ma50_break, frame, fill=1, t=5)
    assert d.exit and d.reason == "ma50_break" and d.stop_level is None


def test_ma50_break_prior_day_before_fill_not_counted() -> None:
    frame = make_frame([99, 99, 101], ma50=100.0)
    assert not run(ma50_break, frame, signal=0, fill=1, t=1).exit
    frame = make_frame([101, 99, 99], ma50=100.0)
    assert run(ma50_break, frame, signal=0, fill=1, t=2).exit


def test_profit_lock_initial_stop_and_breakeven_and_trail() -> None:
    # signal atr=2 -> R=4, initial stop 96
    frame = make_frame([100, 100, 99, 95.9], atr=2.0)
    d = run(profit_lock, frame, t=2)
    assert not d.exit and d.stop_level == 96.0
    d = run(profit_lock, frame, t=3)
    assert d.exit and d.reason == "profit_lock"

    # HC=108 (>= entry+2R) -> stop 100 and never falls back
    frame = make_frame([100, 108, 104, 100.5, 99.9], atr=2.0)
    assert run(profit_lock, frame, t=3).stop_level == 100.0
    d = run(profit_lock, frame, t=4)
    assert d.exit and d.stop_level == 100.0


def test_profit_lock_4r_chandelier_never_lowers() -> None:
    # HC=116 (>= entry+4R): stop = 116 - 3*2 = 110, then atr widens and stop stays
    frame = make_frame([100, 116, 112, 112], atr=[2, 2, 2, 5])
    assert run(profit_lock, frame, t=2).stop_level == 110.0
    assert run(profit_lock, frame, t=3).stop_level == 110.0
    frame = make_frame([100, 116, 112, 109.9], atr=2.0)
    assert run(profit_lock, frame, t=3).exit


def test_profit_lock_warmup_changes_r() -> None:
    tail = [100.0] * 6
    quiet = make_frame([100] * 20 + tail, atr=[1.0] * 20 + [2.0] * 6)
    noisy = make_frame([100] * 20 + tail, atr=[5.0] * 20 + [2.0] * 6)
    # identical bars from signal session (index 20); only earlier history differs
    pd.testing.assert_frame_equal(
        quiet.iloc[20:].reset_index(drop=True), noisy.iloc[20:].reset_index(drop=True)
    )
    a = run(profit_lock, quiet, signal=20, fill=21, t=22)
    b = run(profit_lock, noisy, signal=20, fill=21, t=22)
    assert a.stop_level == b.stop_level  # same atr at signal session
    quiet.loc[20, "atr20"], noisy.loc[20, "atr20"] = 1.5, 3.0  # warm-up-dependent atr
    a = run(profit_lock, quiet, signal=20, fill=21, t=22)
    b = run(profit_lock, noisy, signal=20, fill=21, t=22)
    assert a.stop_level == 97.0 and b.stop_level == 94.0
    quiet.loc[22, "close"] = noisy.loc[22, "close"] = 95.0
    assert run(profit_lock, quiet, signal=20, fill=21, t=22).exit
    assert not run(profit_lock, noisy, signal=20, fill=21, t=22).exit


def test_hold_and_max_hold_boundaries() -> None:
    frame = make_frame([100] * 260)
    assert not run(RULES["hold_5"], frame, fill=1, t=5).exit
    d = run(RULES["hold_5"], frame, fill=1, t=6)
    assert d.exit and d.reason == "hold_5" and d.stop_level is None
    assert not run(ma50_break, frame, fill=1, t=252).exit
    d = run(ma50_break, frame, fill=1, t=253)
    assert d.exit and d.reason == "max_hold"
    assert run(RULES["hold_252"], frame, fill=1, t=253).reason == "hold_252"
    assert run(RULES["chandelier_3"], frame, fill=1, t=253).reason == "max_hold"
    assert run(profit_lock, frame, fill=1, t=253).reason == "max_hold"


def test_rule_reason_beats_max_hold() -> None:
    closes = [100] * 255 + [80]
    frame = make_frame(closes, ma50=[100.0] * 255 + [100.0])
    frame.loc[254, "close"] = 80.0
    d = run(ma50_break, frame, fill=1, t=255)
    assert d.reason == "ma50_break"


def test_invalid_row_is_unavailable() -> None:
    frame = make_frame([100, 100, 90], atr=2.0)
    frame["is_stale"] = [False, False, True]
    assert not run(RULES["chandelier_3"], frame, t=2).exit


def test_future_shuffle_does_not_change_past() -> None:
    rng = np.random.default_rng(0)
    closes = 100 + rng.normal(0, 3, 60).cumsum()
    frame = make_frame(closes, atr=2.0, ma50=100.0)
    t = 30
    shuffled = frame.copy()
    tail = shuffled.iloc[t + 1 :].drop(columns="session_date_ny").sample(frac=1, random_state=1)
    shuffled.loc[shuffled.index[t + 1 :], ["close", "ma50", "atr20"]] = tail.to_numpy()
    for name, rule in RULES.items():
        for tt in range(1, t + 1):
            before = run(rule, frame, t=tt, entry=closes[1])
            assert before == run(rule, shuffled, t=tt, entry=closes[1]), name


def test_first_exit_matches_daily_calls() -> None:
    rng = np.random.default_rng(3)
    closes = 100 + rng.normal(0, 3, 120).cumsum()
    frame = make_frame(closes, atr=2.0, ma50=100.0)
    for name, rule in RULES.items():
        found = first_exit(name, closes[1], day(frame, 0), day(frame, 1), frame)
        expected = None
        for i in range(1, len(frame)):
            d = run(rule, frame, t=i, entry=closes[1])
            if d.exit:
                expected = (day(frame, i), d.reason, d.stop_level)
                break
        assert (found and (found.t, found.reason, found.stop_level)) == (expected or None), name


def test_mfe_and_giveback() -> None:
    assert mfe(100.0, 120.0) == pytest.approx(0.2)
    assert giveback(0.2, 0.05) == pytest.approx(0.75)
    assert giveback(0.0, -0.1) is None
    assert giveback(-0.05, -0.1) is None


def test_direct_rule_functions_exposed() -> None:
    frame = make_frame([100, 100, 100], atr=1.0)
    assert not chandelier(3, 100.0, day(frame, 0), day(frame, 1), frame, day(frame, 2)).exit
    assert not hold_n(5, 100.0, day(frame, 0), day(frame, 1), frame, day(frame, 2)).exit
