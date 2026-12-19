import pandas as pd
import pytest

from quant_system.features.relative_strength import build_relative_strength_features


@pytest.fixture
def history() -> tuple[pd.DataFrame, pd.DatetimeIndex]:
    sessions = pd.bdate_range("2024-01-02", periods=130)
    prices = pd.DataFrame(
        [
            (session, symbol, 100 + step * index)
            for index, session in enumerate(sessions)
            for symbol, step in (("AAA", 2), ("BBB", -0.5), ("SPY", 1))
        ],
        columns=["session_date_ny", "symbol", "close"],
    )
    return prices, sessions


def test_relative_strength_uses_complete_windows_and_only_historical_prices(history) -> None:
    prices, sessions = history

    def build(frame: pd.DataFrame) -> pd.DataFrame:
        return build_relative_strength_features(
            frame, sector_symbols=("AAA", "BBB"), sessions=sessions
        ).set_index(["session_date_ny", "symbol"])

    features = build(prices)
    assert pd.isna(features.loc[(sessions[62], "AAA"), "rank63"])
    assert features.loc[(sessions[63], "AAA"), "rank63"] == 1
    assert pd.isna(features.loc[(sessions[125], "AAA"), "rank126"])
    assert features.loc[(sessions[126], "AAA"), "return126"] == pytest.approx(2.52)
    assert features.loc[(sessions[126], "BBB"), "rank126"] == 2
    assert features.loc[(sessions[126], "AAA"), "absolute_filter"]
    assert not features.loc[(sessions[126], "BBB"), "absolute_filter"]
    assert features.loc[(sessions[126], "AAA"), "breadth"] == 0.5

    changed = prices.iloc[::-1].copy()
    changed.loc[changed["session_date_ny"] > sessions[126], "close"] = 9999
    cutoff = sessions[126]
    pd.testing.assert_frame_equal(features.loc[:cutoff], build(changed).loc[:cutoff])


def test_missing_member_blocks_breadth_and_ranks_without_changing_denominator(history) -> None:
    prices, sessions = history
    prices = prices.loc[
        ~((prices["symbol"] == "BBB") & (prices["session_date_ny"] == sessions[126]))
        & ~prices["session_date_ny"].eq(sessions[128])
    ]
    features = build_relative_strength_features(
        prices, sector_symbols=("AAA", "BBB"), sessions=sessions
    ).set_index(["session_date_ny", "symbol"])

    day = features.loc[sessions[126]]
    assert day[["rank63", "rank126", "breadth"]].isna().all().all()
    assert day.loc["AAA", "absolute_filter"]
    assert pd.isna(day.loc["BBB", "absolute_filter"])
    assert features.loc[sessions[128]].isna().all().all()
    assert features.loc[sessions[129], ["return63", "return126", "breadth"]].isna().all().all()
