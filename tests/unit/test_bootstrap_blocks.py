import pandas as pd

from quant_system.backtest.levels_validation import bootstrap_diff, by_quarter


def test_by_quarter_boundaries():
    dates = pd.Series(pd.to_datetime(["2015-03-31", "2015-04-01", "2015-12-31", "2016-01-01"]))
    out = by_quarter(dates, pd.Series([1.0, 2.0, 3.0, 4.0]))
    assert out == {"2015Q1": (1.0, 1), "2015Q2": (2.0, 1), "2015Q4": (3.0, 1), "2016Q1": (4.0, 1)}


def test_by_quarter_pools_within_quarter():
    dates = pd.Series(pd.to_datetime(["2015-07-01", "2015-09-30"]))
    assert by_quarter(dates, pd.Series([1.0, 0.0])) == {"2015Q3": (1.0, 2)}


def test_bootstrap_diff_accepts_quarter_keys_reproducibly():
    q = pd.period_range("2015Q1", periods=8, freq="Q")
    dates = pd.Series(q.to_timestamp()).repeat(5).reset_index(drop=True)
    a = by_quarter(dates, pd.Series([1.0, 0.0] * 20))
    b = by_quarter(dates, pd.Series([0.0, 0.0, 1.0, 0.0] * 10))
    r1 = bootstrap_diff(a, b, n_boot=500, seed=7)
    r2 = bootstrap_diff(a, b, n_boot=500, seed=7)
    assert r1 == r2
    assert r1["n_a"] == 40
    assert r1["lo"] <= r1["point"] <= r1["hi"]
