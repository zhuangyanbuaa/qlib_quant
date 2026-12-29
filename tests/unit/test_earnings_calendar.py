import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.ingestion.base import ProviderError, TransientProviderError
from quant_system.ingestion.budgets import SQLiteDailyCallBudget
from quant_system.ingestion.earnings_calendar import (
    EarningsCalendarAdapter,
    load_earnings_calendar_settings,
)
from quant_system.ingestion.factory import build_earnings_calendar_adapter
from quant_system.ingestion.reliability import RequestBudgetExceeded
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.events import (
    EarningsEvent,
    earnings_blackout,
    load_manual_earnings,
)
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.schemas import (
    EARNINGS_CALENDAR_UPCOMING_SCHEMA,
    INGESTION_FIELDS,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "earnings_calendar"
CSV = (FIXTURES / "horizon_3month.csv").read_text()
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
CONFIG = load_earnings_calendar_settings(Path("configs/sources/earnings_calendar.yaml"))
runner = CliRunner()


class TextTransport:
    def __init__(self, text=CSV):
        self.text = text
        self.calls = []

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params), timeout))
        return self.text


def fetch(symbols=("NVDA", "MU", "AAPL", "AMD"), text=CSV, fetched=NOW):
    adapter = EarningsCalendarAdapter(api_key="test-key", transport=TextTransport(text))
    return adapter.fetch_upcoming(symbols, fetched_at_utc=fetched, run_id=uuid4())


def test_single_call_without_symbol_and_horizon_param() -> None:
    transport = TextTransport()
    adapter = EarningsCalendarAdapter(api_key="test-key", transport=transport)
    adapter.fetch_upcoming(("MU",), fetched_at_utc=NOW, run_id=uuid4())
    assert len(transport.calls) == 1
    url, params, _ = transport.calls[0]
    assert url == "https://www.alphavantage.co/query"
    assert params == {"function": "EARNINGS_CALENDAR", "horizon": "3month", "apikey": "test-key"}
    assert "symbol" not in params


def test_csv_parsing_nullable_fields_and_symbol_filter() -> None:
    snapshot = fetch()
    assert snapshot.provider_rows == 5 and snapshot.fetch.row_count == 4
    by_symbol = {row.symbol: row for row in snapshot.rows}
    assert set(by_symbol) == {"NVDA", "MU", "AAPL", "AMD"}  # ZZZZ is filtered out
    dates = [row.report_date for row in snapshot.rows]
    assert dates == sorted(dates)
    assert by_symbol["MU"].time_of_day is None and by_symbol["MU"].estimate == 1.25
    assert by_symbol["AAPL"].estimate is None and by_symbol["AAPL"].time_of_day == "pre-market"
    nvda = by_symbol["NVDA"]
    assert nvda.fiscal_date_ending == date(2027, 1, 31) and nvda.currency == "USD"
    assert nvda.source_version == "av-earnings-calendar-v1"
    assert nvda.available_at_utc == nvda.fetched_at_utc == NOW
    assert len(fetch(symbols=("nvda",)).rows) == 1  # case-insensitive filter


def test_empty_result_still_yields_a_fetch_marker() -> None:
    snapshot = fetch(symbols=("QQQ",))
    assert snapshot.rows == () and snapshot.fetch.row_count == 0


def test_bad_csv_and_provider_notices_fail() -> None:
    with pytest.raises(ProviderError):
        fetch(text="foo,bar\n1,2\n")
    with pytest.raises(TransientProviderError):
        fetch(text=(FIXTURES / "quota_notice.json").read_text())
    with pytest.raises(ProviderError):
        fetch(text=CSV.replace("2027-02-25", "not-a-date"))


def make_settings(tmp_path):
    return SimpleNamespace(resolved_data_dir=tmp_path, alpha_vantage_api_key="test-key")


def budget_used(tmp_path, provider, maximum):
    return SQLiteDailyCallBudget(
        maximum, database_path=tmp_path / "db" / "operations.sqlite", provider=provider
    ).used


def test_call_is_charged_to_both_budgets_and_second_same_day_call_is_refused(tmp_path) -> None:
    transport = TextTransport()
    adapter = build_earnings_calendar_adapter(make_settings(tmp_path), CONFIG, transport=transport)
    adapter.fetch_upcoming(("MU",), fetched_at_utc=NOW, run_id=uuid4())
    assert budget_used(tmp_path, "alpha_vantage_news", 25) == 1
    assert budget_used(tmp_path, "alpha_vantage_earnings", 1) == 1
    with pytest.raises(RequestBudgetExceeded):
        adapter.fetch_upcoming(("MU",), fetched_at_utc=NOW, run_id=uuid4())
    assert len(transport.calls) == 1
    assert budget_used(tmp_path, "alpha_vantage_news", 25) == 1  # a refused call charges nothing


def test_exhausted_shared_news_budget_blocks_the_request_and_charges_nothing(tmp_path) -> None:
    news = SQLiteDailyCallBudget(
        25, database_path=tmp_path / "db" / "operations.sqlite", provider="alpha_vantage_news"
    )
    for _ in range(25):
        news.consume()
    transport = TextTransport()
    adapter = build_earnings_calendar_adapter(make_settings(tmp_path), CONFIG, transport=transport)
    with pytest.raises(RequestBudgetExceeded):
        adapter.fetch_upcoming(("MU",), fetched_at_utc=NOW, run_id=uuid4())
    assert transport.calls == []
    assert budget_used(tmp_path, "alpha_vantage_earnings", 1) == 0


def test_exhausted_earnings_budget_blocks_the_request_and_spares_news(tmp_path) -> None:
    SQLiteDailyCallBudget(
        1, database_path=tmp_path / "db" / "operations.sqlite", provider="alpha_vantage_earnings"
    ).consume()
    transport = TextTransport()
    adapter = build_earnings_calendar_adapter(make_settings(tmp_path), CONFIG, transport=transport)
    with pytest.raises(RequestBudgetExceeded):
        adapter.fetch_upcoming(("MU",), fetched_at_utc=NOW, run_id=uuid4())
    assert transport.calls == []
    assert budget_used(tmp_path, "alpha_vantage_news", 25) == 0


def test_config_limits() -> None:
    assert CONFIG.daily_call_budget == 1 and CONFIG.horizon == "3month"
    assert CONFIG.shared_budget_provider == "alpha_vantage_news"
    assert CONFIG.shared_daily_call_budget == 25 and CONFIG.retry.attempts == 1


def store(repo, snapshot):
    run_id = snapshot.fetch.ingestion_run_id
    repo.write_upcoming_earnings(snapshot.rows, run_id=run_id)
    repo.write_earnings_calendar_fetches([snapshot.fetch], run_id=run_id)


def test_snapshot_tables_reader_semantics_and_schema(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    t1, t2, t3 = NOW, NOW + timedelta(days=2), NOW + timedelta(days=4)
    store(repo, fetch(fetched=t1))
    store(repo, fetch(symbols=("MU",), fetched=t2))
    store(repo, fetch(symbols=("QQQ",), fetched=t3))  # empty snapshot is recorded
    names = repo.read_upcoming_earnings().schema.names
    assert all(field.name in names for field in INGESTION_FIELDS)
    assert repo.read_upcoming_earnings().schema.equals(
        EARNINGS_CALENDAR_UPCOMING_SCHEMA, check_metadata=False
    )
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()

        def symbols_at(cutoff, **kwargs):
            frame = db.query_earnings_calendar_upcoming(cutoff_utc=cutoff, **kwargs)
            return sorted(frame["symbol"])

        assert symbols_at(t1 - timedelta(seconds=1)) == []
        assert symbols_at(t1) == ["AAPL", "AMD", "MU", "NVDA"]
        assert symbols_at(t2 + timedelta(hours=1)) == ["MU"]
        assert symbols_at(t3) == []
        assert symbols_at(t1, symbols=("nvda",)) == ["NVDA"]
        assert db.connection.execute(
            "SELECT count(*) FROM earnings_calendar_fetches"
        ).fetchone()[0] == 3
    assert not (tmp_path / "raw" / "earnings_schedule").exists()


def test_views_are_empty_but_queryable_without_data(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        assert db.query_earnings_calendar_upcoming(cutoff_utc=NOW).empty


def test_blackout_output_is_unchanged_by_the_upcoming_table(tmp_path) -> None:
    from quant_system.storage.events import session_position

    anchor = date(2024, 1, 31)
    events = [EarningsEvent(anchor, datetime(2024, 1, 31, 22, tzinfo=UTC))]
    days = [anchor + timedelta(days=n) for n in range(0, 140)]
    sessions = []
    for day in days:
        try:
            session_position(day)
        except ValueError:
            continue
        sessions.append(day)
    cutoff = datetime(2030, 1, 1, tzinfo=UTC)

    def gates():
        return [earnings_blackout("MU", s, cutoff, events=events) for s in sessions]

    before = gates()
    repo = ParquetRepository(tmp_path)
    inside_window = fetch(symbols=("MU",))  # MU reports 2026-12-21
    store(repo, inside_window)
    assert repo.read_upcoming_earnings().num_rows == 1
    assert gates() == before
    assert load_manual_earnings(repo, "MU") == ()


def test_earnings_calendar_cli_writes_snapshot_and_second_call_is_refused(
    tmp_path, monkeypatch
) -> None:
    transport = TextTransport()
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUANT_ALPHA_VANTAGE_API_KEY", "test-key")
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_earnings_calendar_adapter",
        lambda settings, config: build_earnings_calendar_adapter(
            settings, config, transport=transport
        ),
    )
    get_settings.cache_clear()
    try:
        first = runner.invoke(app, ["data", "earnings-calendar"])
        assert first.exit_code == 0, first.output
        summary = json.loads(first.output)
        assert summary["provider_rows"] == 5 and summary["rows"] >= 1
        repo = ParquetRepository(tmp_path / "data")
        assert repo.read_earnings_calendar_fetches().num_rows == 1
        assert repo.read_upcoming_earnings().num_rows == summary["rows"]
        second = runner.invoke(app, ["data", "earnings-calendar"])
        assert second.exit_code == 1 and "budget" in second.output
        assert len(transport.calls) == 1
        assert repo.read_earnings_calendar_fetches().num_rows == 1
    finally:
        get_settings.cache_clear()


def test_earnings_calendar_cli_without_key_makes_no_call(tmp_path, monkeypatch) -> None:
    calls = []
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUANT_ALPHA_VANTAGE_API_KEY", "demo")
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_earnings_calendar_adapter",
        lambda *a, **k: calls.append(1),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "earnings-calendar"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1 and calls == []
