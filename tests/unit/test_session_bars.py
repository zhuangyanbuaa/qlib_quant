import numpy as np
import pandas as pd
import pytest

from quant_system.features.session_bars import prepare_session_bars
from quant_system.features.technical import build_technical_features


def raw_bars(n=300, symbol="XYZ"):
    sessions = pd.bdate_range("2023-01-02", periods=n)
    close = 100.0 + np.arange(n)
    return sessions, pd.DataFrame(
        {
            "symbol": symbol,
            "session_date_ny": sessions,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000.0,
        }
    )


def test_missing_session_becomes_a_nan_row_not_a_filled_one() -> None:
    sessions, raw = raw_bars(10)
    out = prepare_session_bars(raw.drop(index=4), sessions)

    assert out["session_date_ny"].tolist() == sessions.tolist()
    assert out.loc[4, ["open", "high", "low", "close", "volume"]].isna().all()
    assert out.loc[5, "close"] == 105.0


def test_quality_failing_rows_are_blanked() -> None:
    sessions, raw = raw_bars(10)
    raw["is_stale"] = False
    raw.loc[3, "is_stale"] = True
    raw.loc[6, "close"] = -1.0
    out = prepare_session_bars(raw, sessions)

    assert out.loc[[3, 6], "close"].isna().all()
    assert out["close"].notna().sum() == 8


def test_duplicate_rows_and_bad_sessions_are_rejected() -> None:
    sessions, raw = raw_bars(5)
    with pytest.raises(ValueError, match="duplicate"):
        prepare_session_bars(pd.concat([raw, raw.iloc[:1]]), sessions)
    with pytest.raises(ValueError, match="sessions"):
        prepare_session_bars(raw, sessions[::-1])


def test_features_do_not_span_a_missing_session() -> None:
    # Computing features on the observed rows would bridge the gap and give ma50 at 80.
    sessions, raw = raw_bars(100)
    gapped = raw.drop(index=55)
    bridged = build_technical_features(gapped, benchmark_symbol="XYZ")
    assert bridged["ma50"].notna().sum() > 0
    features = build_technical_features(
        prepare_session_bars(gapped, sessions), benchmark_symbol="XYZ"
    )
    assert len(features) == 100
    assert features.loc[55:104, "ma50"].isna().all()
    assert features.loc[:48, "ma50"].isna().all()
    assert features.loc[54, "ma50"] == pytest.approx(np.mean(np.arange(5, 55) + 100.0))
    assert not features["feature_ready"].iloc[55:].any()


def test_stale_bar_does_not_contaminate_rolling_highs() -> None:
    sessions, raw = raw_bars(260)
    raw[["open", "high", "low", "close"]] = 100.0
    raw["is_stale"] = False
    raw.loc[230, ["open", "high", "low", "close"]] = 1000.0
    raw.loc[230, "is_stale"] = True
    features = build_technical_features(
        prepare_session_bars(raw, sessions), benchmark_symbol="XYZ"
    )
    last = features.iloc[-1]
    assert np.isnan(last["high_close_252"]) and np.isnan(last["high_close_50_prior"])
    # once the invalid session leaves the window the stale price never appears
    longer_sessions, longer = raw_bars(600)
    longer[["open", "high", "low", "close"]] = 100.0
    longer["is_stale"] = False
    longer.loc[230, ["open", "high", "low", "close"]] = 1000.0
    longer.loc[230, "is_stale"] = True
    tail = build_technical_features(
        prepare_session_bars(longer, longer_sessions), benchmark_symbol="XYZ"
    ).iloc[-1]
    assert tail["high_close_252"] == 100.0 and tail["high_close_50_prior"] == 100.0


def test_mask_gap_features_blanks_windows_spanning_a_gap():
    from quant_system.features.session_bars import mask_gap_features

    n = 80
    frame = pd.DataFrame(
        {"close": np.arange(1.0, n + 1), "ma50": 1.0, "ma50_slope20": 1.0, "atr20": 1.0}
    )
    frame.loc[40, "close"] = np.nan
    out = mask_gap_features(frame)
    assert out["atr20"].iloc[:19].isna().all() and out["atr20"].iloc[19:40].notna().all()
    assert out["atr20"].iloc[40:60].isna().all() and out["atr20"].iloc[60:].notna().all()
    assert out["ma50"].isna().all()
    assert out["ma50_slope20"].isna().all()
    assert frame["atr20"].notna().all()
