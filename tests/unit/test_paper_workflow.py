import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest
from test_journal_positions import CLOCK, STRATEGY, seed_bars

from quant_system.decision.journal import reconstruct_open_positions
from quant_system.decision.paper import run_paper_advance_workflow, run_paper_update_workflow
from quant_system.operations.weekly import build_weekly_review
from quant_system.settings import Settings
from quant_system.storage.sqlite import OperationsRegistry

MON, TUE, WED = date(2026, 7, 6), date(2026, 7, 7), date(2026, 7, 8)
BREAK = {"open": 95.0, "high": 96.0, "low": 85.0, "close": 88.0}


def buy(tmp_path, *, recorded=None):
    opened = CLOCK.session_open_utc(MON)
    with OperationsRegistry(tmp_path / "db/operations.sqlite") as store:
        store.record_paper_fill(
            symbol="NVDA",
            side="BUY",
            quantity=1,
            price=100.0,
            fill_time_utc=opened,
            created_at_utc=recorded or opened,
            stop_price=90.0,
            target_price=115.0,
        )


def advance(tmp_path, repo, as_of, generated=None):
    report, _ = run_paper_advance_workflow(
        repository=repo,
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=tmp_path / "db/operations.sqlite",
        report_root=tmp_path / "reports/daily",
        as_of=as_of,
        config=STRATEGY,
        generated_at_utc=generated or CLOCK.available_at_utc(as_of),
    )
    return report["rows"]


def fills(tmp_path):
    with OperationsRegistry(tmp_path / "db/operations.sqlite") as store:
        return store.paper_fills()


def test_advance_sells_on_the_missed_stop_day_once(tmp_path):
    repo = seed_bars(tmp_path, {("NVDA", TUE): BREAK})
    buy(tmp_path)

    (row,) = advance(tmp_path, repo, WED)
    advance(tmp_path, repo, WED)

    (sell,) = [fill for fill in fills(tmp_path) if fill["side"] == "SELL"]
    assert row["paper_action"] == "SELL" and row["as_of"] == TUE.isoformat()
    assert sell["fill_time_utc"] == CLOCK.session_close_utc(TUE).isoformat()
    assert sell["price"] == pytest.approx(90.0 * 0.999)
    assert sell["created_at_utc"] == CLOCK.available_at_utc(WED).isoformat()
    entered = CLOCK.session_open_utc(MON).isoformat()
    assert sell["fill_id"] == str(uuid5(NAMESPACE_URL, f"paper:NVDA:{entered}:exit:{TUE}"))


def test_advance_before_last_fill_skips_and_keeps_the_ledger(tmp_path):
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 2)): BREAK})
    buy(tmp_path)

    (row,) = advance(tmp_path, repo, date(2026, 7, 2))

    assert (row["paper_action"], row["primary_reason"]) == ("SKIP", "as_of_before_last_fill")
    assert len(reconstruct_open_positions(fills(tmp_path))) == 1


@pytest.mark.parametrize("recorded_after_split", [False, True])
def test_advance_does_not_sell_across_a_split(tmp_path, recorded_after_split):
    repo = seed_bars(tmp_path, {("NVDA", TUE): BREAK}, splits={("NVDA", WED): 2.0})
    later = datetime(2026, 7, 10, tzinfo=UTC) if recorded_after_split else None
    buy(tmp_path, recorded=later)

    (row,) = advance(tmp_path, repo, date(2026, 7, 9))

    assert row["recommended_action"] == "REVIEW_MISSING_PLAN"
    assert row["primary_reason"] == f"split_since_recorded:{WED}"
    assert row["paper_action"] == "HOLD" and len(fills(tmp_path)) == 1


def update(tmp_path, repo, signals, **kwargs):
    premarket = tmp_path / "premarket.json"
    candidate = {
        "symbol": "NVDA",
        "signal_close": 100.0,
        "stop_price": 90.0,
        "target_price": 115.0,
        "recommended_action": "PREPARE_MANUAL_CONDITIONAL_ORDER",
    }
    premarket.write_text(
        json.dumps(
            {
                "metadata": {"earliest_order_session": WED.isoformat()},
                "candidates": [candidate | {"signal_id": signal} for signal in signals],
            }
        )
    )
    report, _ = run_paper_update_workflow(
        premarket_report_path=premarket,
        repository=repo,
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=tmp_path / "db/operations.sqlite",
        report_root=tmp_path / "reports/daily",
        config=STRATEGY,
        generated_at_utc=CLOCK.available_at_utc(WED),
        **kwargs,
    )
    return report["rows"]


def test_update_keeps_one_open_paper_position_per_symbol(tmp_path):
    repo = seed_bars(tmp_path)

    first, second = update(tmp_path, repo, ["a", "b"])
    (third,) = update(tmp_path, repo, ["c"])

    assert first["paper_action"] == "BUY"
    for row in (second, third):
        assert (row["paper_action"], row["reason"]) == ("SKIP", "paper_position_already_open")
    (only,) = fills(tmp_path)
    assert only["created_at_utc"] == CLOCK.available_at_utc(WED).isoformat()


def test_update_commission_covers_every_share(tmp_path):
    (row,) = update(tmp_path, seed_bars(tmp_path), ["a"], quantity=100)

    (fill,) = fills(tmp_path)
    assert row["commission"] == pytest.approx(100 * row["fill_price"] * 2 / 10_000)
    assert fill["commission"] == row["commission"]


def test_exit_recorded_next_week_shows_in_next_weekly_review(tmp_path):
    friday, monday = date(2026, 7, 10), date(2026, 7, 13)
    repo = seed_bars(tmp_path, {("NVDA", friday): BREAK})
    buy(tmp_path)
    advance(tmp_path, repo, monday)

    result = build_weekly_review(
        Settings(_env_file=None, data_dir=tmp_path),
        session=date(2026, 7, 17),
        cutoff=datetime(2026, 7, 17, 21, tzinfo=UTC),
    )

    report = json.loads(Path(result["report_path"]).read_text())
    assert (report["paper"]["sell_count"], report["paper"]["buy_count"]) == (1, 0)


def test_advance_sells_after_an_unchecked_day_and_says_so(tmp_path):
    bars = {("NVDA", TUE): {"quality_flags": ("quality_blocked",)}, ("NVDA", WED): {"high": 116.0}}
    repo = seed_bars(tmp_path, bars)
    buy(tmp_path)

    (row,) = advance(tmp_path, repo, date(2026, 7, 9))

    (sell,) = [fill for fill in fills(tmp_path) if fill["side"] == "SELL"]
    assert row["paper_action"] == "SELL" and row["unchecked_sessions"] == [TUE.isoformat()]
    assert sell["notes"] == f"paper_exit:EXIT_TARGET;unchecked={TUE}"


def test_saturday_exit_counts_in_the_next_weekly_review(tmp_path):
    friday = date(2026, 7, 10)
    repo = seed_bars(tmp_path, {("NVDA", friday): BREAK})
    buy(tmp_path)
    advance(tmp_path, repo, friday, generated=datetime(2026, 7, 11, 15, tzinfo=UTC))

    result = build_weekly_review(
        Settings(_env_file=None, data_dir=tmp_path),
        session=date(2026, 7, 17),
        cutoff=datetime(2026, 7, 17, 21, tzinfo=UTC),
    )

    report = json.loads(Path(result["report_path"]).read_text())
    assert (report["paper"]["sell_count"], report["paper"]["buy_count"]) == (1, 0)
