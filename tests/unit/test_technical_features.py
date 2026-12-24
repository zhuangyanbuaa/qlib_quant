import numpy as np
import pandas as pd

from quant_system.features.technical import (
    TechnicalFeatureConfig,
    build_technical_features,
)


def price_frame(symbol: str, closes: list[float]) -> pd.DataFrame:
    close = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "session_date_ny": pd.bdate_range("2024-01-02", periods=len(close)),
            "open": close - 0.2,
            "high": close + 1,
            "low": close - 1,
            "close": close,
            "volume": 1_000_000,
        }
    )


def short_config() -> TechnicalFeatureConfig:
    return TechnicalFeatureConfig(
        fast_ma=2,
        dip_ma=3,
        trend_ma=3,
        long_ma=4,
        trend_slope_lookback=1,
        rsi_period=2,
        atr_period=2,
        adx_period=2,
        relative_return_period=2,
    )


def test_features_do_not_change_when_future_price_changes() -> None:
    prices = pd.concat(
        [
            price_frame("QQQ", [100, 101, 102, 103, 104, 105]),
            price_frame("AAPL", [50, 51, 49, 50, 52, 53]),
        ],
        ignore_index=True,
    )
    original = build_technical_features(prices, config=short_config())
    changed_prices = prices.copy()
    last_aapl = (changed_prices["symbol"] == "AAPL") & (
        changed_prices["session_date_ny"] == changed_prices["session_date_ny"].max()
    )
    changed_prices.loc[last_aapl, ["open", "high", "low", "close"]] = [
        900,
        1_100,
        800,
        1_000,
    ]
    changed = build_technical_features(changed_prices, config=short_config())

    cutoff = original["session_date_ny"] < original["session_date_ny"].max()
    columns = ["ma5", "ma20", "ma50", "ma200", "rsi14", "atr20", "relative_return60"]
    pd.testing.assert_frame_equal(
        original.loc[cutoff, columns].reset_index(drop=True),
        changed.loc[cutoff, columns].reset_index(drop=True),
    )


def test_grouped_features_do_not_bleed_between_symbols() -> None:
    prices = pd.concat(
        [
            price_frame("QQQ", [100, 101, 102, 103, 104]),
            price_frame("FLAT", [10, 10, 10, 10, 10]),
        ],
        ignore_index=True,
    )

    features = build_technical_features(prices, config=short_config())
    flat_latest = features.loc[features["symbol"] == "FLAT"].iloc[-1]

    assert flat_latest["ma5"] == 10
    assert flat_latest["rsi14"] == 50
    assert flat_latest["return60"] == 0


def test_relative_return_uses_same_date_benchmark() -> None:
    prices = pd.concat(
        [
            price_frame("QQQ", [100, 100, 110, 110]),
            price_frame("AAPL", [100, 100, 120, 120]),
        ],
        ignore_index=True,
    )

    features = build_technical_features(prices, config=short_config())
    latest = features.loc[features["symbol"] == "AAPL"].iloc[-1]

    assert np.isclose(latest["return60"], 0.2)
    assert np.isclose(latest["benchmark_return60"], 0.1)
    assert np.isclose(latest["relative_return60"], 0.1)


def test_high_close_252_includes_current_bar_and_is_not_required() -> None:
    config = TechnicalFeatureConfig(high_close_window=4)
    prices = price_frame("AAA", [10, 12, 11, 9, 8, 13])
    result = build_technical_features(prices, config=config)

    assert result["high_close_252"].isna().tolist() == [True, True, True, False, False, False]
    assert result["high_close_252"].tolist()[3:] == [12.0, 12.0, 13.0]
    default = build_technical_features(price_frame("AAA", [10.0] * 100))
    assert default["high_close_252"].isna().all()


def test_high_close_252_excludes_peaks_older_than_the_window() -> None:
    old = price_frame("AAA", [500.0] + [100.0] * 259)  # peak 260 sessions back
    assert build_technical_features(old)["high_close_252"].iloc[-1] == 100.0
    inside = price_frame("AAA", [100.0] * 8 + [500.0] + [100.0] * 251)  # 252nd-oldest bar
    assert build_technical_features(inside)["high_close_252"].iloc[-1] == 500.0
    edge = price_frame("AAA", [500.0] + [100.0] * 252)  # 253 bars: peak just dropped out
    assert build_technical_features(edge)["high_close_252"].iloc[-1] == 100.0


def test_rotation_technical_windows_are_causal_and_per_symbol() -> None:
    prices = pd.concat(
        [
            price_frame("QQQ", list(range(1, 254))),
            price_frame("OTHER", [1000.0] * 253),
        ],
        ignore_index=True,
    )
    qqq = build_technical_features(prices).query("symbol == 'QQQ'").reset_index(drop=True)

    assert pd.isna(qqq.loc[218, "ma200_slope20"])
    assert np.isclose(qqq.loc[219, "ma200_slope20"], 120.5 / 100.5 - 1)
    assert pd.isna(qqq.loc[250, "high_close_252"])
    assert qqq.loc[251, "high_close_252"] == 252
    assert pd.isna(qqq.loc[49, "high_close_50_prior"])
    assert qqq.loc[50, "high_close_50_prior"] == 50

    cutoff = prices["session_date_ny"].unique()[251]
    shuffled = prices.sort_values("session_date_ny", ascending=False).copy()
    shuffled.loc[shuffled["session_date_ny"] > cutoff, "close"] = 9999
    changed = build_technical_features(shuffled).query("symbol == 'QQQ'").reset_index(drop=True)
    columns = ["ma200_slope20", "high_close_252", "high_close_50_prior"]
    pd.testing.assert_frame_equal(qqq.loc[:251, columns], changed.loc[:251, columns])


def test_nan_rows_make_rolling_features_nan_and_restart_wilder_smoothers() -> None:
    rng = np.random.default_rng(4)
    closes = 100 + rng.normal(0, 1, 60).cumsum()
    plain = price_frame("XYZ", list(closes))
    gapped = plain.copy()
    gapped.loc[30, ["open", "high", "low", "close", "volume"]] = np.nan
    config = TechnicalFeatureConfig()
    base = build_technical_features(plain, benchmark_symbol="XYZ", config=config)
    out = build_technical_features(gapped, benchmark_symbol="XYZ", config=config)

    # unaffected before the gap, NaN across the gap windows
    cols = ["ma5", "ma20", "atr20", "rsi14", "adx14", "return60"]
    pd.testing.assert_frame_equal(out.loc[:29, cols], base.loc[:29, cols])
    assert out.loc[30:34, "ma5"].isna().all() and not np.isnan(out.loc[35, "ma5"])
    assert out.loc[30:49, "ma20"].isna().all()
    # ATR restarts: NaN until 20 consecutive valid sessions (31..50) have accumulated
    assert out.loc[30:49, "atr20"].isna().all() and np.isfinite(out.loc[50, "atr20"])
    assert out.loc[30:43, "rsi14"].isna().all()
    assert not out.loc[30:, "feature_ready"].any()


def test_gap_free_features_match_independent_wilder_reference() -> None:
    rng = np.random.default_rng(9)
    frame = price_frame("XYZ", list(100 + rng.normal(0, 1, 80).cumsum()))
    out = build_technical_features(frame, benchmark_symbol="XYZ")
    prev = frame["close"].shift(1)
    tr = pd.concat(
        [frame["high"] - frame["low"], (frame["high"] - prev).abs(), (frame["low"] - prev).abs()],
        axis=1,
    ).max(axis=1)
    expected = tr.ewm(alpha=1 / 20, adjust=False, min_periods=20).mean()
    np.testing.assert_array_equal(out["atr20"].to_numpy(), expected.to_numpy())
