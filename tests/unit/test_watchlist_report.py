import json
from datetime import UTC, date, datetime
from uuid import uuid4

import pandas as pd
import pytest

from quant_system.decision.watchlist import build_watchlist_rows, run_watchlist_workflow
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import FutuWatchlistConfig, RotationLeadersConfig

AS_OF = date(2026, 6, 30)
CLOCK = NyseSessionClock()
SESSIONS = [s.date() for s in CLOCK.calendar.sessions_in_range("2025-03-03", "2026-07-10")]
UP_TO_AS_OF = [s for s in SESSIONS if s <= AS_OF]


def bar(symbol, session, close, *, available=None):
    available = available or CLOCK.available_at_utc(session)
    return DailyPrice(
        symbol=symbol,
        session_date_ny=session,
        timestamp_utc=CLOCK.session_close_utc(session),
        open=close,
        high=close + 1,
        low=close - 1,
        close=close,
        volume=1_000,
        adjusted=True,
        source="fixture",
        source_version="1",
        available_at_utc=available,
        fetched_at_utc=available,
        ingestion_run_id=uuid4(),
    )


def member(code, yahoo, kind="equity"):
    return {"futu_code": code, "yahoo_symbol": yahoo, "name": code, "kind": kind}


def config():
    members = [
        member("AAA", "AAA"),
        member("OLD", "OLD"),
        member("SHORT", "SHORT"),
        member("Y10", "^TNX", "yield"),
        member("HK", "0700.HK"),
        member("NONE", None),
        member("GONE", "GONE"),
        member("GAP", "GAP"),
        member("MID", "MID"),
        member("JP20", "1111.T"),
        member("JP40", "2222.T"),
        member("DAY", "DAY"),
        member("FIVE", "FIVE"),
        member("LAG5", "5555.T"),
        member("LAG7", "7777.T"),
        member("WEEK", "3333.T"),
    ]
    return FutuWatchlistConfig.model_validate(
        {
            "version": "t",
            "source_file": "x",
            "source_sha256": "0" * 64,
            "exported_on": "2026-12-22",
            "groups": [
                {"key": "daily", "name": "d", "members": members[:2]},
                {"key": "rest", "name": "r", "members": members[2:]},
            ],
        }
    )


LEADERS = RotationLeadersConfig.model_validate(
    {"version": "t", "leaders": {"technology": [{"symbol": s, "review_date": "2026-12-22"}
                                                for s in ("AAA", "X1", "X2")]}}
)  # fmt: skip


def seed(repository, records):
    run_id = uuid4()
    repository.write_daily_prices(
        [r.model_copy(update={"ingestion_run_id": run_id}) for r in records], run_id=run_id
    )


def build(tmp_path, *, extra=(), as_of=AS_OF, leaders=LEADERS):
    repository = ParquetRepository(tmp_path / "data")
    records = [bar("AAA", s, 100 + i) for i, s in enumerate(UP_TO_AS_OF)]  # 100.. rising
    records += [bar("OLD", s, 50.0) for s in UP_TO_AS_OF[:-5]]  # last bar 5 sessions early
    records += [bar("SHORT", s, 20 + i) for i, s in enumerate(UP_TO_AS_OF[-100:])]
    records += [bar("^TNX", s, 4.0 + (0.05 if s == AS_OF else 0)) for s in UP_TO_AS_OF[-60:]]
    n = len(UP_TO_AS_OF)
    records += [
        bar("GAP", s, 30.0 + i) for i, s in enumerate(UP_TO_AS_OF) if not -120 <= i - n < -80
    ]
    records += [bar("MID", s, 40.0 + i) for i, s in enumerate(UP_TO_AS_OF[-230:])]  # no 252 high
    records += list(extra)
    seed(repository, records)
    report, artifacts = run_watchlist_workflow(
        repository=repository,
        database_path=tmp_path / "analytics.duckdb",
        report_root=tmp_path / "reports",
        futu_config=config(),
        leaders=leaders,
        as_of=as_of,
        context_prices_status="DEGRADED",
        run_id=uuid4(),
        generated_at_utc=datetime(2026, 7, 1, 12, tzinfo=UTC),
    )
    rows = {(r["group"], r["futu_code"]): r for r in report["rows"]}
    return report, artifacts, rows


def test_changes_ma_states_and_high_distance(tmp_path):
    report, artifacts, rows = build(tmp_path)
    row = rows[("daily", "AAA")]
    n = len(UP_TO_AS_OF)
    last = 100 + n - 1
    assert row["close"] == last and row["last_session"] == "2026-06-30"
    assert row["change_1d"] == pytest.approx((last / (last - 1) - 1) * 100, abs=1e-3)
    assert row["change_5d"] == pytest.approx((last / (last - 5) - 1) * 100, abs=1e-3)
    assert row["change_20d"] == pytest.approx((last / (last - 20) - 1) * 100, abs=1e-3)
    assert row["ma50_state"] == "above" and row["ma200_state"] == "above"
    assert row["dist_high_252_pct"] == 0.0  # rising series: the close is the 252-session high
    assert row["data_status"] == "ok" and row["lag_sessions"] == 0
    assert row["rotation_leader"] is True and len(row["spark"]) == 60
    assert row["spark"][-1] == last and row["approximate"] is False
    meta = report["metadata"]
    assert meta["as_of_session"] == "2026-06-30" and meta["context_prices_status"] == "DEGRADED"
    assert meta["data_cutoff_utc"] == CLOCK.available_at_utc(AS_OF).isoformat()
    assert artifacts.json_path.name == "watchlist.json"
    assert json.loads(artifacts.json_path.read_text())["counts"] == report["counts"]


def test_stale_leader_reviews_reach_the_report_metadata(tmp_path):
    old = RotationLeadersConfig.model_validate(
        {"version": "t", "leaders": {"technology": [{"symbol": s, "review_date": "2026-01-02"}
                                                    for s in ("AAA", "X1", "X2")]}}
    )  # fmt: skip
    report, _, _ = build(tmp_path, leaders=old)
    assert len(report["metadata"]["leader_review_warnings"]) == 3
    assert build(tmp_path / "fresh")[0]["metadata"]["leader_review_warnings"] == []


def test_bars_not_yet_available_are_ignored(tmp_path):
    late = bar("AAA", AS_OF, 999.0, available=datetime(2026, 7, 5, tzinfo=UTC))
    _, _, rows = build(tmp_path)
    _, _, late_rows = build(tmp_path / "late", extra=[late])
    assert late_rows[("daily", "AAA")] == rows[("daily", "AAA")]


def test_future_bars_do_not_change_the_row(tmp_path):
    future = [bar("AAA", s, 5_000.0) for s in SESSIONS if s > AS_OF]
    _, _, rows = build(tmp_path)
    _, _, shuffled = build(tmp_path / "future", extra=future)
    assert shuffled[("daily", "AAA")] == rows[("daily", "AAA")]


def test_status_variants(tmp_path):
    _, _, rows = build(tmp_path)
    assert rows[("rest", "NONE")]["data_status"] == "no_mapping"
    assert rows[("rest", "GONE")]["data_status"] == "no_data"
    short = rows[("rest", "SHORT")]
    assert short["data_status"] == "insufficient_history"
    assert short["ma200_state"] is None and short["dist_high_252_pct"] is None
    assert short["ma50_state"] is not None and short["close"] is not None
    old = rows[("daily", "OLD")]
    assert old["data_status"] == "stale" and old["lag_sessions"] == 5
    assert old["last_session"] == UP_TO_AS_OF[-6].isoformat()


def test_yield_change_is_in_basis_points_and_non_us_is_approximate(tmp_path):
    _, _, rows = build(tmp_path)
    y = rows[("rest", "Y10")]
    assert y["change_unit"] == "bp" and y["change_1d"] == pytest.approx(5.0, abs=1e-3)
    assert rows[("rest", "HK")]["approximate"] is True
    assert rows[("rest", "HK")]["data_status"] == "no_data"


def test_window_spanning_a_session_gap_is_insufficient_history(tmp_path):
    _, _, rows = build(tmp_path)
    gap = rows[("rest", "GAP")]  # 40 sessions missing inside the last 200
    assert gap["data_status"] == "insufficient_history" and gap["lag_sessions"] == 0
    assert gap["ma200_state"] is None and gap["dist_high_252_pct"] is None
    assert gap["ma50_state"] is not None  # the 50-row window is contiguous


def test_ok_requires_the_252_session_high(tmp_path):
    _, _, rows = build(tmp_path)
    mid = rows[("rest", "MID")]
    assert mid["ma200_state"] is not None and mid["dist_high_252_pct"] is None
    assert mid["data_status"] == "insufficient_history"


def test_yield_has_no_percent_distance_to_high(tmp_path):
    extra = [bar("^TNX", s, 4.0) for s in UP_TO_AS_OF[:-60]]
    _, _, rows = build(tmp_path, extra=extra)
    y = rows[("rest", "Y10")]
    assert y["data_status"] == "ok" and y["dist_high_252_pct"] is None


def holed(symbol, start, stop):
    """Daily bars up to AS_OF, minus the sessions at offsets [start, stop) from the end."""
    n = len(UP_TO_AS_OF)
    return [
        bar(symbol, s, 30.0 + i) for i, s in enumerate(UP_TO_AS_OF) if not start <= i - n < stop
    ]


def test_non_us_holidays_are_tolerated_but_long_gaps_are_not(tmp_path):
    extra = holed("1111.T", -120, -100) + holed("2222.T", -120, -80)
    _, _, rows = build(tmp_path, extra=extra)
    assert rows[("rest", "JP20")]["data_status"] == "ok"
    assert rows[("rest", "JP40")]["data_status"] == "insufficient_history"


def test_every_window_checks_its_own_gap(tmp_path):
    extra = holed("DAY", -2, -1) + holed("FIVE", -30, -25)
    _, _, rows = build(tmp_path, extra=extra)
    day = rows[("rest", "DAY")]
    assert day["change_1d"] is None and day["change_5d"] is None
    assert day["ma50_state"] is not None and day["data_status"] == "ok"
    five = rows[("rest", "FIVE")]
    assert five["ma50_state"] is None and five["ma200_state"] is not None
    assert five["change_20d"] is not None and five["data_status"] == "insufficient_history"


def test_non_us_holidays_are_not_stale_until_lag_exceeds_six(tmp_path):
    extra = [bar("5555.T", s, 10.0) for s in UP_TO_AS_OF[:-5]]
    extra += [bar("7777.T", s, 10.0) for s in UP_TO_AS_OF[:-7]]
    _, _, rows = build(tmp_path, extra=extra)
    five, seven = rows[("rest", "LAG5")], rows[("rest", "LAG7")]
    assert five["data_status"] != "stale" and five["lag_sessions"] == 5
    assert seven["data_status"] == "stale" and seven["lag_sessions"] == 7


def test_non_us_short_windows_tolerate_a_holiday_week(tmp_path):
    _, _, rows = build(tmp_path, extra=holed("3333.T", -7, -2))
    week = rows[("rest", "WEEK")]
    assert week["change_1d"] is not None and week["change_5d"] is not None
    assert week["change_20d"] is not None and week["ma50_state"] is not None


def break_row(closes, *, kind="equity", opens=None, sessions=None):
    """Row for one member whose daily closes (and opens, default = close) end at AS_OF."""
    sessions = sessions or UP_TO_AS_OF[-len(closes) :]
    records = []
    for session, close, opened in zip(sessions, closes, opens or closes, strict=True):
        record = bar("BRK", session, close).model_dump()
        record.update(open=opened, high=max(opened, close) + 1, low=min(opened, close) - 0.5)
        records.append(record)
    futu = FutuWatchlistConfig.model_validate(
        {
            "version": "t",
            "source_file": "x",
            "source_sha256": "0" * 64,
            "exported_on": "2026-12-22",
            "groups": [{"key": "g", "name": "g", "members": [member("BRK", "BRK", kind)]}],
        }
    )
    return build_watchlist_rows(pd.DataFrame(records), futu, frozenset(), as_of=AS_OF)[0]


SPLIT = [400.0] * 290 + [100.0] * 10  # 4:1 split basis seam, no split record


@pytest.mark.parametrize("closes", [SPLIT, [100.0] * 290 + [400.0] * 10])
def test_split_basis_break_is_flagged_and_counted(tmp_path, closes):
    sessions = UP_TO_AS_OF[-len(closes) :]
    step = next(i for i in range(1, len(closes)) if closes[i] != closes[i - 1])
    extra = [bar("GONE", s, c) for s, c in zip(sessions, closes, strict=True)]
    report, _, rows = build(tmp_path, extra=extra)
    row = rows[("rest", "GONE")]
    assert row["data_status"] == "price_break"
    assert row["price_break_session"] == sessions[step].isoformat()
    assert row["close"] == closes[-1] and row["ma200_state"] is not None
    assert row["dist_high_252_pct"] is not None
    assert report["counts"]["price_break"] == 1
    assert rows[("daily", "AAA")]["price_break_session"] is None
    assert rows[("rest", "NONE")]["price_break_session"] is None


def test_two_bad_days_report_the_recovery_session():
    row = break_row([100.0] * 280 + [30.0] * 2 + [100.0] * 18)
    assert row["price_break_session"] == UP_TO_AS_OF[-18].isoformat()


def test_real_moves_below_the_ratio_are_ok():
    assert break_row([100.0] * 290 + [150.0] * 10)["data_status"] == "ok"
    closes = [100.0] * 299 + [50.0]  # opens normally, halves during the day
    assert break_row(closes, opens=[100.0] * 300)["data_status"] == "ok"


@pytest.mark.parametrize("kind", ["leveraged", "index", "yield"])
def test_volatile_kinds_are_not_checked(kind):
    assert break_row(SPLIT, kind=kind)["price_break_session"] is None


def test_etf_is_checked():
    assert break_row(SPLIT, kind="etf")["data_status"] == "price_break"


def test_stale_wins_over_price_break(tmp_path):
    sessions = UP_TO_AS_OF[:-5][-300:]
    row = break_row(SPLIT, sessions=sessions)
    assert row["data_status"] == "stale"
    assert row["price_break_session"] == sessions[290].isoformat()
    report, _, _ = build(
        tmp_path, extra=[bar("GONE", s, c) for s, c in zip(sessions, SPLIT, strict=True)]
    )
    assert report["counts"]["price_break"] == 1


def test_price_break_outranks_insufficient_history():
    assert break_row([400.0] * 90 + [100.0] * 10)["data_status"] == "price_break"


@pytest.mark.parametrize(("after", "hit"), [(252, False), (251, True)])
def test_break_window_is_the_last_252_rows(after, hit):
    """`after` = rows from the first post-break bar through the last one."""
    row = break_row([400.0] * (300 - after) + [100.0] * after)
    assert (row["price_break_session"] is not None) is hit


def test_revision_counts_only_once_available(tmp_path):
    sessions = UP_TO_AS_OF[-300:]
    next_session = SESSIONS[len(UP_TO_AS_OF)]
    extra = [bar("GONE", s, c) for s, c in zip(sessions, SPLIT, strict=True)]
    extra += [
        bar("GONE", s, 100.0, available=CLOCK.available_at_utc(next_session))
        for s in sessions[:290]
    ]
    before = build(tmp_path / "before", extra=extra)[2][("rest", "GONE")]
    assert before["data_status"] == "price_break"
    after = build(tmp_path / "after", extra=extra, as_of=next_session)[2][("rest", "GONE")]
    assert after["price_break_session"] is None


def test_threshold_sits_between_a_two_for_one_split_and_real_gaps():
    split = break_row([199.0] * 290 + [100.0] * 10)
    assert split["data_status"] == "price_break"
    real = break_row([170.0] * 290 + [100.0] * 10)
    assert real["data_status"] == "ok"
