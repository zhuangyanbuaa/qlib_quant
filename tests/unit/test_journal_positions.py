from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from quant_system.decision.journal import (
    OpenPosition,
    realized_sales,
    reconstruct_open_positions,
)
from quant_system.decision.positions import evaluate_position, run_position_check_workflow
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.config import load_buy_the_dip_config

CLOCK = NyseSessionClock()
STRATEGY = load_buy_the_dip_config(Path("configs/strategy/buy_the_dip.yaml"))


def seed_bars(tmp_path, overrides=None, *, splits=None, start="2026-04-01"):
    """Flat 100 bars for NVDA and the critical symbols, with per (symbol, day) overrides."""
    records, run_id = [], uuid4()
    # Too short for MA200, so the regime reads RED and a quiet position says DEFENSIVE_ROTATION.
    for session in CLOCK.calendar.sessions_in_range(start, "2026-07-31"):
        day = session.date()
        for symbol in ("SPY", "QQQ", "SOXX", "NVDA"):
            prices = {"open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0}
            prices |= (overrides or {}).get((symbol, day), {})
            records.append(
                DailyPrice(
                    symbol=symbol,
                    session_date_ny=day,
                    timestamp_utc=CLOCK.session_close_utc(day),
                    volume=1_000_000,
                    adjusted=True,
                    split_factor=(splits or {}).get((symbol, day), 1.0),
                    source="fixture",
                    source_version="1",
                    available_at_utc=CLOCK.available_at_utc(day),
                    fetched_at_utc=CLOCK.available_at_utc(day),
                    ingestion_run_id=run_id,
                    **prices,
                )
            )
    repository = ParquetRepository(tmp_path / "data")
    repository.write_daily_prices(records, run_id=run_id)
    return repository


def test_operations_registry_records_manual_fill_and_reconstructs_position(tmp_path) -> None:
    database_path = tmp_path / "operations.sqlite"
    with OperationsRegistry(database_path) as registry:
        registry.record_manual_fill(
            symbol="nvda",
            side="BUY",
            quantity=10,
            price=100.0,
            commission=1.0,
            fill_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
            stop_price=90.0,
            target_price=115.0,
        )
        fills = registry.manual_fills()

    positions = reconstruct_open_positions(fills)

    assert len(positions) == 1
    assert positions[0].symbol == "NVDA"
    assert positions[0].quantity == 10
    assert positions[0].average_entry_price == 100.0
    assert positions[0].stop_price == 90.0
    assert positions[0].target_price == 115.0


def test_operations_registry_keeps_paper_fills_separate_from_manual_fills(tmp_path) -> None:
    database_path = tmp_path / "operations.sqlite"
    with OperationsRegistry(database_path) as registry:
        registry.record_paper_fill(
            symbol="NVDA",
            side="BUY",
            quantity=1,
            price=100.0,
            commission=0.1,
            fill_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
            signal_id="sig-1",
            stop_price=90.0,
            target_price=115.0,
        )

        assert registry.manual_fills() == []
        assert len(registry.paper_fills()) == 1


def test_reconstruct_open_positions_reduces_cost_basis_after_partial_sell() -> None:
    fills = [
        {
            "symbol": "NVDA",
            "side": "BUY",
            "quantity": 10,
            "price": 100.0,
            "commission": 1.0,
            "fill_time_utc": "2026-07-27T13:30:00+00:00",
            "created_at_utc": "2026-07-27T13:31:00+00:00",
            "signal_id": None,
            "stop_price": 90.0,
            "target_price": 115.0,
        },
        {
            "symbol": "NVDA",
            "side": "SELL",
            "quantity": 4,
            "price": 110.0,
            "commission": 1.0,
            "fill_time_utc": "2026-07-28T13:30:00+00:00",
            "created_at_utc": "2026-07-28T13:31:00+00:00",
            "signal_id": None,
            "stop_price": None,
            "target_price": None,
        },
    ]

    positions = reconstruct_open_positions(fills)

    assert len(positions) == 1
    assert positions[0].quantity == 6
    assert positions[0].cost_basis == 600.0
    assert positions[0].average_entry_price == 100.0


def test_reconstruct_open_positions_rejects_oversell() -> None:
    fills = [
        {
            "symbol": "NVDA",
            "side": "SELL",
            "quantity": 1,
            "price": 100.0,
            "commission": 0.0,
            "fill_time_utc": "2026-07-27T13:30:00+00:00",
            "created_at_utc": "2026-07-27T13:31:00+00:00",
            "signal_id": None,
            "stop_price": None,
            "target_price": None,
        }
    ]

    with pytest.raises(ValueError, match="SELL quantity exceeds"):
        reconstruct_open_positions(fills)


def test_position_check_uses_worse_open_when_stop_is_gapped_through() -> None:
    config = load_buy_the_dip_config(Path("configs/strategy/buy_the_dip.yaml"))
    position = OpenPosition(
        symbol="NVDA",
        quantity=10,
        average_entry_price=100.0,
        cost_basis=1_000.0,
        entry_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
        last_fill_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
        buy_commission=1.0,
        realized_sell_commission=0.0,
        stop_price=90.0,
        target_price=115.0,
    )

    row = evaluate_position(
        position,
        bar={"open": 85.0, "high": 88.0, "low": 80.0, "close": 86.0},
        feature_row=None,
        market_regime="GREEN",
        as_of=date(2026, 7, 28),
        config=config,
    )

    assert row["recommended_action"] == "EXIT_STOP"
    assert row["primary_reason"] == "stop_touched_daily_bar"
    assert row["estimated_exit_price"] == 84.915


def test_position_check_flags_red_regime_as_defensive_rotation() -> None:
    config = load_buy_the_dip_config(Path("configs/strategy/buy_the_dip.yaml"))
    position = OpenPosition(
        symbol="NVDA",
        quantity=10,
        average_entry_price=100.0,
        cost_basis=1_000.0,
        entry_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
        last_fill_time_utc=datetime(2026, 7, 27, 13, 30, tzinfo=UTC),
        buy_commission=1.0,
        realized_sell_commission=0.0,
        stop_price=90.0,
        target_price=115.0,
    )

    row = evaluate_position(
        position,
        bar={"open": 100.0, "high": 104.0, "low": 96.0, "close": 101.0},
        feature_row=None,
        market_regime="RED",
        as_of=date(2026, 7, 28),
        config=config,
    )

    assert row["recommended_action"] == "DEFENSIVE_ROTATION"
    assert row["primary_reason"] == "benchmark_regime_red"


def _fill(side, quantity, day, *, price=100.0, recorded=None, stop=None, target=None, signal=None):
    filled = f"2026-{day}T13:30:00+00:00"
    return {
        "symbol": "NVDA",
        "side": side,
        "quantity": quantity,
        "price": price,
        "commission": 0.0,
        "fill_time_utc": filled,
        "created_at_utc": f"2026-{recorded}T13:31:00+00:00" if recorded else filled,
        "signal_id": signal,
        "stop_price": stop,
        "target_price": target,
    }


def test_reentry_after_flat_drops_old_plan_and_add_on_keeps_it() -> None:
    old = _fill("BUY", 10, "07-01", stop=90.0, target=115.0, signal="old")
    flat = _fill("SELL", 10, "07-02")

    (fresh,) = reconstruct_open_positions([old, flat, _fill("BUY", 5, "07-06")])
    assert (fresh.signal_id, fresh.stop_price, fresh.target_price) == (None, None, None)

    new = _fill("BUY", 5, "07-06", stop=80.0, target=130.0, signal="new")
    (planned,) = reconstruct_open_positions([old, flat, new])
    assert (planned.signal_id, planned.stop_price, planned.target_price) == ("new", 80.0, 130.0)

    (added,) = reconstruct_open_positions([old, _fill("BUY", 5, "07-06")])
    assert (added.signal_id, added.stop_price, added.target_price) == ("old", 90.0, 115.0)


@pytest.mark.parametrize(
    ("entry", "close", "as_of", "regime", "action", "reason"),
    [
        # 15:55 NY buy, the morning low broke the stop before the position existed.
        ((19, 55), 101.0, 27, "GREEN", "HOLD", "stop_touched_on_entry_day_unverified"),
        ((19, 55), 89.0, 27, "GREEN", "EXIT_STOP", "stop_touched_daily_bar"),
        ((19, 55), 101.0, 27, "RED", "DEFENSIVE_ROTATION", "benchmark_regime_red"),
        ((13, 30), 101.0, 27, "GREEN", "EXIT_STOP", "stop_touched_daily_bar"),
        ((19, 55), 101.0, 28, "GREEN", "EXIT_STOP", "stop_touched_daily_bar"),
    ],
)
def test_intraday_entry_day_is_judged_on_the_close(
    entry, close, as_of, regime, action, reason
) -> None:
    entered = datetime(2026, 7, 27, *entry, tzinfo=UTC)
    position = OpenPosition(
        symbol="NVDA",
        quantity=10,
        average_entry_price=100.0,
        cost_basis=1_000.0,
        entry_time_utc=entered,
        last_fill_time_utc=entered,
        buy_commission=0.0,
        realized_sell_commission=0.0,
        stop_price=90.0,
        target_price=115.0,
    )

    row = evaluate_position(
        position,
        bar={"open": 100.0, "high": 104.0, "low": 80.0, "close": close},
        feature_row=None,
        market_regime=regime,
        as_of=date(2026, 7, as_of),
        config=load_buy_the_dip_config(Path("configs/strategy/buy_the_dip.yaml")),
    )

    assert (row["recommended_action"], row["primary_reason"]) == (action, reason)


def _low(low, **extra):
    return {"low": low, "close": 99.0} | extra


def _real(side, quantity, day, *, recorded=None, stop=90.0, target=115.0, month=7):
    filled = CLOCK.session_open_utc(date(2026, month, day))
    return {
        "symbol": "NVDA",
        "side": side,
        "quantity": quantity,
        "price": 100.0,
        "fill_time_utc": filled,
        "created_at_utc": recorded or filled,
        "stop_price": stop if side == "BUY" else None,
        "target_price": target if side == "BUY" else None,
        "strategy": "buy_the_dip",
    }


def _check(tmp_path, repository, fills, as_of):
    database = tmp_path / "ops.sqlite"
    with OperationsRegistry(database) as registry:
        for fill in fills:
            registry.record_manual_fill(**fill)
    report, _ = run_position_check_workflow(
        repository=repository,
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=database,
        report_root=tmp_path / "reports",
        as_of=date(2026, 7, as_of),
        config=STRATEGY,
    )
    (row,) = report["positions"]
    return row


@pytest.mark.parametrize(
    ("bars", "plan", "as_of", "missed"),
    [
        ({7: _low(85.0)}, {}, 8, 7),
        ({15: _low(85.0)}, {}, 16, 15),  # past the holding period
        ({7: {"high": 116.0}, 8: _low(85.0)}, {}, 9, 8),
        ({7: _low(85.0)}, {"target": None}, 8, 7),
    ],
)
def test_position_check_reports_a_missed_stop(tmp_path, bars, plan, as_of, missed) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, day)): bar for day, bar in bars.items()})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6, **plan)], as_of)

    assert row["recommended_action"] == "EXIT_STOP"
    assert row["primary_reason"] == f"missed_stop:2026-07-{missed:02d}"
    assert row["estimated_exit_price"] == pytest.approx(row["current_close"] * 0.999)
    assert row["current_close"] == 100.0 and row["unchecked_sessions"] == []


@pytest.mark.parametrize(
    ("bars", "plan"),
    [({}, {}), ({7: {"high": 116.0}}, {}), ({7: _low(50.0)}, {"stop": None})],
)
def test_position_check_ignores_targets_and_unplanned_stops(tmp_path, bars, plan) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, day)): bar for day, bar in bars.items()})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6, **plan)], 8)

    assert (row["recommended_action"], row["unchecked_sessions"]) == ("DEFENSIVE_ROTATION", [])


def test_new_fill_settles_an_earlier_missed_stop(tmp_path) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 7)): _low(85.0)})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6), _real("BUY", 1, 8)], 9)

    assert row["recommended_action"] == "DEFENSIVE_ROTATION"


def test_stop_broken_at_the_close_after_a_sale_at_the_open(tmp_path) -> None:
    broken = {"low": 85.0, "close": 88.0, "open": 100.0}
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 7)): broken})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6), _real("SELL", 5, 7)], 8)

    assert row["primary_reason"] == "missed_stop:2026-07-07"


def test_position_check_lists_sessions_it_could_not_check(tmp_path) -> None:
    bad = {"quality_flags": ("quality_blocked",)}
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 8)): bad})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6)], 9)

    assert row["recommended_action"] == "DEFENSIVE_ROTATION"
    assert row["unchecked_sessions"] == ["2026-07-08"]


def test_backfilled_buy_is_not_judged_on_earlier_bars(tmp_path) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 6, 10)): _low(80.0)})
    recorded = datetime(2026, 7, 8, 21, tzinfo=UTC)

    row = _check(tmp_path, repo, [_real("BUY", 10, 4, month=5, recorded=recorded)], 10)

    assert not row["primary_reason"].startswith("missed_stop")
    assert row["unchecked_sessions"] == []


def test_backfilled_add_on_with_higher_stop_is_not_judged_on_earlier_bars(tmp_path) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 7)): _low(93.0)})
    later = datetime(2026, 7, 9, 21, tzinfo=UTC)
    fills = [_real("BUY", 10, 6), _real("BUY", 5, 6, stop=95.0, recorded=later)]

    row = _check(tmp_path, repo, fills, 10)

    assert not row["primary_reason"].startswith("missed_stop")


def test_missed_stop_is_reported_when_today_has_no_usable_bar(tmp_path) -> None:
    bars = {("NVDA", date(2026, 7, 7)): _low(85.0)}
    bars[("NVDA", date(2026, 7, 9))] = {"quality_flags": ("quality_blocked",)}

    row = _check(tmp_path, seed_bars(tmp_path, bars), [_real("BUY", 10, 6)], 9)

    assert (row["recommended_action"], row["primary_reason"]) == (
        "EXIT_STOP",
        "missed_stop:2026-07-07",
    )
    assert row["estimated_exit_price"] is None


def test_missed_stop_is_found_for_a_stop_only_holding_without_atr(tmp_path) -> None:
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 7)): _low(85.0)}, start="2026-07-01")

    row = _check(tmp_path, repo, [_real("BUY", 10, 6, target=None)], 8)

    assert row["target_price"] is None
    assert row["primary_reason"] == "missed_stop:2026-07-07"


def test_position_report_names_unchecked_sessions_next_to_the_reason(tmp_path) -> None:
    blocked = {"quality_flags": ("quality_blocked",)}
    repo = seed_bars(tmp_path, {("NVDA", date(2026, 7, 8)): blocked})

    row = _check(tmp_path, repo, [_real("BUY", 10, 6)], 9)

    cell = f"| {row['primary_reason']} (unchecked: 2026-07-08) |"
    for name in ("positions.md", "positions.html"):
        (path,) = (tmp_path / "reports").glob(f"*/*/{name}")
        assert "(unchecked: 2026-07-08)" in path.read_text()
    (markdown,) = (tmp_path / "reports").glob("*/*/positions.md")
    assert cell in markdown.read_text()


def test_realized_sales_use_average_cost_and_mark_core() -> None:
    def fill(side, quantity, price, day, symbol="NVDA", strategy=None):
        when = f"2026-07-{day:02d}T14:00:00+00:00"
        return {
            "symbol": symbol, "side": side, "quantity": quantity, "price": price,
            "commission": 1.0, "fill_time_utc": when, "created_at_utc": when,
            "strategy": strategy,
        }  # fmt: skip

    sales = realized_sales(
        [
            fill("BUY", 10, 100.0, 1),
            fill("SELL", 5, 110.0, 2),
            fill("BUY", 5, 130.0, 3),  # average 115
            fill("SELL", 10, 105.0, 6),
            fill("BUY", 1, 500.0, 1, "QQQ", "core"),
            fill("SELL", 1, 400.0, 7, "QQQ"),
            fill("BUY", 100, 800.0, 1, "AAA"),
            fill("SELL", 100, 800.0, 8, "AAA"),  # a split re-entered: sold at cost
        ]
    )

    assert [(s.symbol, s.quantity, s.core) for s in sales] == [
        ("NVDA", 5, False),
        ("NVDA", 10, False),
        ("QQQ", 1, True),
        ("AAA", 100, False),
    ]
    assert [s.pnl for s in sales] == pytest.approx([50.0, -100.0, -100.0, 0.0])
