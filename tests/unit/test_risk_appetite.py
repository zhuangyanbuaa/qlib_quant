import pandas as pd

from quant_system.features.risk_appetite import build_risk_appetite_features


def test_risk_appetite_aligns_sessions_without_filling_price_gaps() -> None:
    dates = pd.bdate_range("2024-01-02", periods=101)
    prices = pd.concat(
        [
            pd.DataFrame({"session_date_ny": dates, "symbol": symbol, "close": close})
            for symbol, close in (("^VIX", 20), ("^VIX3M", 25), ("HYG", 30), ("IEF", 60))
        ],
        ignore_index=True,
    )
    gap = prices["session_date_ny"] == dates[50]
    prices.loc[gap & (prices["symbol"] == "^VIX3M"), "close"] = 0
    prices = prices.loc[~(gap & (prices["symbol"] == "IEF"))]
    result = build_risk_appetite_features(prices.iloc[::-1], sessions=dates)

    assert result["session_date_ny"].tolist() == dates.tolist()
    assert result.loc[49, "vix_term"] == 0.8
    assert result.loc[49, "credit_ratio_ma50"] == 0.5
    assert result.loc[50, ["vix_term", "credit_ratio", "credit_ratio_ma50"]].isna().all()
    assert result.loc[51, "credit_ratio"] == 0.5
    assert pd.isna(result.loc[99, "credit_ratio_ma50"])
    assert result.loc[100, "credit_ratio_ma50"] == 0.5


def test_stale_row_makes_risk_inputs_unavailable() -> None:
    dates = pd.bdate_range("2024-01-02", periods=60)
    prices = pd.concat(
        [
            pd.DataFrame({"session_date_ny": dates, "symbol": symbol, "close": close})
            for symbol, close in (("^VIX", 20), ("^VIX3M", 25), ("HYG", 30), ("IEF", 60))
        ],
        ignore_index=True,
    )
    prices["is_stale"] = False
    stale = (prices["symbol"] == "HYG") & (prices["session_date_ny"] == dates[55])
    prices.loc[stale, "is_stale"] = True
    result = build_risk_appetite_features(prices, sessions=dates)

    assert result.loc[54, "credit_ratio_ma50"] == 0.5
    assert result.loc[55, ["credit_ratio", "credit_ratio_ma50"]].isna().all()
    assert result.loc[55, "vix_term"] == 0.8
    assert pd.isna(result.loc[56, "credit_ratio_ma50"])


def test_wholly_missing_session_is_nan_and_breaks_the_ma50_window() -> None:
    dates = pd.bdate_range("2024-01-02", periods=51)
    px = {"^VIX": 20, "^VIX3M": 25, "HYG": 30, "IEF": 60}
    prices = pd.DataFrame(
        [
            {"session_date_ny": d, "symbol": s, "close": c}
            for d in dates.delete(24)
            for s, c in px.items()
        ]
    )
    result = build_risk_appetite_features(prices, sessions=dates)

    assert len(result) == 51
    assert result.loc[24, ["vix_term", "credit_ratio", "credit_ratio_ma50"]].isna().all()
    assert result["credit_ratio_ma50"].isna().all()
    # Without the explicit calendar the same data would look like 50 contiguous sessions.
    assert build_risk_appetite_features(prices, sessions=dates.delete(24))[
        "credit_ratio_ma50"
    ].iloc[-1] == 0.5
