import numpy as np
import pandas as pd
import pytest

from quant_system.features.percentile import is_extreme, trailing_percentile


def test_strictly_increasing_latest_is_100():
    r = trailing_percentile(pd.Series(range(1, 11)), window=10, min_obs=5)
    assert r.percentile == 100.0 and r.value == 10.0 and r.n_obs == 10 and r.flags == ()


def test_minimum_is_zero():
    r = trailing_percentile(pd.Series([5, 4, 3, 2, 1]), window=5, min_obs=5)
    assert r.percentile == 0.0


def test_ties_use_average_rank():
    # latest=2 ties with another 2: ranks 2,3 -> avg 2.5 -> (2.5-1)/(4-1)*100 = 50
    r = trailing_percentile(pd.Series([1, 2, 3, 2]), window=4, min_obs=4)
    assert r.percentile == pytest.approx(50.0)
    # all equal: avg rank (n+1)/2 -> 50
    r = trailing_percentile(pd.Series([7.0] * 5), window=5, min_obs=5)
    assert r.percentile == pytest.approx(50.0)


def test_nan_skipped_and_not_counted():
    s = pd.Series([1, np.nan, 2, np.nan, 3, 4])
    r = trailing_percentile(s, window=10, min_obs=4)
    assert r.n_obs == 4 and r.percentile == 100.0
    assert trailing_percentile(pd.Series([1, 2, 3, np.nan]), 10, 3).value == 3.0


def test_window_by_position_not_valid_count():
    s = pd.Series([100, 101, float("nan"), 1, 2, 3])
    r = trailing_percentile(s, window=4, min_obs=3)
    assert r.n_obs == 3 and r.percentile == 100.0 and r.flags == ()
    # min_obs judged on valid count within the positional window
    r = trailing_percentile(s, window=4, min_obs=4)
    assert r.percentile is None and "insufficient_history" in r.flags


def test_latest_missing_flag():
    r = trailing_percentile(pd.Series([1, 2, 3, np.nan]), window=10, min_obs=3)
    assert r.value == 3.0 and r.percentile == 100.0 and r.flags == ("latest_missing",)
    r = trailing_percentile(pd.Series([1, 2, np.nan]), window=10, min_obs=3)
    assert r.flags == ("latest_missing", "insufficient_history")


def test_insufficient_history():
    r = trailing_percentile(pd.Series([1, 2, 3]), window=10, min_obs=4)
    assert r.percentile is None and r.n_obs == 3 and "insufficient_history" in r.flags
    empty = trailing_percentile(pd.Series([], dtype=float))
    assert empty.percentile is None and empty.value is None and empty.n_obs == 0


def test_window_uses_last_1260_only():
    # early huge values fall outside the window; latest is the min of the last 1260
    s = pd.Series([1000.0] * 100 + list(range(1260, 0, -1)))
    r = trailing_percentile(s)
    assert r.n_obs == 1260 and r.percentile == 0.0
    assert trailing_percentile(s, window=1360, min_obs=756).percentile == 0.0


def test_is_extreme_boundaries():
    assert is_extreme(10) and is_extreme(90) and is_extreme(0) and is_extreme(100)
    assert not is_extreme(10.01) and not is_extreme(89.99)
    assert not is_extreme(None)
    assert is_extreme(20, low=25) and is_extreme(80, high=75)
