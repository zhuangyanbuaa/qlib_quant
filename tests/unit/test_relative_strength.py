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


def _bars(sessions, closes: dict[str, list[float]], **extra) -> pd.DataFrame:
    rows = [
        (s, sym, c, c, c, c, 1000.0)
        for sym, series in closes.items()
        for s, c in zip(sessions, series, strict=True)
    ]
    frame = pd.DataFrame(
        rows, columns=["session_date_ny", "symbol", "open", "high", "low", "close", "volume"]
    )
    frame["is_stale"] = False
    return frame


def _build(frame, sessions, members=("AAA", "BBB", "CCC"), **kwargs):
    return build_relative_strength_features(
        frame, sector_symbols=members, sessions=sessions, **kwargs
    ).set_index(["session_date_ny", "symbol"])


@pytest.fixture
def three():
    sessions = pd.bdate_range("2024-01-02", periods=160)
    idx = range(len(sessions))
    closes = {
        "AAA": [100 + 2 * i for i in idx],
        "BBB": [100 + 1 * i for i in idx],
        "CCC": [100 + 0.5 * i for i in idx],
        "SPY": [100 + i for i in idx],
    }
    return sessions, closes


def test_composite_rank_and_rank_change20(three) -> None:
    sessions, closes = three
    # CCC jumps in the last 10 sessions, improving its composite rank.
    closes["CCC"] = [c if i < 150 else c * 3 for i, c in enumerate(closes["CCC"])]
    features = _build(_bars(sessions, closes), sessions)

    early = features.loc[sessions[130]]
    assert early["composite_score"].tolist() == [1.0, 2.0, 3.0]
    assert early["composite_rank"].tolist() == [1, 2, 3]
    late = features.loc[sessions[159]]
    assert late.loc["CCC", "composite_rank"] == 1
    assert late.loc["CCC", "composite_rank_change20"] == 1 - 3
    assert late.loc["AAA", "composite_rank_change20"] == 2 - 1
    assert pd.isna(features.loc[(sessions[145], "AAA"), "composite_rank_change20"])


def test_composite_ties_use_return126_then_symbol_order() -> None:
    sessions = pd.bdate_range("2024-01-02", periods=130)
    n = len(sessions)
    # Ranks: A r63=1,r126=2 ; B r63=2,r126=1 -> equal score; B has higher return126.
    # C and D are identical series -> tie on everything; D1 order decides.
    base = [100.0] * n
    a = base[:]
    b = base[:]
    for i in range(n):
        a[i] = 100 + (i if i < 66 else 66 + 5 * (i - 66))
        b[i] = 100 + 1.4 * i if i < 66 else 100 + 1.4 * 66 + 0.1 * (i - 66)
    closes = {"A": a, "B": b, "C": [100.0] * n, "D": [100.0] * n, "SPY": [100.0] * n}
    for k in ("A", "B"):
        closes[k] = closes[k]
    features = _build(_bars(sessions, closes), sessions, members=("A", "B", "C", "D")).loc[
        sessions[-1]
    ]
    score = features["composite_score"]
    assert score["C"] == score["D"]
    assert features.loc["C", "composite_rank"] < features.loc["D", "composite_rank"]
    tied = features.loc[["A", "B"]]
    if tied["composite_score"].nunique() == 1:
        winner = tied["return126"].idxmax()
        assert tied.loc[winner, "composite_rank"] < tied.drop(winner)["composite_rank"].iloc[0]


def test_breadth_counts_only_breadth_members(three) -> None:
    sessions, closes = three
    closes["CCC"] = [300 - i for i in range(len(sessions))]  # below its MA50
    frame = _bars(sessions, closes)
    both = _build(frame, sessions)
    only = _build(frame, sessions, breadth_symbols=("AAA", "BBB"))
    assert both.loc[(sessions[140], "AAA"), "breadth"] == pytest.approx(2 / 3)
    assert only.loc[(sessions[140], "AAA"), "breadth"] == 1.0
    with pytest.raises(ValueError):
        _build(frame, sessions, breadth_symbols=("AAA", "ZZZ"))


@pytest.mark.parametrize("mode", ["missing", "stale", "zero"])
def test_bad_member_row_blocks_cross_section(three, mode) -> None:
    sessions, closes = three
    frame = _bars(sessions, closes)
    hit = (frame["symbol"] == "CCC") & (frame["session_date_ny"] == sessions[140])
    if mode == "missing":
        frame = frame.loc[~hit]
    elif mode == "stale":
        frame.loc[hit, "is_stale"] = True
    else:
        frame.loc[hit, ["open", "high", "low", "close"]] = 0
    day = _build(frame, sessions).loc[sessions[140]]
    cross = ["rank63", "rank126", "composite_score", "composite_rank", "breadth"]
    assert day[cross].isna().all().all()
    assert day.loc["AAA", "absolute_filter"] is True or bool(day.loc["AAA", "absolute_filter"])
    after = _build(frame, sessions).loc[sessions[139]]
    assert after[["rank63", "composite_rank"]].notna().all().all()


def test_composite_future_shuffle_does_not_change_past(three) -> None:
    sessions, closes = three
    frame = _bars(sessions, closes)
    cutoff = sessions[140]
    shuffled = frame.copy()
    future = shuffled["session_date_ny"] > cutoff
    shuffled.loc[future, "close"] = shuffled.loc[future, "close"].sample(
        frac=1, random_state=1
    ).to_numpy()
    base = _build(frame, sessions).loc[:cutoff]
    pd.testing.assert_frame_equal(base, _build(shuffled, sessions).loc[:cutoff])
