import numpy as np
import pandas as pd
import pytest

from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.structure import (
    add_structure_features,
    confirmed_pivots,
    pivot_columns,
)
from quant_system.features.technical import _average_true_range, average_true_range

SESSIONS = NyseSessionClock().calendar.sessions_in_range("2024-01-02", "2024-06-28")
NEW_COLS = ["atr14", "ma20_slope5", "vol_ma20", "lower_wick_ratio", "drawdown60"]


def make_frame(seed=0, n=120, sessions=None):
    rng = np.random.default_rng(seed)
    sessions = SESSIONS[:n] if sessions is None else sessions
    n = len(sessions)
    close = 100 + np.cumsum(rng.normal(0, 1, n))
    open_ = close + rng.normal(0, 0.5, n)
    high = np.maximum(open_, close) + rng.uniform(0, 1, n)
    low = np.minimum(open_, close) - rng.uniform(0, 1, n)
    df = pd.DataFrame(
        {
            "symbol": "AAA",
            "session_date_ny": sessions,
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": rng.uniform(1e6, 2e6, n),
        }
    )
    df["ma20"] = df["close"].rolling(20, min_periods=20).mean()
    return df


def reference_pivots(df, as_of, L=3):
    """Brute-force definition, independent of the vectorised code."""
    df = df[df["session_date_ny"] <= as_of].reset_index(drop=True)
    out = []
    for t in range(2 * L, len(df)):
        win = df["session_date_ny"].iloc[t - 2 * L : t + 1]
        if SESSIONS.get_loc(win.iloc[-1]) - SESSIONS.get_loc(win.iloc[0]) != 2 * L:
            continue
        j = t - L
        for kind, col, lo in (("low", "low", True), ("high", "high", False)):
            v = df[col]
            left, right = v.iloc[j - L : j], v.iloc[j + 1 : t + 1]
            ok = (v[j] < left.min() and v[j] <= right.min()) if lo else (
                v[j] > left.max() and v[j] >= right.max()
            )
            if ok:
                out.append((kind, df["session_date_ny"][j], v[j], df["session_date_ny"][t]))
    return sorted(out, key=lambda r: (r[3], r[0]))


def as_tuples(p):
    return [
        (r.kind, r.pivot_date, r.value, r.confirmed_on) for r in p.itertuples(index=False)
    ]


@pytest.mark.parametrize("seed", range(5))
def test_future_shuffle_does_not_change_past(seed):
    df = make_frame(seed)
    t = int(np.random.default_rng(seed + 100).integers(30, 100))
    altered = df.copy()
    rng = np.random.default_rng(seed + 200)
    for col in ("open", "high", "low", "close", "volume"):
        altered.loc[t + 1 :, col] = rng.uniform(1, 500, len(df) - t - 1)
    for frame in (df, altered):
        frame["ma20"] = frame["close"].rolling(20, min_periods=20).mean()
    a, b = add_structure_features(df), add_structure_features(altered)
    pd.testing.assert_frame_equal(a.loc[:t, NEW_COLS], b.loc[:t, NEW_COLS])
    as_of = df["session_date_ny"][t]
    pd.testing.assert_frame_equal(
        confirmed_pivots(df, "AAA", as_of), confirmed_pivots(altered, "AAA", as_of)
    )


def test_pivot_visible_only_at_confirmation_day():
    df = make_frame(1)
    df["low"] = 50.0 + np.arange(len(df)) * 0.0 + 10
    df.loc[10, "low"] = 5.0  # unique low at row 10
    on_t = confirmed_pivots(df, "AAA", df["session_date_ny"][13])
    before = confirmed_pivots(df, "AAA", df["session_date_ny"][12])
    assert (on_t.kind == "low").sum() == 1 and (before.kind == "low").sum() == 0
    row = on_t[on_t.kind == "low"].iloc[0]
    assert row.pivot_date == df["session_date_ny"][10]
    assert row.confirmed_on == df["session_date_ny"][13] and row.value == 5.0


def test_plateau_low_takes_earliest_day():
    df = make_frame(2)
    df["low"] = 50.0
    df.loc[[10, 11], "low"] = 5.0
    p = confirmed_pivots(df, "AAA", df["session_date_ny"][40])
    lows = p[p.kind == "low"]
    assert list(lows.pivot_date) == [df["session_date_ny"][10]]


def test_zero_range_wick_is_zero():
    df = make_frame(3)
    df.loc[30, ["open", "high", "low", "close"]] = 100.0
    out = add_structure_features(df)
    assert out.loc[30, "lower_wick_ratio"] == 0


def test_missing_session_in_window_blocks_pivot():
    df = make_frame(4)
    df["low"] = 50.0
    df.loc[10, "low"] = 5.0
    full = confirmed_pivots(df, "AAA", df["session_date_ny"][20])
    assert (full.kind == "low").sum() == 1
    gapped = df.drop(index=12).reset_index(drop=True)  # drop a bar inside window
    assert (confirmed_pivots(gapped, "AAA", gapped["session_date_ny"][20]).kind == "low").sum() == 0


def test_vol_ma20_excludes_today():
    df = make_frame(5)
    df.loc[40, "volume"] = 1e12
    out = add_structure_features(df)
    assert out.loc[40, "vol_ma20"] == pytest.approx(df["volume"][20:40].mean())
    assert out.loc[41, "vol_ma20"] > 1e10


@pytest.mark.parametrize("seed", range(3))
def test_pivot_columns_match_confirmed_pivots_and_reference(seed):
    df = make_frame(seed)
    as_of = df["session_date_ny"].iloc[-1]
    p = confirmed_pivots(df, "AAA", as_of)
    cols = pivot_columns(df)
    from_cols = []
    for kind in ("low", "high"):
        hit = cols[cols[f"pivot_{kind}_confirmed"]]
        for i, r in hit.iterrows():
            from_cols.append(
                (kind, r[f"pivot_{kind}_date"], r[f"pivot_{kind}_value"], df["session_date_ny"][i])
            )
    from_cols.sort(key=lambda r: (r[3], r[0]))
    assert as_tuples(p) == from_cols == reference_pivots(df, as_of)
    assert len(from_cols) > 0


def test_atr_alias():
    df = make_frame(6)
    pd.testing.assert_series_equal(_average_true_range(df, 14), average_true_range(df, 14))


def from_cols(df, cols):
    out = []
    for kind in ("low", "high"):
        hit = cols[cols[f"pivot_{kind}_confirmed"]]
        for i, r in hit.iterrows():
            out.append(
                (kind, r[f"pivot_{kind}_date"], r[f"pivot_{kind}_value"], df["session_date_ny"][i])
            )
    return sorted(out, key=lambda r: (r[3], r[0]))


def rounded_frame(seed, n=120):
    df = make_frame(seed, n)
    df[["open", "high", "low", "close"]] = df[["open", "high", "low", "close"]].round(0)
    return df


@pytest.mark.parametrize("seed", range(6))
def test_rounded_prices_ties_match_reference(seed):
    df = rounded_frame(seed)
    as_of = df["session_date_ny"].iloc[-1]
    ref = reference_pivots(df, as_of)
    assert from_cols(df, pivot_columns(df)) == ref and len(ref) > 0
    assert as_tuples(confirmed_pivots(df, "AAA", as_of)) == ref


def test_ties_left_right_and_plateau_explicit():
    df = make_frame(7)
    df["high"] = 50.0
    df.loc[10, "high"] = 90.0
    df.loc[8, "high"] = 90.0  # left tie: not a pivot (strict on left)
    df.loc[20, "high"] = 90.0
    df.loc[22, "high"] = 90.0  # right tie: pivot (non-strict on right)
    df.loc[30:31, "high"] = 90.0  # plateau: earliest day wins
    cols = pivot_columns(df)
    dates = set(cols.loc[cols.pivot_high_confirmed, "pivot_high_date"])
    s = df["session_date_ny"]
    assert s[10] not in dates and s[20] in dates and s[30] in dates and s[31] not in dates


@pytest.mark.parametrize("seed", range(4))
def test_pivot_columns_future_shuffle_and_truncation(seed):
    df = rounded_frame(seed)
    rng = np.random.default_rng(seed + 300)
    for t in rng.integers(10, 110, 4):
        altered = df.copy()
        for col in ("open", "high", "low", "close", "volume"):
            altered.loc[t + 1 :, col] = rng.uniform(1, 500, len(df) - t - 1)
        full = pivot_columns(df)
        pd.testing.assert_frame_equal(full.iloc[:t], pivot_columns(altered).iloc[:t])
        pd.testing.assert_frame_equal(pivot_columns(df.iloc[: t + 1]), full.iloc[: t + 1])


@pytest.mark.parametrize(
    "drops",
    [[20, 50, 80], [10, 11], [0, 119], [30, 33, 36, 39], [5, 6, 7, 8, 9, 10, 11]],
)
def test_gaps_match_reference(drops):
    df = rounded_frame(11).drop(index=drops).reset_index(drop=True)
    as_of = df["session_date_ny"].iloc[-1]
    ref = reference_pivots(df, as_of)
    assert from_cols(df, pivot_columns(df)) == ref
    assert as_tuples(confirmed_pivots(df, "AAA", as_of)) == ref


def test_gap_at_window_edges_blocks_only_affected_windows():
    df = rounded_frame(12)
    df["low"] = 50.0
    df.loc[20, "low"] = 5.0  # pivot day 20, window rows 17..23
    for edge in (17, 23):  # first / last row of the window
        gapped = df.drop(index=edge).reset_index(drop=True)
        assert not pivot_columns(gapped).pivot_low_confirmed.any()
    outside = df.drop(index=16).reset_index(drop=True)
    assert pivot_columns(outside).pivot_low_confirmed.sum() == 1


def test_too_few_rows():
    for n in (3, 6):
        df = make_frame(13, n)
        assert not pivot_columns(df)[["pivot_low_confirmed", "pivot_high_confirmed"]].any().any()
        assert len(confirmed_pivots(df, "AAA", df["session_date_ny"].iloc[-1])) == 0
    df = make_frame(13, 7)
    assert from_cols(df, pivot_columns(df)) == reference_pivots(df, df["session_date_ny"].iloc[-1])


def interleaved():
    a = make_frame(21)
    b = make_frame(22).drop(index=[50]).reset_index(drop=True)
    b["symbol"] = "BBB"
    both = pd.concat([a, b]).sort_values(["session_date_ny", "symbol"]).reset_index(drop=True)
    return a, b, both


def test_interleaved_symbols_pivot_columns_match_separate():
    a, b, both = interleaved()
    got = pivot_columns(both)
    for sym, solo in (("AAA", a), ("BBB", b)):
        part = got[both.symbol == sym].reset_index(drop=True)
        pd.testing.assert_frame_equal(part, pivot_columns(solo))


def test_interleaved_symbols_add_structure_features_match_separate():
    a, b, both = interleaved()
    got = add_structure_features(both)
    for sym, solo in (("AAA", a), ("BBB", b)):
        part = got[both.symbol == sym].reset_index(drop=True)
        pd.testing.assert_frame_equal(part, add_structure_features(solo))


def test_unsorted_input_raises():
    df = make_frame(23)
    with pytest.raises(ValueError, match="strictly increasing"):
        add_structure_features(df.iloc[::-1])
    dup = pd.concat([df, df.iloc[[5]]]).sort_index()
    with pytest.raises(ValueError, match="strictly increasing"):
        add_structure_features(dup)


def test_missing_columns_raise():
    with pytest.raises(ValueError, match="ma20"):
        add_structure_features(make_frame(24).drop(columns=["ma20"]))


def test_out_of_calendar_range_raises():
    df = make_frame(25)
    df.loc[0, "session_date_ny"] = pd.Timestamp("1900-01-02")
    with pytest.raises(ValueError, match="1900-01-02"):
        pivot_columns(df)


def test_hand_computed_values():
    n = 70
    df = make_frame(26, n)
    df["open"] = df["close"] = 100.0
    df["high"], df["low"] = 101.0, 99.0  # true range 2 every day
    df.loc[14, ["high", "low"]] = [108.0, 92.0]  # true range 16
    df["ma20"] = 10.0 * np.arange(n)
    df.loc[20, "high"] = 200.0
    df.loc[69, "close"] = 150.0
    df.loc[40, ["open", "high", "low", "close"]] = [10.0, 13.0, 9.0, 12.0]
    out = add_structure_features(df)
    # Wilder alpha=1/14 seeded at 2: 2*13/14 + 16/14 = 3
    assert out.loc[14, "atr14"] == pytest.approx(3.0)
    assert out.loc[7, "ma20_slope5"] == pytest.approx(50.0)
    assert out.loc[69, "drawdown60"] == pytest.approx(1 - 150 / 200)  # spike at row 20 in window
    assert out.loc[40, "lower_wick_ratio"] == pytest.approx(0.25)  # (10-9)/(13-9)
