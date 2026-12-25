from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest import gate_check
from quant_system.backtest.exit_study import StudyParams, _calendar
from quant_system.universe.config import load_rotation_config

PARAMS = StudyParams(cooldown_sessions=5, max_hold=252, slippage=0.0005, commission=0.0002)
BUY = 1.0005 * 1.0002
SELL = 0.9995 * 0.9998
SESSIONS = _calendar(date(2010, 2, 22), date(2019, 12, 31))
FIRST = SESSIONS.get_loc(pd.Timestamp("2010-03-01"))
N = len(SESSIONS)


def at(day: str) -> int:
    return SESSIONS.get_loc(pd.Timestamp(day))


def flags(*spans: tuple[int, int]) -> np.ndarray:
    held = np.zeros(N, dtype=bool)
    for lo, hi in spans:
        held[lo:hi] = True
    return held


def test_positions_buy_needs_inputs_and_held_survives_a_gap() -> None:
    state = pd.Series(["UP", "UP", "UP", "UP", "UNCLEAR", "UP", "DOWN", "UP"], dtype="string")
    ok = pd.Series([False, False, True, False, True, True, True, True])
    held = gate_check.positions(state, ok, 1)
    # Carried UP without inputs: no buy (t=0,1); bought on t=2; kept over the gap at t=3.
    assert held.tolist() == [False, False, False, True, True, False, True, False]
    # A position never starts before the first fill session, even if UP earlier.
    carried = pd.Series(["UP"] * 4, dtype="string")
    ok = pd.Series([True, True, False, True])
    assert gate_check.positions(carried, ok, 3).tolist() == [False, False, False, False]
    assert gate_check.positions(carried, ok, 2).tolist() == [False, False, True, True]
    missing = pd.Series([pd.NA, "UP"], dtype="string")
    assert not gate_check.positions(missing, pd.Series([True, True]), 1).any()


def test_daily_returns_by_hand() -> None:
    days = SESSIONS[:6]
    open_ = np.array([10.0, 11, 12, 13, 14, 15])
    close = np.array([10.5, 11.5, 12.5, 13.5, 14.5, 15.5])
    held = np.array([False, True, True, False, True, True])
    returns, trades = gate_check.daily_returns(open_, close, days, held, PARAMS)
    expected = [0, 11.5 / (11 * BUY) - 1, 12.5 / 11.5 - 1, 13 * SELL / 12.5 - 1,
                14.5 / (14 * BUY) - 1, 15.5 / 14.5 - 1]  # fmt: skip
    # The last row is still held: valued at the close with no exit cost.
    np.testing.assert_allclose(returns, expected, rtol=0, atol=1e-12)
    iso = [d.date().isoformat() for d in days]
    assert trades == [
        {"signal_session": iso[0], "earliest_order_session": iso[1], "fill_session": iso[1],
         "exit_signal_session": iso[2], "exit_fill_session": iso[3], "open": False},
        {"signal_session": iso[3], "earliest_order_session": iso[4], "fill_session": iso[4],
         "exit_signal_session": None, "exit_fill_session": None, "open": True},
    ]  # fmt: skip


def bars(paths: dict[str, np.ndarray] | None = None, sessions=SESSIONS) -> pd.DataFrame:
    default = 100 * 1.0003 ** np.arange(len(sessions))
    frames = []
    for symbol in ("SPY", "QQQ", "SOXX"):
        close = (paths or {}).get(symbol, default)
        frames.append(
            pd.DataFrame(
                {"session_date_ny": sessions, "symbol": symbol, "open": close, "close": close}
            )
        )
    return pd.concat(frames, ignore_index=True)


def gate(up: np.ndarray, available=True, sessions=SESSIONS) -> pd.DataFrame:
    raw = np.where(up, "UP", "DOWN")
    return pd.DataFrame(
        {"raw_state": pd.array(raw, dtype="string"), "inputs_available": available},
        index=pd.Index(sessions, name="session_date_ny"),
    )


ALL_UP = np.ones(N, dtype=bool)


def gates(**overrides) -> dict:
    names = ("market_G1", "semis_G1", "market_G2", "semis_G2")
    return {name: gate(overrides.get(name, ALL_UP)) for name in names}


def down(*spans: tuple[str, str]) -> np.ndarray:
    return ~flags(*((at(a), at(b)) for a, b in spans))


def test_always_up_equals_buy_and_hold_day_by_day() -> None:
    # The gate needs 5 sessions after its first, so start the history early enough.
    early = _calendar(date(2010, 1, 4), date(2019, 12, 31))
    first = early.get_loc(pd.Timestamp("2010-03-01"))
    state = gate_check.gate_states(
        pd.DataFrame(
            {"session_date_ny": early, "raw_state": "UP", "inputs_available": True}
        )
    )
    held = gate_check.positions(state["state"], state["inputs_available"], first)
    always = np.arange(len(early)) >= first
    assert (held == always).all()
    wave = 100 + 10 * np.sin(np.arange(len(early)) / 7)
    mine, trades = gate_check.daily_returns(wave, wave + 1, early, held, PARAMS)
    hold, _ = gate_check.daily_returns(wave, wave + 1, early, always, PARAMS)
    np.testing.assert_array_equal(mine, hold)
    assert mine[-1] == (wave[-1] + 1) / (wave[-2] + 1) - 1 and trades[0]["open"]


def test_periods_split_one_continuous_series() -> None:
    result = gate_check.evaluate(bars(), gates(), "id", PARAMS)
    spy = result["systems"]["G1"]["SPY"]
    assert len(spy["trades"]) == 1  # no rebuy at the period boundary
    parts = [spy["metrics"][p]["sessions"] for p in ("2010-2014", "2015-2019")]
    assert sum(parts) == spy["metrics"]["full"]["sessions"] == N - FIRST
    # The second period has no entry cost: pure close-to-close compounding.
    cagr = spy["metrics"]["2015-2019"]["cagr"]
    assert cagr == pytest.approx(1.0003**252 - 1)


def test_last_sell_signal_fills_on_dec_31_and_later_signal_does_not() -> None:
    state = pd.Series("UP", index=range(N), dtype="string")
    ok = pd.Series(True, index=range(N))
    assert at("2019-12-30") == N - 2 and at("2019-12-31") == N - 1
    state[N - 2] = "DOWN"
    held = gate_check.positions(state, ok, FIRST)
    _, trades = gate_check.daily_returns(np.ones(N), np.ones(N), SESSIONS, held, PARAMS)
    assert trades[-1]["exit_signal_session"] == "2019-12-30"
    assert trades[-1]["exit_fill_session"] == "2019-12-31" and not trades[-1]["open"]
    state[N - 2], state[N - 1] = "UP", "DOWN"
    held = gate_check.positions(state, ok, FIRST)
    _, trades = gate_check.daily_returns(np.ones(N), np.ones(N), SESSIONS, held, PARAMS)
    assert trades[-1]["open"] and trades[-1]["exit_fill_session"] is None


def test_removing_an_episode_can_fail_a_passing_period() -> None:
    dates = SESSIONS[FIRST:]
    hold = np.full(len(dates), 0.0004)
    hold[::50] = -0.03
    system = hold.copy()
    # Worse everywhere, except that it sits out a crash inside 2011-07..10.
    system[~((dates >= "2011-07-01") & (dates <= "2011-10-31"))] -= 0.0001
    crash = dates.get_loc(pd.Timestamp("2011-08-08"))
    hold[crash : crash + 5] = -0.1
    cells = {
        (c["period"], c["removed_episode"]): c["passed"]
        for c in gate_check.compare(dates, system, hold)
    }
    assert set(cells) == {
        ("2010-2014", None), ("2010-2014", "2011-07..10"), ("2015-2019", None),
        ("2015-2019", "2015-08..2016-02"), ("2015-2019", "2018-10..12"),
    }  # fmt: skip
    assert cells["2010-2014", None] and not cells["2010-2014", "2011-07..10"]
    assert not all(cells.values())


def test_never_entered_has_missing_mar_and_fails() -> None:
    result = gate_check.evaluate(bars(), gates(market_G1=~ALL_UP), "id", PARAMS)
    spy = result["systems"]["G1"]["SPY"]
    assert spy["trades"] == [] and np.isnan(spy["metrics"]["full"]["mar"])
    assert not any(c["passed"] for c in spy["comparisons"])
    assert result["passed"]["market"] is False


def crashing(*crashes: str) -> np.ndarray:
    step = np.full(N, 0.0006)
    step[::20] = -0.004
    for day in crashes:
        step[at(day) : at(day) + 10] = -0.03
    return 100 * np.cumprod(1 + step)


CRASHES = ("2011-03-01", "2012-05-01", "2016-06-01", "2017-05-01")
DODGE = down(
    ("2011-02-01", "2011-04-01"), ("2012-04-02", "2012-06-01"),
    ("2016-05-02", "2016-07-01"), ("2017-04-03", "2017-06-01"),
)  # fmt: skip


def test_g2_passing_cannot_replace_a_failing_g1() -> None:
    path = crashing(*CRASHES)
    paths = {s: path for s in ("SPY", "QQQ", "SOXX")}
    result = gate_check.evaluate(
        bars(paths), gates(market_G1=~ALL_UP, semis_G1=~ALL_UP, market_G2=DODGE, semis_G2=DODGE),
        "id", PARAMS,
    )  # fmt: skip
    assert all(result["systems"]["G2"][s]["passed"] for s in ("SPY", "QQQ", "SOXX"))
    assert result["passed"] == {"market": False, "semis": False}


def test_market_gate_needs_both_spy_and_qqq() -> None:
    crash = crashing(*CRASHES)
    calm = 100 * 1.0003 ** np.arange(N)
    both = gates(market_G1=DODGE, semis_G1=DODGE)
    good = gate_check.evaluate(bars({s: crash for s in ("SPY", "QQQ", "SOXX")}), both, "id", PARAMS)
    assert good["passed"] == {"market": True, "semis": True}
    # On a path without crashes, sitting out only loses.
    paths = {"SPY": crash, "QQQ": calm, "SOXX": crash}
    mixed = gate_check.evaluate(bars(paths), both, "id", PARAMS)
    assert mixed["systems"]["G1"]["SPY"]["passed"] and not mixed["systems"]["G1"]["QQQ"]["passed"]
    assert mixed["passed"] == {"market": False, "semis": True}


@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "SOXX"])
def test_missing_bar_raises(symbol) -> None:
    frame = bars()
    frame = frame[~((frame["symbol"] == symbol) & (frame["session_date_ny"] == "2014-03-03"))]
    with pytest.raises(ValueError, match=f"{symbol} lacks a usable bar.*2014-03-03"):
        gate_check.evaluate(frame, gates(), "id", PARAMS)


def test_shuffled_future_bars_do_not_change_past_results() -> None:
    rotation = load_rotation_config()
    symbols = (*rotation.sector_etfs, "SPY", "QQQ", "^VIX", "^VIX3M", "HYG", "IEF")
    sessions = _calendar(date(2009, 1, 2), date(2011, 12, 30))
    n, cut = len(sessions), len(sessions) - 200
    rng = np.random.default_rng(3)

    def run(order: np.ndarray) -> list:
        frames = []
        for i, symbol in enumerate(symbols):
            t = np.arange(n)
            close = (100 * (1 + 0.0004 * t) + 12 * np.sin(t / (40 + i) + i))[order]
            frames.append(
                pd.DataFrame(
                    {"symbol": symbol, "session_date_ny": sessions, "open": close,
                     "high": close + 0.5, "low": close - 0.5, "close": close, "volume": 1000}
                )
            )  # fmt: skip
        prices = pd.concat(frames, ignore_index=True)
        gate_frames = gate_check._side(prices, sessions, symbols, rotation)["gates"]
        out = []
        for name, frame in gate_frames.items():
            state = gate_check.gate_states(frame.reset_index())
            held = gate_check.positions(
                state["state"], state["inputs_available"], sessions.get_loc("2010-03-01")
            )
            assert held[:cut].any(), name
            out.append((state["state"][:cut].tolist(), held[:cut].tolist()))
        return out

    order = np.arange(n)
    shuffled = np.concatenate((order[:cut], rng.permutation(order[cut:])))
    assert run(order) == run(shuffled)


# Early enough for the gate to be confirmed UP before the first fill session.
EARLY = _calendar(date(2010, 1, 4), date(2019, 12, 31))


def early_gates(semis_up: bool = True, available=True) -> dict:
    up = np.ones(len(EARLY), dtype=bool)
    market = gate(up, available, EARLY)
    semis = gate(up if semis_up else ~up, available, EARLY)
    return {"market_G1": market, "semis_G1": semis, "market_G2": market, "semis_G2": semis}


def early_bars() -> pd.DataFrame:
    t = np.arange(len(EARLY))
    path = 100 * (1 + 0.0004 * t) + 12 * np.sin(t / 8)  # drawdowns in every window
    return bars({s: path for s in ("SPY", "QQQ", "SOXX")}, EARLY)


def test_always_up_metrics_equal_hold_and_pass_on_equality() -> None:
    result = gate_check.evaluate(early_bars(), early_gates(), "id", PARAMS)
    for symbol, system in result["systems"]["G1"].items():
        assert system["deciding"] and system["passed"], symbol
        for window, values in system["metrics"].items():
            other = system["hold_metrics"][window]
            assert values["max_dd"] == other["max_dd"] > 0, (symbol, window)
            key = "cagr" if "cagr" in values else "total_return"
            assert values[key] == other[key], (symbol, window)
    assert not result["systems"]["G2"]["SPY"]["deciding"]
    markdown = gate_check.render_markdown(result)
    assert "G2 rows are for reference only" in markdown
    rows = [line for line in markdown.splitlines() if line.startswith("| G")]
    compared = [r for r in rows if "True" in r or "False" in r]
    assert len(compared) == 30
    assert all(("(ref)" in r) == r.startswith("| G2 ") for r in compared)


def test_soxx_follows_the_semis_gate() -> None:
    result = gate_check.evaluate(early_bars(), early_gates(semis_up=False), "id", PARAMS)
    assert result["systems"]["G1"]["SOXX"]["trades"] == []
    assert result["systems"]["G1"]["SPY"]["trades"]


def test_up_state_without_inputs_does_not_buy() -> None:
    available = ~((EARLY >= "2010-02-01") & (EARLY <= "2010-03-31"))
    result = gate_check.evaluate(early_bars(), early_gates(available=available), "id", PARAMS)
    trade = result["systems"]["G1"]["SPY"]["trades"][0]
    assert (trade["signal_session"], trade["fill_session"]) == ("2010-04-01", "2010-04-05")


def test_switches_and_state_days_by_hand() -> None:
    days = pd.DatetimeIndex(
        ["2010-02-25", "2010-02-26", "2010-03-01", "2010-03-02", "2011-01-03", "2011-01-04"]
    )
    state = pd.Series(
        [pd.NA, "UNCLEAR", "UP", "UP", "DOWN", "UP"], index=days, dtype="string"
    )
    assert gate_check._state_stats(state, 2) == {
        "switches_by_year": {2010: 1, 2011: 2},
        "state_days": {"UP": 3, "UNCLEAR": 0, "DOWN": 1},
    }
