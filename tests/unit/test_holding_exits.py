"""Position check routes: trail, leveraged, Buy-the-Dip and cash holdings."""

from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from test_journal_positions import CLOCK, STRATEGY

from quant_system.decision.holding_exits import fill_session, trail_check
from quant_system.decision.journal import reconstruct_open_positions
from quant_system.decision.positions import run_position_check_workflow
from quant_system.domain.models import DailyPrice
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.config import load_ratchet_trend_pullback_config

SYMBOLS = ("SPY", "QQQ", "SOXX", "NVDA", "MSFT", "TQQQ", "SOXL", "SGOV")
BAD = {"quality_flags": ("quality_blocked",)}


def bars(tmp_path, overrides=None, *, splits=None, missing=()):
    """Flat 100 bars (ATR14 = 4, so the trail sits at 88) with per (symbol, July day) changes."""
    records, run_id = [], uuid4()
    for session in CLOCK.calendar.sessions_in_range("2026-04-01", "2026-07-31"):
        day = session.date()
        for symbol in SYMBOLS:
            key = (symbol, day.day) if day.month == 7 else None
            if key in missing:
                continue
            prices = {"open": 100.0, "high": 102.0, "low": 98.0, "close": 100.0}
            prices |= (overrides or {}).get(key, {})
            records.append(
                DailyPrice(
                    symbol=symbol,
                    session_date_ny=day,
                    timestamp_utc=CLOCK.session_close_utc(day),
                    volume=1_000_000,
                    adjusted=True,
                    split_factor=(splits or {}).get(key, 1.0),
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


def buy(symbol="NVDA", day=6, *, stop=90.0, strategy="manual", recorded=None, **extra):
    filled = extra.pop("filled", None) or CLOCK.session_open_utc(date(2026, 7, day))
    return {
        "symbol": symbol,
        "side": "BUY",
        "quantity": 10,
        "price": 100.0,
        "fill_time_utc": filled,
        "created_at_utc": recorded or filled,
        "stop_price": stop,
        "strategy": strategy,
    } | extra


def signal(tmp_path, *, day=2, stop=95.0, symbol="QQQ"):
    """Log one scan trigger on the underlying and return its id."""
    session = date(2026, 7, day)
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        log_id, _ = registry.append_signal_log(
            strategy="trend_pullback",
            symbol=symbol,
            signal_kind="entry",
            event_code="pivot",
            signal_session=session,
            available_at_utc=CLOCK.available_at_utc(session),
            data_cutoff_utc=CLOCK.available_at_utc(session),
            rule_version="test",
            payload={"S": stop},
        )
    return log_id


def check(tmp_path, repository, fills, as_of=9):
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        for fill in fills:
            registry.record_manual_fill(**fill)
    report, _ = run_position_check_workflow(
        repository=repository,
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=tmp_path / "ops.sqlite",
        report_root=tmp_path / "reports",
        as_of=date(2026, 7, as_of),
        config=STRATEGY,
    )
    rows = {row["symbol"]: row for row in report["positions"]}
    return rows[fills[0]["symbol"]] if len(rows) == 1 else rows


def verdict(row):
    return row["recommended_action"], row["primary_reason"]


QUIET = ("HOLD", "exit_rules_not_triggered")


def low_close(value):
    return {"close": value, "low": value - 1}


@pytest.mark.parametrize(
    "label",  # manual, unknown, trend_pullback as the journal derives them
    [{"strategy": None}, {"strategy": None, "signal_id": "x"}, {"strategy": "trend_pullback"}],
)
def test_trail_route_holds_past_five_sessions_and_reports_the_line(tmp_path, label) -> None:
    repo = bars(tmp_path, {("NVDA", 8): {"close": 104.0, "high": 105.0}})

    row = check(tmp_path, repo, [buy(**label)], as_of=17)

    assert verdict(row) == QUIET
    assert row["exit_rule"] == "trail" and row["max_sessions"] == 60
    assert row["sessions_held"] == 10 and row["target_price"] is None
    assert row["stop_line"] == row["stop_price"] > 90
    assert row["stop_distance_pct"] == pytest.approx(100 - row["stop_line"], abs=1e-3)


def test_close_below_the_trail_is_exit_trail_and_counts_as_action(tmp_path) -> None:
    repo = bars(tmp_path, {("NVDA", 9): low_close(87.0)})

    row = check(tmp_path, repo, [buy(stop=80.0)])

    assert verdict(row) == ("EXIT_TRAIL", "trail_broken:2026-07-09")
    assert row["estimated_exit_price"] < 87


def test_cash_etf_has_no_exit_check_and_buy_the_dip_keeps_its_rule(tmp_path) -> None:
    repo = bars(tmp_path, {("SGOV", 9): low_close(50.0)})
    fills = [buy("SGOV", stop=None), buy("NVDA", strategy="buy_the_dip", target_price=115.0)]

    rows = check(tmp_path, repo, fills, as_of=17)

    assert verdict(rows["SGOV"]) == ("HOLD", "cash_no_exit_check")
    assert verdict(rows["NVDA"]) == ("EXIT_TIME", "holding_period_reached")
    assert rows["NVDA"]["exit_rule"] == "buy_the_dip" and rows["NVDA"]["max_sessions"] == 5


def test_core_tagged_index_has_no_exit_rule_and_untagged_keeps_the_trail(tmp_path) -> None:
    repo = bars(tmp_path, {("QQQ", 9): low_close(50.0), ("SPY", 9): low_close(50.0)})
    rows = check(tmp_path, repo, [buy("QQQ", stop=None, strategy="core"), buy("SPY", stop=None)])
    assert verdict(rows["QQQ"]) == ("HOLD", "core_no_exit_check")
    assert rows["QQQ"]["exit_rule"] == "core" and rows["QQQ"]["stop_line"] is None
    assert verdict(rows["SPY"]) == ("REVIEW_MISSING_PLAN", "missing_stop")


@pytest.mark.parametrize("strategy", ["manual", "buy_the_dip"])
def test_leveraged_product_uses_the_underlying_whatever_the_label(tmp_path, strategy) -> None:
    log_id = signal(tmp_path)
    repo = bars(tmp_path, {("QQQ", 8): low_close(94.0), ("TQQQ", 8): low_close(10.0)})

    row = check(tmp_path, repo, [buy("TQQQ", strategy=strategy, signal_id=log_id)], as_of=8)

    assert verdict(row) == ("EXIT_STOP", "stop_broken:2026-07-08")
    assert (row["exit_rule"], row["stop_symbol"], row["stop_line"]) == ("leveraged", "QQQ", 95.0)
    assert row["stop_price"] is None and row["max_sessions"] == 5


def test_leveraged_product_ignores_its_own_chart_then_leaves_on_day_five(tmp_path) -> None:
    log_id = signal(tmp_path)
    repo = bars(tmp_path, {("TQQQ", 8): low_close(10.0)})
    fills = [buy("TQQQ", signal_id=log_id)]

    assert verdict(check(tmp_path, repo, fills, as_of=9)) == QUIET
    row = check(tmp_path, repo, fills, as_of=10)  # second run re-records, quantity only

    assert verdict(row) == ("EXIT_TIME", "max_sessions_reached:2026-07-10")


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        (9, ("REVIEW_MISSING_PLAN", "missing_signal_stop")),
        (10, ("EXIT_TIME", "max_sessions_reached:2026-07-10")),
    ],
)
def test_leveraged_without_a_signal_record(tmp_path, as_of, expected) -> None:
    row = check(tmp_path, bars(tmp_path), [buy("TQQQ", stop=None)], as_of=as_of)

    assert verdict(row) == expected
    assert ("缺止损记录" in row["notes"]) == (as_of == 10)


@pytest.mark.parametrize(
    ("symbol", "source", "reason"),
    [
        ("NVDA", "NVDA", "missing_price_bar"),
        ("SOXL", "SOXX", "missing_underlying_bar"),
        ("SOXL", "SOXL", "missing_price_bar"),
        ("TQQQ", "QQQ", "missing_price_bar"),  # a critical symbol blocks every price
    ],
)
@pytest.mark.parametrize("how", ["absent", "ineligible"])
def test_no_bar_today_is_never_a_hold(tmp_path, symbol, source, reason, how) -> None:
    log_id = signal(tmp_path, symbol="SOXX" if symbol == "SOXL" else "QQQ")
    if how == "absent":
        repo = bars(tmp_path, missing={(source, 9)})
    else:
        repo = bars(tmp_path, {(source, 9): BAD})

    row = check(tmp_path, repo, [buy(symbol, signal_id=log_id)])

    assert verdict(row) == ("REVIEW_MISSING_PLAN", reason)


def test_blocked_critical_price_blocks_the_trail_but_not_the_time_exit(tmp_path) -> None:
    repo = bars(tmp_path, {("SPY", 10): BAD})

    rows = check(tmp_path, repo, [buy("NVDA"), buy("TQQQ")], as_of=10)

    assert verdict(rows["NVDA"]) == ("REVIEW_MISSING_PLAN", "missing_price_bar")
    assert rows["NVDA"]["price_missing"] and rows["NVDA"]["unrealized_pnl"] is None
    assert rows["TQQQ"]["recommended_action"] == "EXIT_TIME"
    assert "缺当天行情" in rows["TQQQ"]["notes"]


def test_one_bad_holding_does_not_block_another(tmp_path) -> None:
    repo = bars(tmp_path, {("NVDA", 9): BAD})

    rows = check(tmp_path, repo, [buy("NVDA"), buy("MSFT")])

    assert rows["NVDA"]["recommended_action"] == "REVIEW_MISSING_PLAN"
    assert verdict(rows["MSFT"]) == QUIET


@pytest.mark.parametrize("how", ["absent", "ineligible"])
def test_a_missing_history_day_is_listed_and_still_counts_as_a_session(tmp_path, how) -> None:
    if how == "absent":
        repo = bars(tmp_path, missing={("NVDA", 7)})
    else:
        repo = bars(tmp_path, {("NVDA", 7): BAD | low_close(50.0)})

    row = check(tmp_path, repo, [buy()])

    assert verdict(row) == QUIET
    assert row["unchecked_sessions"] == ["2026-07-07"] and row["sessions_held"] == 4


@pytest.mark.parametrize(("sessions", "action"), [(59, "HOLD"), (60, "EXIT_TIME")])
def test_trail_time_exit_counts_exchange_sessions(tmp_path, sessions, action) -> None:
    days = CLOCK.calendar.sessions_window("2026-07-09", -sessions)
    fill = buy(filled=CLOCK.session_open_utc(days[0].date()))
    repo = bars(tmp_path, missing={("NVDA", 7)})  # a gap still counts

    row = check(tmp_path, repo, [fill])

    assert (row["recommended_action"], row["sessions_held"]) == (action, sessions)


def test_intraday_entry_day_is_judged_on_its_close(tmp_path) -> None:
    late = datetime(2026, 7, 6, 19, 55, tzinfo=UTC)
    repo = bars(tmp_path, {("NVDA", 6): {"low": 50.0}})

    assert verdict(check(tmp_path, repo, [buy(filled=late)])) == QUIET


def test_missed_exit_reports_the_trigger_session(tmp_path) -> None:
    repo = bars(tmp_path, {("NVDA", 7): low_close(89.0)})

    row = check(tmp_path, repo, [buy()])

    assert verdict(row) == ("EXIT_STOP", "stop_broken:2026-07-07")
    assert row["notes"] == ""


def test_backfilled_fill_flags_a_trigger_before_it_was_recorded(tmp_path) -> None:
    repo = bars(tmp_path, {("NVDA", 7): low_close(89.0)})

    row = check(tmp_path, repo, [buy(recorded=datetime(2026, 7, 8, 21, tzinfo=UTC))])

    assert verdict(row) == ("EXIT_STOP", "stop_broken:2026-07-07")
    assert row["notes"] == "补录前触发，未核实"  # noqa: RUF001


@pytest.mark.parametrize(
    ("close_day", "expected"), [(7, QUIET), (8, ("EXIT_STOP", "stop_broken:2026-07-08"))]
)
def test_add_on_stop_applies_from_its_own_date(tmp_path, close_day, expected) -> None:
    repo = bars(tmp_path, {("NVDA", close_day): low_close(93.0)})

    row = check(tmp_path, repo, [buy(stop=90.0), buy(day=8, stop=95.0)])

    assert verdict(row) == expected
    assert row["stop_line"] == 95.0


def test_only_the_add_on_has_a_stop(tmp_path) -> None:
    repo = bars(tmp_path, {("NVDA", 7): low_close(93.0)})

    row = check(tmp_path, repo, [buy(stop=None), buy(day=8, stop=95.0)])

    assert verdict(row) == QUIET


def test_no_recorded_stop_is_a_review(tmp_path) -> None:
    row = check(tmp_path, bars(tmp_path), [buy(stop=None)])

    assert verdict(row) == ("REVIEW_MISSING_PLAN", "missing_stop")


def test_holding_split_goes_to_review(tmp_path) -> None:
    repo = bars(tmp_path, splits={("NVDA", 8): 2.0})

    row = check(tmp_path, repo, [buy()])

    assert verdict(row) == ("REVIEW_MISSING_PLAN", "split_since_recorded:2026-07-08")


def test_underlying_split_after_the_signal_but_before_recording(tmp_path) -> None:
    log_id = signal(tmp_path, day=2)
    repo = bars(tmp_path, splits={("QQQ", 6): 2.0})

    row = check(tmp_path, repo, [buy("TQQQ", day=7, signal_id=log_id)])

    assert verdict(row) == ("REVIEW_MISSING_PLAN", "split_since_recorded:2026-07-06:QQQ")


@pytest.mark.parametrize(
    ("as_of", "expected"),
    [
        (9, ("REVIEW_MISSING_PLAN", "split_since_recorded:2026-07-06:QQQ")),
        (13, ("EXIT_TIME", "max_sessions_reached:2026-07-13")),
    ],
)
def test_underlying_split_only_blocks_before_the_session_cap(tmp_path, as_of, expected) -> None:
    log_id = signal(tmp_path)
    repo = bars(tmp_path, {("QQQ", 8): low_close(50.0)}, splits={("QQQ", 6): 2.0})

    row = check(tmp_path, repo, [buy("TQQQ", day=7, signal_id=log_id)], as_of=as_of)

    assert verdict(row) == expected
    assert row["stop_line"] is None
    assert ("split_since_recorded" in row["notes"]) == (as_of == 13)


def mixed_basis(symbol):
    """A 2:1 split on July 2 whose June 30 and earlier bars are still on the old basis."""
    old = {"open": 200.0, "high": 204.0, "low": 196.0, "close": 200.0}
    days = CLOCK.calendar.sessions_in_range("2026-07-01", "2026-07-01")
    return {(symbol, d.day): old for d in days}, {(symbol, 2): 2.0}


def test_mixed_basis_reviews_only_the_affected_trail_holding(tmp_path) -> None:
    overrides, splits = mixed_basis("NVDA")
    repo = bars(tmp_path, overrides, splits=splits)

    rows = check(tmp_path, repo, [buy("NVDA"), buy("MSFT")])

    assert verdict(rows["NVDA"]) == (
        "REVIEW_MISSING_PLAN",
        "split_basis_mismatch:NVDA:2026-07-02",
    )
    assert rows["NVDA"]["stop_line"] is None
    assert verdict(rows["MSFT"]) == QUIET


@pytest.mark.parametrize(
    ("as_of", "action"), [(9, "REVIEW_MISSING_PLAN"), (13, "EXIT_TIME")]
)
def test_mixed_basis_of_a_leveraged_underlying(tmp_path, as_of, action) -> None:
    log_id = signal(tmp_path, symbol="SOXX")
    overrides, splits = mixed_basis("SOXX")
    repo = bars(tmp_path, overrides, splits=splits)

    row = check(tmp_path, repo, [buy("SOXL", day=7, signal_id=log_id)], as_of=as_of)

    assert row["recommended_action"] == action
    assert "split_basis_mismatch:SOXX" in row["primary_reason"] + row["notes"]


def test_red_regime_does_not_exit_the_new_routes(tmp_path) -> None:
    log_id = signal(tmp_path)  # flat bars with no MA200 read RED

    rows = check(tmp_path, bars(tmp_path), [buy("NVDA"), buy("TQQQ", signal_id=log_id)])

    assert [verdict(row) for row in rows.values()] == [QUIET, QUIET]


@pytest.mark.parametrize(
    ("first", "add_on", "blocked", "line"),
    [(95.0, 90.0, ("SPY", 9), 95.0), (90.0, 99.0, ("NVDA", 9), 99.0)],
)
def test_line_without_a_usable_bar_is_the_highest_stop(tmp_path, first, add_on, blocked, line):
    repo = bars(tmp_path, {blocked: BAD})

    row = check(tmp_path, repo, [buy(stop=first), buy(day=9, stop=add_on)])

    assert row["recommended_action"] == "REVIEW_MISSING_PLAN"
    assert row["stop_line"] == row["stop_price"] == line


def test_split_between_fill_and_journal_entry_is_a_review_not_a_stop(tmp_path) -> None:
    halved = {"open": 50.0, "high": 51.0, "low": 49.0, "close": 50.0}
    repo = bars(tmp_path, {("NVDA", d): halved for d in (8, 9)}, splits={("NVDA", 8): 2.0})

    row = check(tmp_path, repo, [buy(recorded=datetime(2026, 7, 8, 21, tzinfo=UTC))])

    assert verdict(row) == ("REVIEW_MISSING_PLAN", "split_since_recorded:2026-07-08")


@pytest.mark.parametrize(("as_of", "held"), [(6, 0), (7, 1)])
def test_a_fill_at_the_close_starts_next_session(tmp_path, as_of, held) -> None:
    filled = CLOCK.session_close_utc(date(2026, 7, 6))
    repo = bars(tmp_path, {("NVDA", 6): low_close(50.0)})

    row = check(tmp_path, repo, [buy(filled=filled)], as_of=as_of)

    assert verdict(row) == QUIET
    assert row["sessions_held"] == held and row["stop_line"] == 90.0


def test_leveraged_bought_after_the_close(tmp_path) -> None:
    fill = buy("TQQQ", filled=CLOCK.session_close_utc(date(2026, 7, 6)), signal_id=signal(tmp_path))

    row = check(tmp_path, bars(tmp_path), [fill], as_of=6)

    assert verdict(row) == QUIET and row["sessions_held"] == 0


def test_fill_session_follows_early_closes() -> None:
    assert fill_session(datetime(2026, 11, 27, 18, tzinfo=UTC)).date() == date(2026, 11, 30)
    assert fill_session(datetime(2026, 11, 27, 17, tzinfo=UTC)).date() == date(2026, 11, 27)


def test_trail_without_any_bars_lists_the_held_sessions_as_unchecked() -> None:
    position = reconstruct_open_positions([buy() | {"commission": 0.0}])[0]
    cfg = load_ratchet_trend_pullback_config()
    row = trail_check(position, None, as_of=date(2026, 7, 9), cfg=cfg)
    assert row["unchecked"] == [date(2026, 7, 6), date(2026, 7, 7), date(2026, 7, 8)]


def test_missing_price_never_shows_the_cost_as_a_price(tmp_path) -> None:
    row = check(tmp_path, bars(tmp_path, {("NVDA", 9): BAD}), [buy()])

    for name in ("current_close", "market_value", "unrealized_pnl", "unrealized_return_pct"):
        assert row[name] is None
    (markdown,) = (tmp_path / "reports").glob("*/*/positions.md")
    assert "| NVDA | 10 | 100.00 | - | - |" in markdown.read_text()


@pytest.mark.parametrize(
    "record",
    [
        {"strategy": "buy_the_dip"},
        {"signal_kind": "exit"},
        {"payload": {"S": -1.0}},
        {"payload": {"S": float("nan")}},
        {"payload": {"S": "95"}},
        {"payload": {}},
    ],
)
def test_unusable_signal_record_is_a_missing_stop_for_that_holding(tmp_path, record) -> None:
    session = date(2026, 7, 2)
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        log_id, _ = registry.append_signal_log(
            **{
                "strategy": "trend_pullback",
                "symbol": "QQQ",
                "signal_kind": "entry",
                "event_code": "pivot",
                "signal_session": session,
                "available_at_utc": CLOCK.available_at_utc(session),
                "data_cutoff_utc": CLOCK.available_at_utc(session),
                "rule_version": "test",
                "payload": {"S": 95.0},
            }
            | record
        )

    rows = check(tmp_path, bars(tmp_path), [buy("TQQQ", signal_id=log_id), buy("NVDA")])

    assert verdict(rows["TQQQ"]) == ("REVIEW_MISSING_PLAN", "missing_signal_stop")
    assert verdict(rows["NVDA"]) == QUIET
