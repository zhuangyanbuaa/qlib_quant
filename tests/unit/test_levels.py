import dataclasses
import time

import numpy as np
import pandas as pd
import pytest

from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.levels import (
    LevelArrays,
    LevelsConfig,
    _rows,
    compute_levels,
    compute_levels_series,
    levels_at,
    load_levels_config,
    nearest,
    prepare_level_arrays,
    reward_risk,
)
from quant_system.features.structure import add_structure_features, pivot_columns

SESSIONS = NyseSessionClock().calendar.sessions
CFG = LevelsConfig()


def make_arrays(n=40, *, pivots=(), close=100.0, high=100.0, low=100.0, volume=1.0,
                vol_ma=1.0, atr=1.0, ma=(np.nan, np.nan, np.nan), edits=None):  # fmt: skip
    """Hand-built arrays; pivots are (confirm_row, 'high'|'low', price, pivot_row)."""
    given = dict(close=close, high=high, low=low, volume=volume, vol_ma=vol_ma, atr=atr)
    cols = {k: np.full(n, v, float) for k, v in given.items()}
    for (name, row), value in (edits or {}).items():
        cols[name][row] = value
    pv = sorted(pivots, key=lambda p: (p[0], p[1] == "high"))
    return LevelArrays(
        symbol="AAA",
        dates=np.array(SESSIONS[:n].values, dtype="datetime64[ns]"),
        ordinal=np.arange(n, dtype=np.int64) + 10,
        high=cols["high"], low=cols["low"], close=cols["close"], volume=cols["volume"],
        atr=cols["atr"], vol_ma=cols["vol_ma"],
        ma=np.tile(np.array(ma, float)[:, None], (1, n)),
        critical=np.ones(n, bool),
        pv_conf=np.array([p[0] for p in pv], int),
        pv_high=np.array([p[1] == "high" for p in pv], int),
        pv_price=np.array([p[2] for p in pv], float),
        pv_row=np.array([p[3] for p in pv], int),
    )  # fmt: skip


def centers(zones):
    return [round(z.center, 6) for z in zones]


def test_config_yaml_matches_defaults():
    from pathlib import Path

    assert load_levels_config(Path("configs/strategy/levels.yaml")) == CFG


def test_significance_filter_drops_small_swing_and_keeps_first():
    pv = [(5, "high", 110.0, 2), (10, "low", 109.5, 7), (15, "high", 111.0, 12)]
    zones = levels_at(make_arrays(pivots=pv), 30, CFG)
    # the 0.5 swing low fails 1.5*atr against the 110 high; 111 then has no passed opposite
    assert centers(zones) == [110.0, 111.0]
    big = [(5, "high", 110.0, 2), (10, "low", 105.0, 7), (15, "high", 111.0, 12)]
    assert centers(levels_at(make_arrays(pivots=big), 30, CFG)) == [105.0, 110.0, 111.0]


def test_significance_only_compares_inside_window():
    pv = [(5, "low", 100.0, 2), (12, "high", 100.5, 9)]
    cfg = LevelsConfig(lookback=20)
    # t=30: window rows 11..30 excludes the low confirmed at 5, so the high survives
    assert centers(levels_at(make_arrays(pivots=pv), 30, cfg)) == [100.5]
    # with the low in the window, the 0.5 swing is filtered out (only the low remains)
    assert centers(levels_at(make_arrays(pivots=pv), 25, LevelsConfig(lookback=40))) == [100.0]


def flip_zone(edits, pv=((5, "high", 110.0, 2),), cfg=CFG, ma=(np.nan,) * 3, t=30):
    zones = levels_at(make_arrays(pivots=list(pv), edits=edits, ma=ma), t, cfg)
    return zones


def test_flip_multiple_flips_and_max_flips_drop():
    up = {("close", slice(10, None)): 112.0}
    (z,) = flip_zone(up)
    assert z.flip_count == 1 and z.sources == ("flip",) and z.role == "support"
    down = {("close", slice(10, 15)): 112.0, ("close", slice(15, None)): 108.0}
    assert flip_zone(down)[0].flip_count == 2
    third = {**down, ("close", slice(20, None)): 112.0}
    assert flip_zone(third) == []  # 3 flips >= max_flips
    assert flip_zone(third, cfg=LevelsConfig(max_flips=4))[0].flip_count == 3


def test_break_needs_buffer_and_confirmation():
    assert flip_zone({("close", 10): 110.2})[0].flip_count == 0  # inside 0.25*atr buffer
    two = LevelsConfig(confirm_days=2)
    assert flip_zone({("close", 10): 112.0}, cfg=two)[0].flip_count == 0
    both = {("close", slice(10, 12)): 112.0, ("close", slice(12, None)): 110.0}
    assert flip_zone(both, cfg=two)[0].flip_count == 1
    spike = {("close", 10): 112.0, ("close", slice(11, None)): 110.0, ("volume", 10): 1.5}
    assert flip_zone(spike, cfg=two)[0].flip_count == 1  # volume substitutes confirmation
    nan_vol = {**spike, ("vol_ma", 10): np.nan}
    assert flip_zone(nan_vol, cfg=two)[0].flip_count == 0


def test_touch_excludes_confirm_day_and_flip_day_and_collapses_runs():
    # touch on the confirm day itself (row 5) is ignored
    assert flip_zone({("low", 5): 110.0, ("high", 5): 110.0})[0].touches == 0
    # consecutive touches (8, 9) are one; row 12 is a second
    e = {("low", 8): 110.2, ("high", 8): 112.0, ("low", 9): 110.2, ("high", 9): 112.0,
         ("low", 12): 110.2, ("high", 12): 112.0}  # fmt: skip
    (z,) = flip_zone(e)
    assert z.touches == 2 and z.last_tested == 12
    # the break day does not count as a touch
    brk = {("close", slice(10, None)): 112.0, ("low", 10): 109.9, ("high", 10): 112.0}
    assert flip_zone(brk)[0].touches == 0


def test_touches_dedupe_across_points_same_day():
    pv = [(5, "high", 110.0, 2), (6, "high", 110.3, 3)]
    e = {("low", 8): 110.2, ("high", 8): 112.0, ("low", 12): 110.2, ("high", 12): 112.0}
    (z,) = flip_zone(e, pv=pv)
    assert z.n_points == 2 and z.touches == 2  # not 4


def test_nan_vol_ma_gives_zero_volume_term_and_strength_formula():
    e = {("volume", 2): 2.0, ("low", 20): 110.2, ("high", 20): 112.0}
    ma = (110.1, np.nan, np.nan)  # inside the zone: +2
    (z,) = flip_zone(e, pv=[(5, "high", 110.0, 2)], ma=ma)
    # static = 3 + 1*1 touch + 1*2 vol ratio = 6; age = 30 - 20; ma +2
    assert z.strength == pytest.approx(6 * 0.5 ** (10 / 60) + 2)
    assert z.sources == ("ma", "pivot") and z.lower == 109.75 and z.upper == 110.25
    nan = {**e, ("vol_ma", 2): np.nan}
    (z2,) = flip_zone(nan, pv=[(5, "high", 110.0, 2)], ma=ma)
    assert z2.strength == pytest.approx(4 * 0.5 ** (10 / 60) + 2)


def test_volume_ratio_capped_at_three():
    (z,) = flip_zone({("volume", 2): 50.0}, t=5)
    assert z.strength == pytest.approx((3 + 3) * 0.5 ** (3 / 60))  # ratio 50 -> 3; age 5 - 2


def test_width_cap_and_greedy_trim():
    prices = [100.0, 100.4, 100.8, 101.2, 101.6, 102.0]
    confs = [5, 6, 7, 12, 9, 10]  # 101.2 is the latest-confirmed (greedy seed)
    pv = [(c, "high", p, c - 3) for p, c in zip(prices, confs, strict=True)]
    zones = levels_at(make_arrays(pivots=pv), 30, CFG)
    assert [(round(z.center, 3), z.n_points) for z in zones] == [(100.0, 1), (101.0, 4), (102.0, 1)]
    assert all(z.upper - z.lower <= 1.5 + 1e-9 for z in zones)


def test_ma_does_not_cluster_and_ma_only_zone_is_c():
    pv = [(5, "high", 110.0, 2)]
    plain = levels_at(make_arrays(pivots=pv), 30, CFG)
    with_ma = levels_at(make_arrays(pivots=pv, ma=(110.1, 125.0, np.nan)), 30, CFG)
    assert (with_ma[0].lower, with_ma[0].upper) == (plain[0].lower, plain[0].upper)
    assert with_ma[0].sources == ("ma", "pivot") and with_ma[0].n_points == 1
    ma_zone = with_ma[1]
    assert ma_zone.sources == ("ma",) and ma_zone.n_points == 0 and ma_zone.strength == 2.0
    assert (ma_zone.lower, ma_zone.upper) == (124.75, 125.25)
    big = LevelsConfig(ma_weights={"ma20": 9, "ma50": 9, "ma200": 9})
    assert levels_at(make_arrays(ma=(125.0, np.nan, np.nan)), 30, big)[0].grade == "C"


def test_role_by_close():
    pv = [(5, "high", 110.0, 2), (6, "low", 95.0, 3), (7, "high", 100.1, 4)]
    roles = {round(z.center, 1): z.role for z in levels_at(make_arrays(pivots=pv), 30, CFG)}
    assert roles == {110.0: "resistance", 95.0: "support", 100.1: "inside"}


def test_reward_risk_cases():
    levels = pd.DataFrame(
        {"lower": [96.0, 108.0, 115.0], "grade": ["A", "C", "B"], "role": ["support"] * 3}
    )
    assert reward_risk(levels, 100.0, 95.0) == pytest.approx(15 / 5)  # C-grade 108 ignored
    assert reward_risk(levels.iloc[:2], 100.0, 95.0) == float("inf")
    assert np.isnan(reward_risk(levels, 95.0, 95.0))
    assert np.isnan(reward_risk(levels, 94.0, 95.0))
    levels["role"] = ["support", "resistance", "resistance"]
    levels["dist_atr"] = [-4.0, 8.0, 15.0]
    assert nearest(levels, "above", "B")["lower"] == 115.0
    assert nearest(levels, "below", "A")["lower"] == 96.0
    assert nearest(levels, "below", "C")["lower"] == 96.0
    assert nearest(levels.iloc[1:2], "above", "B") is None


def test_config_rejects_inverted_grades():
    with pytest.raises(ValueError, match="grade_b"):
        LevelsConfig(grade_a=4.0, grade_b=5.0)


def test_swing_low_flips_to_resistance():
    (z,) = flip_zone({("close", slice(10, None)): 88.0}, pv=((5, "low", 90.0, 2),))
    assert z.flip_count == 1 and z.sources == ("flip",) and z.role == "resistance"


def test_touch_cap_truncates_strength_not_count():
    rows = (8, 10, 12, 14, 16, 18)
    e = {}
    for r_ in rows:
        e[("low", r_)], e[("high", r_)] = 110.2, 112.0
    (z,) = flip_zone(e)
    assert z.touches == 6
    assert z.strength == pytest.approx((3 + 4 + 1) * 0.5 ** (12 / 60))


def test_window_start_is_inclusive():
    cfg = LevelsConfig(lookback=20)  # t=30 -> window rows 11..30
    assert centers(levels_at(make_arrays(pivots=[(11, "high", 110.0, 8)]), 30, cfg)) == [110.0]
    assert levels_at(make_arrays(pivots=[(10, "high", 110.0, 7)]), 30, cfg) == []


def test_ma_on_zone_boundary_joins_zone_just_outside_does_not():
    pv = [(5, "high", 110.0, 2)]  # zone 109.75..110.25
    on = levels_at(make_arrays(pivots=pv, ma=(110.25, np.nan, np.nan)), 30, CFG)
    assert len(on) == 1 and on[0].sources == ("ma", "pivot")
    off = levels_at(make_arrays(pivots=pv, ma=(110.2501, np.nan, np.nan)), 30, CFG)
    assert len(off) == 2 and off[1].sources == ("ma",)


def test_same_day_confirmed_points_are_not_compared():
    pv = [(5, "high", 110.0, 2), (5, "low", 109.8, 2)]
    (z,) = levels_at(make_arrays(pivots=pv), 30, CFG)
    assert z.n_points == 2


def test_ma_only_zone_first_seen_is_nat():
    rows = _rows(make_arrays(ma=(125.0, np.nan, np.nan)), 30, CFG)
    assert len(rows) == 1 and pd.isna(rows[0]["first_seen"])


def test_confirm_days_boundary_day_two_at_t_plus_one():
    two = LevelsConfig(confirm_days=2)
    e = {("close", slice(10, None)): 112.0}
    assert flip_zone(e, cfg=two, t=10)[0].flip_count == 0  # only day 1 seen
    assert flip_zone(e, cfg=two, t=11)[0].flip_count == 1


def test_adjacency_uses_session_ordinals_not_rows():
    two = LevelsConfig(confirm_days=2)

    def gapped(arrays, row):  # a missing session between row-1 and row
        ordinal = arrays.ordinal.copy()
        ordinal[row:] += 1
        return dataclasses.replace(arrays, ordinal=ordinal)

    e = {("close", slice(10, 12)): 112.0, ("close", slice(12, None)): 110.0}
    base = make_arrays(pivots=[(5, "high", 110.0, 2)], edits=e)
    assert levels_at(gapped(base, 11), 30, two)[0].flip_count == 0
    assert levels_at(base, 30, two)[0].flip_count == 1
    t = {("low", 8): 110.2, ("high", 8): 112.0, ("low", 9): 110.2, ("high", 9): 112.0}
    arrays = make_arrays(pivots=[(5, "high", 110.0, 2)], edits=t)
    assert levels_at(arrays, 30, CFG)[0].touches == 1
    assert levels_at(gapped(arrays, 9), 30, CFG)[0].touches == 2


# --- full-pipeline properties on a random walk ---------------------------------------


def walk(seed=0, n=900, start=0):
    rng = np.random.default_rng(seed)
    close = 100 + np.cumsum(rng.normal(0, 1.2, n))
    open_ = close + rng.normal(0, 0.4, n)
    df = pd.DataFrame({
        "symbol": "AAA",
        "session_date_ny": SESSIONS[start : start + n],
        "open": open_,
        "high": np.maximum(open_, close) + rng.uniform(0, 1, n),
        "low": np.minimum(open_, close) - rng.uniform(0, 1, n),
        "close": close,
        "volume": rng.uniform(1e6, 2e6, n),
    })  # fmt: skip
    return df


def featurize(df):
    df = df.copy()
    for w in (20, 50, 200):
        df[f"ma{w}"] = df["close"].rolling(w, min_periods=w).mean()
    df = add_structure_features(df)
    df = df.join(pivot_columns(df))
    df["critical_prices_available"] = True
    return df


def test_stateless_full_history_equals_truncated():
    df = walk()
    full = featurize(df)
    seen = 0
    for t in (450, 600, 777, 899):
        cut = featurize(df.iloc[t - CFG.lookback - 300 : t + 1].reset_index(drop=True))
        asof = df["session_date_ny"].iloc[t]
        a, b = compute_levels(full, "AAA", asof), compute_levels(cut, "AAA", asof)
        seen += len(a)
        pd.testing.assert_frame_equal(a, b, check_exact=False, rtol=1e-9)
    assert seen > 10


@pytest.mark.parametrize("cfg", [CFG, LevelsConfig(confirm_days=2)])
def test_future_shuffle_and_deletion_do_not_change_table(cfg):
    df = walk(1)
    t = 600
    base = compute_levels(featurize(df), "AAA", df["session_date_ny"].iloc[t], cfg)
    shuffled = df.copy()
    cols = ["open", "high", "low", "close", "volume"]
    future = shuffled.loc[t + 1 :, cols].sample(frac=1, random_state=5)
    shuffled.loc[t + 1 :, cols] = future.to_numpy()
    cut = df.iloc[: t + 1]
    for variant in (shuffled, cut):
        got = compute_levels(featurize(variant), "AAA", df["session_date_ny"].iloc[t], cfg)
        pd.testing.assert_frame_equal(base, got)
    assert len(base) > 3


def test_blocked_or_missing_day_returns_empty_with_reason():
    full = featurize(walk(2, n=400))
    day = full["session_date_ny"].iloc[300]
    full.loc[300, "critical_prices_available"] = False
    out = compute_levels(full, "AAA", day)
    assert out.empty and out.attrs["empty_reason"] == "critical_prices_unavailable"
    out = compute_levels(full.drop(index=301), "AAA", full["session_date_ny"].iloc[301])
    assert out.empty and out.attrs["empty_reason"] == "missing_bar"
    series = compute_levels_series(full, "AAA", [day, full["session_date_ny"].iloc[350]])
    assert set(series["asof"]) == {full["session_date_ny"].iloc[350]}
    assert list(series.attrs["skipped"].values()) == ["critical_prices_unavailable"]


def test_gaps_in_window_counts_missing_sessions():
    full = featurize(walk(3, n=400))
    t_day = full["session_date_ny"].iloc[350]
    dropped = full.drop(index=[300, 301])
    out = compute_levels(dropped, "AAA", t_day)
    assert (out["gaps_in_window"] == 2).all() and not out.empty


def test_missing_columns_raise():
    with pytest.raises(ValueError, match="missing columns"):
        prepare_level_arrays(walk(n=50), "AAA")


def test_series_matches_single_day_calls():
    full = featurize(walk(4, n=500))
    days = full["session_date_ny"].iloc[300:305]
    series = compute_levels_series(full, "AAA", days)
    for d in days:
        one = compute_levels(full, "AAA", d)
        pd.testing.assert_frame_equal(
            series[series["asof"] == d].reset_index(drop=True), one
        )


def test_performance_4500_days():
    full = featurize(walk(7, n=4500))
    days = full["session_date_ny"]
    start = time.perf_counter()
    out = compute_levels_series(full, "AAA", days)
    elapsed = time.perf_counter() - start
    print(f"compute_levels_series 4500 sessions: {elapsed:.1f}s, rows={len(out)}")
    assert elapsed < 60
