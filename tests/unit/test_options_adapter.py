import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest
from price_universe_helpers import fetched_symbols
from typer.testing import CliRunner

import quant_system.operations.info_sources as info_sources_module
from quant_system.cli import app
from quant_system.ingestion.budgets import SQLiteDailyCallBudget
from quant_system.ingestion.options import (
    OptionsAdapter,
    OptionsSettings,
    load_options_settings,
    make_counting_session,
    select_expiries,
)
from quant_system.ingestion.reliability import (
    DailyCallBudget,
    ProviderGuard,
    RetryPolicy,
    SlidingWindowRateLimiter,
)
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry

FIXTURE = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "options" / "nvda_chain.json").read_text()
)
CONFIG = Path("configs/sources/options.yaml")
# Monday 2027-01-04, 21:05Z = after the 21:00Z close (winter): session 2027-01-04
FETCH = datetime(2027, 1, 4, 21, 5, tzinfo=UTC)
SESSION = date(2027, 1, 4)
EXPIRIES = ["2027-01-08", "2027-01-15", "2027-02-05", "2027-02-19", "2027-03-19"]
UNDERLYING_TIME = datetime(2027, 1, 4, 20, 59, 59, tzinfo=UTC)
TRADED = datetime(2027, 1, 4, 20, 30, tzinfo=UTC)


class Session:
    request_count = 0


def frame(price, *, traded=TRADED, iv=0.4):
    rows = []
    for strike in FIXTURE["strikes"]:
        rows.append(
            {
                "contractSymbol": f"X{strike}",
                "lastTradeDate": pd.Timestamp(traded),
                "strike": float(strike),
                "lastPrice": 1.0,
                "bid": 1.0,
                "ask": 1.2,
                "volume": float("nan"),
                "openInterest": 10,
                "impliedVolatility": iv,
            }
        )
    return pd.DataFrame(rows)


@dataclass
class Chain:
    calls: pd.DataFrame
    puts: pd.DataFrame
    underlying: dict


class FakeTicker:
    def __init__(self, symbol, session, *, expiries=EXPIRIES, traded=TRADED,
                 market_time=UNDERLYING_TIME, fail=None, empty=False, cost=2, log=None):
        self.symbol, self.session = symbol, session
        self._expiries, self._traded, self._time = expiries, traded, market_time
        self._fail, self._empty, self._cost, self.log = fail, empty, cost, log

    @property
    def options(self):
        self.session.request_count += self._cost
        if self.log is not None:
            self.log.append((self.symbol, "options"))
        if self._fail == "options":
            raise RuntimeError("boom")
        return tuple(self._expiries) if not self._empty else ()

    def option_chain(self, expiry):
        self.session.request_count += self._cost
        if self.log is not None:
            self.log.append((self.symbol, expiry))
        if self._fail == expiry:
            raise RuntimeError("chain boom")
        price = FIXTURE["underlying"]["regularMarketPrice"]
        under = {"regularMarketPrice": price, "regularMarketTime": int(self._time.timestamp())}
        calls = frame(price, traded=self._traded)
        puts = frame(price, traded=self._traded)
        return Chain(calls, puts, under)


def make_adapter(factory=None, guard=None, settings=None, **kwargs):
    factory = factory or (lambda symbol, session: FakeTicker(symbol, session, **kwargs))
    return OptionsAdapter(
        settings=settings or load_options_settings(CONFIG),
        guard=guard,
        ticker_factory=factory,
        session_factory=Session,
    )


def run(adapter, symbols=("NVDA",), fetched=FETCH, earnings=None):
    return adapter.fetch_snapshot(
        symbols,
        started_at_utc=fetched,
        clock=lambda: fetched,
        run_id=uuid4(),
        earnings_dates=earnings,
    )


def guard(maximum, tmp_path=None):
    return ProviderGuard(
        budget=DailyCallBudget(maximum),
        limiter=SlidingWindowRateLimiter(1000),
        retry=RetryPolicy(attempts=1),
    )


def test_config_and_source_version() -> None:
    config = load_options_settings(CONFIG)
    assert (config.provider, config.calls_per_minute, config.daily_call_budget) == (
        "yahoo_options", 30, 300,
    )
    from importlib.metadata import version

    adapter = make_adapter()
    assert adapter.version == f"yfinance-{version('yfinance')}/options-2"
    assert adapter.name == "yahoo_options"
    assert {"^VVIX", "^SKEW"} <= fetched_symbols()


def test_counting_session_counts_through_request() -> None:
    session = make_counting_session()
    assert session.request_count == 0


def test_expiry_nearest_30_days_at_least_7() -> None:
    today = date(2027, 1, 4)
    chosen = select_expiries(EXPIRIES, today=today, earnings_date=None)
    assert chosen == {date(2027, 2, 5): ["atm_30d"]}
    # 2027-01-08 (4d) is never eligible even when it is nearest to a short target
    chosen = select_expiries(["2027-01-08", "2027-03-19"], today=today, earnings_date=None)
    assert chosen == {date(2027, 3, 19): ["atm_30d"]}


def test_post_earnings_expiry_strictly_after_earnings_date() -> None:
    today = date(2027, 1, 4)
    chosen = select_expiries(EXPIRIES, today=today, earnings_date=date(2027, 2, 5))
    assert chosen[date(2027, 2, 19)] == ["post_earnings"]
    chosen = select_expiries(EXPIRIES, today=today, earnings_date=date(2027, 2, 10))
    assert chosen == {date(2027, 2, 5): ["atm_30d"], date(2027, 2, 19): ["post_earnings"]}


def test_earnings_unknown_or_beyond_60_days_skips_post_earnings() -> None:
    today = date(2027, 1, 4)
    for earnings in (None, date(2027, 3, 6)):
        chosen = select_expiries(EXPIRIES, today=today, earnings_date=earnings)
        assert chosen == {date(2027, 2, 5): ["atm_30d"]}


def test_shared_expiry_stores_both_purposes() -> None:
    snapshot = run(make_adapter(), earnings={"NVDA": date(2027, 2, 3)})
    purposes = {(q.expiry, q.purpose) for q in snapshot.quotes}
    assert purposes == {(date(2027, 2, 5), "atm_30d"), (date(2027, 2, 5), "post_earnings")}
    assert {q.earnings_date for q in snapshot.quotes if q.purpose == "post_earnings"} == {
        date(2027, 2, 3)
    }
    assert {q.earnings_date for q in snapshot.quotes if q.purpose == "atm_30d"} == {None}


def test_only_strikes_within_ten_percent_stored() -> None:
    snapshot = run(make_adapter())
    strikes = sorted({q.strike for q in snapshot.quotes})
    assert strikes == [90.0, 95.0, 100.0, 105.0, 110.0]
    assert {q.right for q in snapshot.quotes} == {"C", "P"}


def test_rows_metadata_and_session() -> None:
    snapshot = run(make_adapter())
    assert snapshot.quotes
    for quote in snapshot.quotes:
        assert quote.quote_session == SESSION
        assert quote.available_at_utc == quote.fetched_at_utc == FETCH
        assert "quote_time_unverified" in quote.quality_flags
        assert "stale_quote" not in quote.quality_flags and not quote.is_stale
        assert quote.source == "yahoo_options"
    assert [(r.status, r.quote_session) for r in snapshot.runs] == [("ok", SESSION)]


def test_quote_session_is_latest_closed_session() -> None:
    adapter = make_adapter()
    # Saturday: Friday's session
    assert adapter.quote_session(datetime(2027, 1, 2, 15, 0, tzinfo=UTC)) == (
        date(2026, 12, 31), False,
    )
    # Monday before the open: previous session, not intraday
    assert adapter.quote_session(datetime(2027, 1, 4, 13, 0, tzinfo=UTC)) == (
        date(2026, 12, 31), False,
    )
    assert adapter.quote_session(FETCH) == (SESSION, False)


def test_intraday_fetch_has_null_session_and_flag() -> None:
    fetched = datetime(2027, 1, 4, 20, 0, tzinfo=UTC)
    snapshot = run(make_adapter(), fetched=fetched)
    assert snapshot.quotes
    assert {q.quote_session for q in snapshot.quotes} == {None}
    assert all("intraday" in q.quality_flags for q in snapshot.quotes)
    assert all("quote_time_unverified" in q.quality_flags for q in snapshot.quotes)
    assert snapshot.runs[0].quote_session is None
    assert "intraday" in snapshot.runs[0].quality_flags


def test_underlying_with_trades_same_day_is_not_stale() -> None:
    # underlying 20:59:59Z, ATM traded that day, fetched 21:05Z
    snapshot = run(make_adapter(market_time=UNDERLYING_TIME))
    assert all(not q.is_stale for q in snapshot.quotes)


def test_unchanged_yesterday_quote_without_trade_is_stale() -> None:
    yesterday = datetime(2027, 1, 1, 20, 0, tzinfo=UTC)
    snapshot = run(make_adapter(traded=yesterday, market_time=UNDERLYING_TIME))
    assert snapshot.quotes
    assert all(q.is_stale and "stale_quote" in q.quality_flags for q in snapshot.quotes)
    assert snapshot.runs[0].is_stale


def test_underlying_from_other_day_is_stale() -> None:
    snapshot = run(make_adapter(market_time=datetime(2027, 1, 1, 20, 59, tzinfo=UTC)))
    assert all("stale_quote" in q.quality_flags for q in snapshot.quotes)


def test_max_symbols_keeps_holdings_first() -> None:
    log = []
    settings = load_options_settings(CONFIG).model_copy(update={"max_symbols": 2})
    adapter = make_adapter(settings=settings, log=log)
    snapshot = run(adapter, symbols=("HELD", "NVDA", "MU"))
    assert {q.symbol for q in snapshot.quotes} == {"HELD", "NVDA"}
    assert "MU" in snapshot.symbols_skipped
    assert {symbol for symbol, _ in log} == {"HELD", "NVDA"}
    assert OptionsSettings(verified_at=date(2026, 12, 20)).max_symbols == 25


def test_symbol_failure_is_isolated_and_marked() -> None:
    def factory(symbol, session):
        fail = "options" if symbol == "BAD" else None
        return FakeTicker(symbol, session, fail=fail)

    snapshot = run(make_adapter(factory), symbols=("BAD", "NVDA"))
    assert {q.symbol for q in snapshot.quotes} == {"NVDA"}
    statuses = {r.symbol: r.status for r in snapshot.runs}
    assert statuses == {"BAD": "failed", "NVDA": "ok"}
    assert "BAD" in snapshot.errors


def test_partial_symbol_failure_stores_no_rows() -> None:
    snapshot = run(make_adapter(fail="2027-02-05"))
    assert snapshot.quotes == ()
    assert snapshot.runs[0].status == "failed"


def test_empty_chain_records_empty_marker() -> None:
    snapshot = run(make_adapter(empty=True))
    assert snapshot.quotes == ()
    assert [(r.status, r.row_count) for r in snapshot.runs] == [("empty", 0)]


def test_budget_requires_six_units_before_each_call_and_stops_cleanly() -> None:
    log = []
    adapter = make_adapter(guard=guard(8), log=log, cost=3)
    snapshot = run(adapter, symbols=("AAA", "BBB", "CCC"))
    # AAA options (3 units, 5 left < 6) -> chain call refused midway; no rows, failed marker
    assert snapshot.stopped == "budget_exhausted"
    assert log == [("AAA", "options")]
    assert snapshot.quotes == ()
    assert [(r.symbol, r.status) for r in snapshot.runs] == [("AAA", "failed")]
    assert set(snapshot.symbols_skipped) == {"BBB", "CCC"}
    assert snapshot.units_charged == 3


def test_budget_stop_before_first_call_writes_no_marker() -> None:
    adapter = make_adapter(guard=guard(5))
    snapshot = run(adapter, symbols=("AAA",))
    assert snapshot.stopped == "budget_exhausted"
    assert snapshot.runs == () and snapshot.quotes == ()
    assert snapshot.units_charged == 0


def test_actual_http_count_is_charged() -> None:
    g = guard(300)
    adapter = make_adapter(guard=g, cost=2)
    snapshot = run(adapter)
    assert snapshot.units_charged == 4  # options + one chain, 2 requests each
    assert g.budget.used == 4


def test_fixed_cost_when_session_has_no_counter() -> None:
    g = guard(300)
    adapter = OptionsAdapter(
        settings=load_options_settings(CONFIG),
        guard=g,
        ticker_factory=lambda symbol, session: FakeTicker(symbol, Session()),
        session_factory=lambda: object(),
    )
    run(adapter)
    assert g.budget.used == 12  # 2 calls x request_cost 6


def _store(tmp_path, snapshot, run_id):
    repo = ParquetRepository(tmp_path)
    repo.write_option_quotes(snapshot.quotes, run_id=run_id)
    repo.write_option_fetch_runs(snapshot.runs, run_id=run_id)
    return repo


def _read(tmp_path, cutoff, symbols=None):
    repo = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        return db.query_option_quotes(cutoff_utc=cutoff, symbols=symbols)


def snapshot_at(adapter, fetched, run_id, **kwargs):
    return adapter.fetch_snapshot(
        ("NVDA",), started_at_utc=fetched, clock=lambda: fetched, run_id=run_id, **kwargs
    )


def test_reader_returns_latest_run_rows_only(tmp_path) -> None:
    first, second = uuid4(), uuid4()
    adapter = make_adapter()
    _store(tmp_path, snapshot_at(adapter, FETCH, first), first)
    later = FETCH + timedelta(hours=1)
    _store(tmp_path, snapshot_at(adapter, later, second), second)
    frame_ = _read(tmp_path, later + timedelta(minutes=1))
    assert set(frame_["ingestion_run_id"]) == {str(second)}
    assert set(frame_["quote_session"].map(lambda v: pd.Timestamp(v).date())) == {SESSION}
    # cutoff between the two runs sees run 1
    early = _read(tmp_path, FETCH + timedelta(minutes=30))
    assert set(early["ingestion_run_id"]) == {str(first)}
    # before any fetch: nothing
    assert _read(tmp_path, FETCH - timedelta(minutes=1)).empty


def test_reader_missing_when_latest_run_empty_or_failed(tmp_path) -> None:
    first, second, third = uuid4(), uuid4(), uuid4()
    _store(tmp_path, snapshot_at(make_adapter(), FETCH, first), first)
    later = FETCH + timedelta(hours=1)
    _store(tmp_path, snapshot_at(make_adapter(empty=True), later, second), second)
    assert _read(tmp_path, later + timedelta(minutes=1)).empty
    last = FETCH + timedelta(hours=2)
    _store(tmp_path, snapshot_at(make_adapter(fail="options"), last, third), third)
    assert _read(tmp_path, last + timedelta(minutes=1)).empty
    assert not _read(tmp_path, FETCH + timedelta(minutes=30)).empty


def test_reader_excludes_intraday_rows_and_keeps_friday(tmp_path) -> None:
    friday, monday = uuid4(), uuid4()
    friday_fetch = datetime(2027, 1, 1, 21, 5, tzinfo=UTC)
    adapter = make_adapter()
    _store(tmp_path, snapshot_at(adapter, friday_fetch, friday), friday)
    intraday = datetime(2027, 1, 4, 20, 0, tzinfo=UTC)
    _store(tmp_path, snapshot_at(make_adapter(), intraday, monday), monday)
    frame_ = _read(tmp_path, intraday + timedelta(minutes=5))
    assert set(frame_["ingestion_run_id"]) == {str(friday)}
    # 2027-01-01 is a holiday: the Friday fetch belongs to the 2026-12-31 session
    assert set(frame_["quote_session"].map(lambda v: pd.Timestamp(v).date())) == {
        date(2026, 12, 31)
    }


def test_reader_symbol_filter_and_available_at(tmp_path) -> None:
    run_id = uuid4()
    snap = make_adapter().fetch_snapshot(
        ("NVDA", "MU"), started_at_utc=FETCH, clock=lambda: FETCH, run_id=run_id
    )
    _store(tmp_path, snap, run_id)
    frame_ = _read(tmp_path, FETCH, symbols=("MU",))
    assert set(frame_["symbol"]) == {"MU"}
    assert (frame_["available_at_utc"] == frame_["fetched_at_utc"]).all()


def test_sqlite_budget_is_charged_through_guard(tmp_path) -> None:
    budget = SQLiteDailyCallBudget(
        300, database_path=tmp_path / "ops.sqlite", provider="yahoo_options"
    )
    g = ProviderGuard(
        budget=budget, limiter=SlidingWindowRateLimiter(100), retry=RetryPolicy(attempts=1)
    )
    run(make_adapter(guard=g, cost=1))
    assert budget.used == 2


runner = CliRunner()


def test_cli_snapshot_writes_raw_parquet(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(info_sources_module, "_options_symbols", lambda settings: ("NVDA",))
    original = info_sources_module.build_options_adapter
    monkeypatch.setattr(
        info_sources_module,
        "build_options_adapter",
        lambda settings, config: original(
            settings, config,
            ticker_factory=lambda symbol, session: FakeTicker(
                symbol, session, expiries=[(date.today() + timedelta(days=30)).isoformat()],
                market_time=datetime.now(UTC),
            ),
            session_factory=Session,
        ),
    )
    result = runner.invoke(app, ["options", "snapshot"])
    get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["rows"] > 0 and payload["failed"] == []
    repo = ParquetRepository(tmp_path)
    assert repo.read_option_quotes().num_rows == payload["rows"]
    assert repo.read_option_fetch_runs().num_rows == 1


def test_snapshot_symbols_keep_holdings_when_leaders_fail(tmp_path, monkeypatch) -> None:
    settings = type("S", (), {"resolved_data_dir": tmp_path})()
    with OperationsRegistry(tmp_path / "db" / "operations.sqlite") as store:
        store.record_manual_fill(
            symbol="ZZZ", side="BUY", quantity=1, price=10.0, fill_time_utc=FETCH
        )
    symbols = info_sources_module._options_symbols(settings)
    assert symbols[:2] == ("ZZZ", "NVDA") and len(symbols) == 9  # holding first, then 8 semis

    def broken():
        raise ValueError("bad leaders file")

    monkeypatch.setattr(info_sources_module, "load_rotation_leaders_config", broken)
    assert info_sources_module._options_symbols(settings) == ("ZZZ",)


def test_models_reject_unavailable_mismatch() -> None:
    from quant_system.domain.models import OptionQuote

    snap = run(make_adapter())
    data = snap.quotes[0].model_dump()
    data["available_at_utc"] = FETCH - timedelta(minutes=1)
    with pytest.raises(ValueError):
        OptionQuote(**data)
