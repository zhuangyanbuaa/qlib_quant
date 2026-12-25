from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest import data_gate
from quant_system.domain.clocks import NyseSessionClock


def calendar(start: str, end: str) -> pd.DatetimeIndex:
    sessions = NyseSessionClock().calendar.sessions_in_range(start, end)
    return pd.DatetimeIndex(sessions).tz_localize(None)


SESSIONS = calendar("2021-02-22", "2021-03-12")
SPLIT = pd.Timestamp("2021-03-02")  # the known SOXL split inside SESSIONS


def bars(symbol="SOXL", closes=None, splits=(), drop=()) -> pd.DataFrame:
    close = pd.Series(100.0, index=SESSIONS) if closes is None else closes
    frame = pd.DataFrame(
        {
            "symbol": symbol,
            "session_date_ny": SESSIONS,
            "open": close.to_numpy(),
            "high": close.to_numpy(),
            "low": close.to_numpy(),
            "close": close.to_numpy(),
            "volume": 1000,
            "split_factor": [15.0 if d in splits else 1.0 for d in SESSIONS],
        }
    )
    return frame[~frame["session_date_ny"].isin(drop)]


def step(day, factor) -> pd.Series:
    close = pd.Series(100.0, index=SESSIONS)
    close[day:] *= factor
    return close


def soxl(frame) -> dict:
    return data_gate._split_check(frame, SESSIONS)["SOXL"]


def test_split_check_adjusted_split_passes_and_outside_dates_ignored() -> None:
    result = soxl(bars(splits=[SPLIT]))
    assert result["passed"] and [s["session"] for s in result["splits"]] == ["2021-03-02"]
    assert result["unlisted_splits"] == [] and result["other_large_moves"] == []


@pytest.mark.parametrize(
    "kwargs,problem",
    [
        ({"closes": step(SPLIT, 1 / 15), "splits": [SPLIT]}, "large_move"),
        ({"closes": step(SPLIT, 1.5), "splits": [SPLIT]}, "large_move"),
        ({"splits": [SPLIT], "drop": [SPLIT]}, "missing_bar"),
        ({"drop": [SPLIT]}, "missing_bar"),
        ({}, "missing_split_record"),
        ({"splits": [SPLIT], "drop": [SESSIONS[SESSIONS.get_loc(SPLIT) - 1]]},
         "missing_previous_bar"),
    ],
)  # fmt: skip
def test_split_check_failures(kwargs, problem) -> None:
    result = soxl(bars(**kwargs))
    assert not result["passed"]
    assert [s["problem"] for s in result["splits"]] == [problem]


def test_split_check_unlisted_split_listed_and_large_move_only_reported() -> None:
    other, jump = SESSIONS[2], SESSIONS[12]
    result = soxl(bars(closes=step(jump, 2.0), splits=[SPLIT, other]))
    assert result["passed"] and result["unlisted_splits"] == [other.date().isoformat()]
    assert [m["session"] for m in result["other_large_moves"]] == [jump.date().isoformat()]
    # An unlisted split day is still held to the 50% limit.
    assert not soxl(bars(closes=step(other, 2.0), splits=[SPLIT, other]))["passed"]
    missing = data_gate._split_check(bars(), SESSIONS)["SOXS"]
    assert not missing["passed"] and missing["error"] == "not_in_snapshot"


def test_symbol_table_missing_count_and_bad_bar_share() -> None:
    frame = bars(drop=[SESSIONS[3], SESSIONS[4]])
    frame.loc[frame["session_date_ny"] == SESSIONS[7], "low"] = 0.0
    manifest = {
        "symbols": ["SOXL"],
        "missing_sessions_by_symbol": {"SOXL": ["2021-02-25", "2021-02-26"]},
    }
    row = data_gate._symbol_table(frame, manifest)["SOXL"]
    assert row["rows"] == len(SESSIONS) - 2 and row["missing_count"] == 2
    assert row["first_session"] == "2021-02-22" and row["last_session"] == "2021-03-12"
    assert row["mask_fail_share"] == pytest.approx(1 / (len(SESSIONS) - 2))
    assert row["bad_bar_share"] == pytest.approx(3 / len(SESSIONS))


@pytest.mark.parametrize(
    "first,kept",
    [("2009-01-02", True), ("2010-03-01", True), ("2010-03-02", False), (None, False)],
)
def test_g2_boundary(first, kept) -> None:
    assert data_gate._keep_g2(first) is kept


def test_availability_is_over_every_dev_session() -> None:
    dev = calendar("2010-03-01", "2019-12-31")
    # Covers the first three dev sessions (one unavailable) plus one day outside dev.
    index = pd.DatetimeIndex(["2010-02-26", *dev[:3]])
    out = data_gate._availability(
        {"available": {"breadth": pd.Series([True, True, False, True], index=index)}}
    )
    rows = out["availability"]
    assert [r["year"] for r in rows] == list(range(2010, 2020))
    assert sum(r["sessions"] for r in rows) == len(dev)
    assert rows[0]["breadth"] == pytest.approx(2 / rows[0]["sessions"])
    assert all(r["breadth"] == 0 for r in rows[1:])
    assert out["unavailable_dates"]["breadth"] == [
        d.date().isoformat() for d in dev.delete([0, 2])
    ]


DEV = calendar("2015-01-02", "2015-01-09")


def seam(mine, other, name="x", keep_g2=True) -> dict:
    def side(values):
        inputs = {name: pd.DataFrame({"all": values}, index=DEV)}
        return {"features": {}, "inputs": inputs}

    raw = bars().assign(ingestion_run_id="a")
    return data_gate._seam(side(mine), side(other), bars(), raw, DEV, keep_g2)


ONES = [1.0] * len(DEV)


def test_live_input_path_raw_when_equal_and_both_missing_counts_as_equal() -> None:
    values = [np.nan, *ONES[1:]]
    out = seam(values, values)
    assert out["live_input_path"] == "raw" and out["differing_sessions"] == 0
    assert out["inputs"]["x"]["both_available_sessions"] == len(DEV) - 1


def test_live_input_path_blocked_and_counts_kept_apart() -> None:
    out = seam([1.0, 0.0, *ONES[2:]], [1.0, 1.0, np.nan, *ONES[3:]])
    assert out["live_input_path"] == "blocked_until_amendment"
    counts = out["inputs"]["x"]
    assert (counts["value_differs_sessions"], counts["one_sided_sessions"]) == (1, 1)
    assert out["differing_sessions"] == 2 and out["value_differing_sessions"] == 1
    assert counts["first_dates"] == [DEV[1].date().isoformat(), DEV[2].date().isoformat()]
    # One-sided availability alone blocks too.
    assert seam(ONES, [np.nan, *ONES[1:]])["live_input_path"] == "blocked_until_amendment"


def test_all_missing_input_raises_unless_it_is_a_dropped_g2_term() -> None:
    nothing = [np.nan] * len(DEV)
    with pytest.raises(ValueError, match="no dev session"):
        seam(nothing, nothing)
    with pytest.raises(ValueError, match="no dev session"):
        seam(ONES, nothing)
    with pytest.raises(ValueError, match="no dev session"):
        seam(nothing, nothing, name="market_G2.raw_state")
    assert seam(nothing, nothing, name="market_G2.raw_state", keep_g2=False)["inputs"] == {}


def test_split_before_the_first_bar_of_a_symbol_fails() -> None:
    result = soxl(bars(drop=SESSIONS[SESSIONS <= SPLIT]))
    assert not result["passed"]
    assert [(s["session"], s["problem"]) for s in result["splits"]] == [
        ("2021-03-02", "missing_bar")
    ]


def test_both_sides_only_outside_dev_still_raises() -> None:
    days = calendar("2019-12-30", "2020-01-03")
    values = [np.nan if d.year == 2019 else 1.0 for d in days]
    inputs = {"inputs": {"x": pd.DataFrame({"all": values}, index=days)}, "features": {}}
    raw = bars().assign(ingestion_run_id="a")
    with pytest.raises(ValueError, match="no dev session"):
        data_gate._seam(inputs, inputs, bars(), raw, days, True)


def test_known_split_list_is_pinned() -> None:
    assert data_gate.KNOWN_SPLITS["SOXL"] == (date(2015, 5, 20), date(2021, 3, 2))
    assert [d.isoformat() for d in data_gate.KNOWN_SPLITS["SOXS"]] == [
        "2015-05-20", "2017-05-01", "2019-06-28", "2020-08-28",
        "2022-03-28", "2024-04-15", "2026-03-05", "2026-07-15",
    ]  # fmt: skip
