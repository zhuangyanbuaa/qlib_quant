import numpy as np
import pandas as pd
import pytest
from test_levels import SESSIONS, featurize, walk

from quant_system.backtest.levels_validation import (
    Px,
    _bootstrap_draws,
    analyze,
    bootstrap_diff,
    by_month,
    control_events,
    control_zones,
    detect_events,
    evaluate_criteria,
)
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.levels import LevelsConfig

BUF = 0.25


def make_px(edits=None, n=80):
    base = dict(open=100, high=101, low=100, close=100)
    cols = {k: np.full(n, v, float) for k, v in base.items()}
    for (name, row), value in (edits or {}).items():
        cols[name][row] = value
    return Px(
        symbol="AAA", dates=np.array(SESSIONS[:n].values, dtype="datetime64[ns]"),
        ordinal=np.arange(n, dtype=np.int64) + 10, atr=np.ones(n), critical=np.ones(n, bool),
        **cols,
    )  # fmt: skip


def zone_table(rows, lower=94.0, upper=95.0, strength=1.0):
    return pd.DataFrame({
        "r": list(rows), "lower": lower, "upper": upper, "grade": "A",
        "strength": strength, "dist_atr": -1.0,
    })  # fmt: skip


def test_support_event_first_entry_dedup_and_hold_includes_t_and_gap_through():
    px = make_px(
        {("low", 20): 94.5, ("low", 21): 94.5, ("low", 26): 94.5,
           ("low", 40): 92.5, ("close", 40): 93.0, ("low", 75): 94.5}
    )  # fmt: skip
    ev = detect_events(px, zone_table(range(0, 79)), BUF)
    # t=21 is not a first entry (low_20 already inside); t=26 is within 10 sessions of 20;
    # t=75 has no complete t..t+10 window and is dropped
    assert list(ev["t"]) == [20, 40]
    # t=40: close 93.0 < 94 - 0.25 on the event day itself, gap-through fails the hold
    assert list(ev["held"]) == [1.0, 0.0]
    assert set(ev["side"]) == {1}


def test_resistance_event_and_sides_dedup_independently():
    # highs are 101 by default; lower them so the day-20 high enters the zone from below
    base = {("high", i): 99.0 for i in range(80)} | {("high", 20): 100.6, ("high", 21): 100.6}
    z = zone_table(range(0, 70), lower=100.5, upper=101.0)
    ev = detect_events(make_px(base), z, BUF)
    assert list(ev["side"]) == [-1] and list(ev["t"]) == [20]  # t=21 is not a first entry


def test_hold_for_resistance_fails_when_close_breaks_upper_edge():
    px = make_px(
        {("high", i): 99.0 for i in range(80)} | {("high", 20): 100.6, ("close", 25): 101.5}
    )
    z = zone_table(range(0, 70), lower=100.5, upper=101.0)
    (row,) = detect_events(px, z, BUF).to_dict("records")
    assert row["t"] == 20 and row["held"] == 0.0


def test_missing_next_session_or_blocked_day_gives_no_event():
    px = make_px({("low", 20): 94.5})
    gap = px.ordinal.copy()
    gap[20:] += 1
    from dataclasses import replace

    assert detect_events(replace(px, ordinal=gap), zone_table(range(0, 70)), BUF).empty
    blocked = px.critical.copy()
    blocked[20] = False
    assert detect_events(replace(px, critical=blocked), zone_table(range(0, 70)), BUF).empty


def test_control_zones_exclude_near_real_and_events_use_same_rule():
    px = make_px({("low", 20): 94.5})
    zones = zone_table(range(0, 70), lower=94.0, upper=95.0).assign(dist_atr=-6.0)
    rng = np.random.default_rng(1)
    cz = control_zones(zones, px, merge_atr=0.5, rng=rng)
    gap = np.maximum(np.maximum(94.0 - cz["upper"], cz["lower"] - 95.0), 0.0)
    assert (gap >= 0.5).all() and np.allclose(cz["upper"] - cz["lower"], 1.0)
    ev = control_events(px, zones, merge_atr=0.5, buf=BUF, rng=rng, slots=200)
    # every control event satisfies the support rule on the real price path
    sup = ev[ev["side"] > 0]
    assert len(sup) > 0
    assert (px.low[sup["t"] - 1] > sup["upper"]).all() and (px.low[sup["t"]] <= sup["upper"]).all()
    assert set(ev["held"]) <= {0.0, 1.0}


def test_bootstrap_resamples_calendar_month_blocks():
    a = {"2020-01": (10.0, 10), "2020-02": (0.0, 10)}  # hold 100% in Jan, 0% in Feb
    point, draws = _bootstrap_draws(a, None, 500, 1)
    assert point == pytest.approx(0.5)
    assert set(np.round(draws, 6)) <= {0.0, 0.5, 1.0}  # whole months resampled, nothing finer
    assert {0.0, 0.5, 1.0} <= set(np.round(draws, 6))
    res = bootstrap_diff(a, {"2020-01": (5.0, 10), "2020-02": (5.0, 10)}, n_boot=200)
    assert res["n_a"] == 20 and res["n_b"] == 20 and res["point"] == pytest.approx(0.0)
    assert res["lo"] < 0 < res["hi"]
    assert bootstrap_diff(a, None, n_boot=200) == bootstrap_diff(a, None, n_boot=200)


def test_by_month_pools_symbols_in_one_block():
    dates = pd.Series(pd.to_datetime(["2020-01-02", "2020-01-30", "2020-02-03"]))
    got = by_month(dates, pd.Series([1.0, 0.0, 1.0]))
    assert got == {"2020-01": (1.0, 2), "2020-02": (1.0, 1)}


def test_criteria_each_threshold():
    good = {
        "n_A": 200, "n_B": 300, "vs_random_lo": 0.02, "vs_raw_lo": 0.001,
        "hold_rate": {"A": 0.8, "B": 0.7, "C": 0.6},
    }  # fmt: skip
    assert evaluate_criteria(good)["verdict"] == "PASS"
    for key, bad in (
        ("n_A", 199), ("n_B", 10), ("vs_random_lo", 0.0199), ("vs_raw_lo", 0.0),
        ("vs_raw_lo", float("nan")),
        ("hold_rate", {"A": 0.8, "B": 0.8, "C": 0.6}),
    ):  # fmt: skip
        out = evaluate_criteria({**good, key: bad})
        assert out["verdict"] == "FAIL" and sum(not r["passed"] for r in out["criteria"]) == 1


def test_analyze_smoke_on_random_walk(tmp_path):
    frames = []
    for seed, name in ((11, "AAA"), (12, "BBB")):
        df = featurize(walk(seed, n=900, start=250))
        frames.append(df.assign(symbol=name))
    features = pd.concat(frames, ignore_index=True)
    start = SESSIONS[250 + 220].date()
    end = SESSIONS[250 + 899].date()
    report = analyze(
        features, ("AAA", "BBB"), LevelsConfig(), cache_dir=tmp_path, snapshot_run_id="x" * 8,
        start=start, end=end, n_boot=50, max_workers=1,
    )  # fmt: skip
    assert report["checkpoint_2b"]["verdict"] in ("PASS", "FAIL")
    assert len(list(tmp_path.glob("*.parquet"))) == 2 * 4  # base, raw, no_ma, no_pivot per symbol
    again = analyze(
        features, ("AAA", "BBB"), LevelsConfig(), cache_dir=tmp_path, snapshot_run_id="x" * 8,
        start=start, end=end, n_boot=50, max_workers=1,
    )  # fmt: skip
    assert again["periods"]["calibration"]["grades"] == report["periods"]["calibration"]["grades"]
    assert NyseSessionClock() is not None
