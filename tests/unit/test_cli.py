import json
from datetime import UTC, datetime

import pytest
from typer.testing import CliRunner

from quant_system import __version__
from quant_system.cli import app
from quant_system.settings import Settings, get_settings
from quant_system.storage.sqlite import OperationsRegistry

runner = CliRunner()


def test_update_prices_cli_reuses_budget_across_invocations(tmp_path, monkeypatch):
    from pathlib import Path

    import yaml

    from quant_system.ingestion.base import ProviderBatchResult

    calls = []

    class Provider:
        name = "fixture_cli"
        version = "1"

        def __init__(self, **kwargs):
            pass

        def fetch_daily(self, symbols, **kwargs):
            calls.append(symbols)
            return ProviderBatchResult(empty_symbols=symbols)

    config = yaml.safe_load(Path("configs/sources/prices.yaml").read_text())
    config.update(daily_call_budget=1, calls_per_minute=1000)
    config_path = tmp_path / "prices.yaml"
    config_path.write_text(yaml.safe_dump(config))
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("quant_system.cli.YahooFinancePriceAdapter", Provider)
    get_settings.cache_clear()
    try:
        command = ["data", "update-prices", "--symbols", "AAPL", "--config", str(config_path)]
        first = runner.invoke(app, command)
        second = runner.invoke(app, command)
        assert first.exit_code == second.exit_code == 2
        assert json.loads(first.stdout)["provider_calls"] == 1
        assert json.loads(second.stdout)["provider_calls"] == 0
        assert len(calls) == 1
        assert "RequestBudgetExceeded" in str(json.loads(second.stdout)["failed_symbols"])
    finally:
        get_settings.cache_clear()


def test_lifecycle_import_validates_before_append_and_is_idempotent(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from uuid import uuid4

    from quant_system.domain.securities import SecurityLifecycleEvent
    from quant_system.storage.parquet import ParquetRepository

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        fact = SecurityLifecycleEvent(
            event_id="dead",
            security_id="local:OLD",
            symbol="OLD",
            event_type="DELISTED",
            effective_session="2026-06-29",
            source_url="https://example.com/notice",
            source="exchange",
            source_version="fixture-1",
            ingestion_run_id=uuid4(),
            fetched_at_utc=datetime(2026, 6, 30, tzinfo=UTC),
            available_at_utc=datetime(2026, 6, 30, tzinfo=UTC),
        )
        manifest = tmp_path / "lifecycle.json"
        manifest.write_text(json.dumps({"events": [fact.model_dump(mode="json")]}))
        command = ["data", "import-lifecycle", "--manifest", str(manifest)]
        dry = runner.invoke(app, [*command, "--dry-run"])
        assert dry.exit_code == 0
        assert json.loads(dry.stdout)["files_written"] == 0
        repository = ParquetRepository(tmp_path / "data")
        assert repository.read_security_lifecycle().num_rows == 0
        result = runner.invoke(app, command)
        assert result.exit_code == 0
        assert json.loads(result.stdout)["new_events"] == 1
        again = runner.invoke(app, command)
        assert again.exit_code == 0
        assert json.loads(again.stdout)["new_events"] == 0
        assert repository.read_security_lifecycle().num_rows == 1
        manifest.write_text(
            json.dumps({"events": [fact.model_dump(mode="json"), {"symbol": "BAD"}]})
        )
        invalid = runner.invoke(app, command)
        assert invalid.exit_code != 0
        assert repository.read_security_lifecycle().num_rows == 1
    finally:
        get_settings.cache_clear()


def test_company_mapping_import_is_atomic_idempotent_and_supports_dry_run(tmp_path, monkeypatch):
    from datetime import UTC, datetime
    from uuid import uuid4

    from quant_system.domain.companies import ReviewedCompanyMapping
    from quant_system.storage.parquet import ParquetRepository

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        fact = ReviewedCompanyMapping(
            mapping_id="review-aapl",
            symbol="AAPL",
            cik="320193",
            aliases=("Apple",),
            source="sec_review",
            source_version="fixture-1",
            source_url="https://www.sec.gov/Archives/edgar/data/320193/",
            ingestion_run_id=uuid4(),
            fetched_at_utc=datetime(2026, 6, 30, tzinfo=UTC),
            available_at_utc=datetime(2026, 6, 30, tzinfo=UTC),
        )
        manifest = tmp_path / "mappings.json"
        manifest.write_text(json.dumps({"mappings": [fact.model_dump(mode="json")]}))
        command = ["data", "import-company-mappings", "--manifest", str(manifest)]
        dry = runner.invoke(app, [*command, "--dry-run"])
        repository = ParquetRepository(tmp_path / "data")
        assert dry.exit_code == 0 and json.loads(dry.stdout)["files_written"] == 0
        assert repository.read_company_mappings().num_rows == 0
        first = runner.invoke(app, command)
        assert first.exit_code == 0 and json.loads(first.stdout)["new_mappings"] == 1
        files = list(repository.company_mappings_root.rglob("*.parquet"))
        before = {path: path.read_bytes() for path in files}
        repeated = runner.invoke(app, command)
        assert repeated.exit_code == 0 and json.loads(repeated.stdout)["new_mappings"] == 0
        extra = fact.model_copy(update={"mapping_id": "extra"}).model_dump(mode="json")
        manifest.write_text(json.dumps({"mappings": [extra, {"symbol": "INVALID"}]}))
        assert runner.invoke(app, command).exit_code != 0
        assert repository.read_company_mappings().num_rows == 1
        assert all(path.read_bytes() == value for path, value in before.items())
    finally:
        get_settings.cache_clear()


def test_verify_news_caps_sample_before_any_acquisition(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    calls = []
    monkeypatch.setattr("quant_system.cli.build_news_service", lambda *args: calls.append(args))
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "verify-news", "--symbols", "AAPL,MSFT,NVDA,AMD"])
        assert result.exit_code != 0
        assert not calls
        assert not list((tmp_path / "data/raw").rglob("*.parquet"))
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("timestamp", ["2026-07-01T12:00:00Z", "2026-07-01T21:00:00+09:00"])
def test_pipeline_cli_accepts_explicit_timezone_and_normalizes_utc(monkeypatch, timestamp):
    from datetime import UTC, datetime

    received = []
    monkeypatch.setattr(
        "quant_system.cli.run_daily_pipeline",
        lambda *args, **kwargs: received.append(kwargs) or {"status": "COMPLETED"},
    )
    result = runner.invoke(app, ["data", "update-daily", "--refresh-window", timestamp])
    assert result.exit_code == 0, result.output
    assert received[0]["refresh_window"] == datetime(2026, 7, 1, 12, tzinfo=UTC)


def test_manual_news_cli_modes_forward_option_and_keep_news_risk_enabled(monkeypatch):
    received = []
    monkeypatch.setattr(
        "quant_system.cli.run_daily_pipeline",
        lambda *args, **kwargs: received.append(kwargs) or {"status": "DEGRADED"},
    )
    assert runner.invoke(app, ["data", "update-daily", "--manual-news"]).exit_code == 0
    assert received[-1]["manual_news"] is True
    monkeypatch.setattr(
        "quant_system.cli.run_daily_workbench_workflow",
        lambda **kwargs: (received.append(kwargs) or {}, None),
    )
    assert runner.invoke(app, ["decision", "daily-workbench", "--manual-news"]).exit_code == 0
    assert received[-1]["manual_news"] is True
    assert received[-1]["include_news_risk"] is True


@pytest.mark.parametrize(
    ("command", "workflow"),
    [
        ("premarket", "run_premarket_workflow"),
        ("satellite", "run_premarket_workflow"),
        ("research-list", "run_research_list_workflow"),
        ("daily-workbench", "run_daily_workbench_workflow"),
    ],
)
def test_decision_cli_passes_aware_news_cutoff(monkeypatch, command, workflow):
    from datetime import UTC, datetime

    received = []
    monkeypatch.setattr(
        f"quant_system.cli.{workflow}",
        lambda **kwargs: (received.append(kwargs) or {}, None),
    )
    result = runner.invoke(
        app, ["decision", command, "--date", "2026-06-30", "--news-cutoff", "2026-07-01T12:00:00Z"]
    )
    assert result.exit_code == 0, result.output
    assert received[0]["news_cutoff_utc"] == datetime(2026, 7, 1, 12, tzinfo=UTC)


def test_help_lists_foundation_commands() -> None:
    result = runner.invoke(app, ["--help"])

    assert result.exit_code == 0
    assert "health" in result.stdout
    assert "show-config" in result.stdout
    assert "data" in result.stdout
    assert "strategy" in result.stdout
    assert "backtest" in result.stdout
    assert "model" in result.stdout
    assert "decision" in result.stdout
    assert "journal" in result.stdout
    assert "paper" in result.stdout


def test_data_help_lists_phase_one_commands() -> None:
    result = runner.invoke(app, ["data", "--help"])

    assert result.exit_code == 0
    assert "migrate-legacy" in result.stdout
    assert "bootstrap-duckdb" in result.stdout
    assert "price-range" in result.stdout
    assert "update-prices" in result.stdout
    assert "update-news" in result.stdout
    assert "news-risk" in result.stdout


def test_update_prices_help_lists_universe_option() -> None:
    result = runner.invoke(app, ["data", "update-prices", "--help"])

    assert result.exit_code == 0
    assert "--universe" in result.stdout


def test_model_help_lists_phase_five_commands() -> None:
    result = runner.invoke(app, ["model", "--help"])

    assert result.exit_code == 0
    assert "ridge-baseline" in result.stdout
    assert "ranking-baseline" in result.stdout


def test_decision_help_lists_phase_six_commands() -> None:
    result = runner.invoke(app, ["decision", "--help"])

    assert result.exit_code == 0
    assert "premarket" in result.stdout
    assert "satellite" in result.stdout
    assert "research-list" in result.stdout
    assert "daily-workbench" in result.stdout
    assert "leverage-overlay" in result.stdout
    assert "positions" in result.stdout
    assert "rotation" in result.stdout
    assert "hierarchy" in result.stdout
    assert "preopen-refresh" in result.stdout
    assert "open-gate" in result.stdout


def test_leverage_overlay_help_lists_batch_option() -> None:
    result = runner.invoke(app, ["decision", "leverage-overlay", "--help"])

    assert result.exit_code == 0
    assert "--all" in result.stdout
    assert "universe YAML" in result.stdout


def test_journal_help_lists_phase_six_commands() -> None:
    result = runner.invoke(app, ["journal", "--help"])

    assert result.exit_code == 0
    assert "add-fill" in result.stdout
    assert "positions" in result.stdout
    assert "decision" in result.stdout


def test_paper_help_lists_phase_six_commands() -> None:
    result = runner.invoke(app, ["paper", "--help"])

    assert result.exit_code == 0
    assert "update" in result.stdout
    assert "advance" in result.stdout
    assert "positions" in result.stdout


def test_version() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == __version__


def test_health() -> None:
    result = runner.invoke(app, ["health"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "ok"


def test_price_gate_returns_blocked_json_and_exit_two(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = runner.invoke(
            app,
            [
                "strategy",
                "scan",
                "--symbols",
                "AAPL",
                "--date",
                "2026-06-26",
                "--no-news-risk",
            ],
        )
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 2
    report = json.loads(result.stdout)
    assert report["status"] == "BLOCKED"
    assert report["data_cutoff_utc"] == "2026-06-26T20:30:00+00:00"
    assert len(report["blocked_reasons"]) == 2


def test_update_prices_full_refresh_flag_reaches_service(tmp_path, monkeypatch):
    seen = {}

    class Service:
        def __init__(self, **kwargs):
            pass

        def run(self, symbols, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop")

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("quant_system.cli.PriceUpdateService", Service)
    get_settings.cache_clear()
    try:
        runner.invoke(app, ["data", "update-prices", "--symbols", "AAPL", "--full-refresh"])
        assert seen == {"full_refresh": True, "backfill_start": None}
    finally:
        get_settings.cache_clear()


def _run_backfill(tmp_path, monkeypatch, date_arg):
    seen = {}

    class Service:
        def __init__(self, **kwargs):
            pass

        def run(self, symbols, **kwargs):
            seen.update(kwargs)
            raise RuntimeError("stop")

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("quant_system.cli.PriceUpdateService", Service)
    get_settings.cache_clear()
    try:
        args = ["data", "update-prices", "--symbols", "AAPL", "--backfill-start", date_arg]
        return seen, runner.invoke(app, args)
    finally:
        get_settings.cache_clear()


def test_update_prices_backfill_start_reaches_service(tmp_path, monkeypatch):
    from datetime import date

    seen, _ = _run_backfill(tmp_path, monkeypatch, "2009-01-02")
    assert seen == {"full_refresh": False, "backfill_start": date(2009, 1, 2)}


def test_update_prices_backfill_start_after_expected_session_errors(tmp_path, monkeypatch):
    seen, result = _run_backfill(tmp_path, monkeypatch, "2099-01-04")
    assert result.exit_code != 0 and not seen
    assert "later than the expected latest session" in result.output


def test_update_prices_backfill_requires_symbols(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "update-prices", "--backfill-start", "2009-01-01"])
        assert result.exit_code != 0
        assert "requires --symbols" in result.output
    finally:
        get_settings.cache_clear()


def test_portfolio_risk_cli_blocks_without_cash_and_writes_report(tmp_path, monkeypatch):
    from pathlib import Path

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("QUANT_PORTFOLIO_CASH", raising=False)
    monkeypatch.delenv("QUANT_PORTFOLIO_CASH_AS_OF", raising=False)
    settings = Settings(_env_file=None)
    monkeypatch.setattr("quant_system.cli.get_settings", lambda: settings)
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["portfolio", "risk"])
        assert result.exit_code == 2
        paths = [line for line in result.stdout.splitlines() if line.startswith(str(tmp_path))]
        assert [p.rsplit("/", 1)[1] for p in paths] == ["portfolio_risk.json", "portfolio_risk.md"]
        reasons = json.loads(Path(paths[0]).read_text())["blocked_reasons"]
        assert "portfolio_cash_not_configured" in reasons
        assert runner.invoke(app, ["portfolio", "--help"]).exit_code == 0
    finally:
        get_settings.cache_clear()


def test_price_snapshot_cli_blocked_exit_two(tmp_path, monkeypatch):
    from quant_system.ingestion.snapshots import SnapshotBlocked

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()

    def blocked(*_a, **_k):
        raise SnapshotBlocked(["no_rows:AAA"])

    monkeypatch.setattr("quant_system.cli.create_price_snapshot", blocked)
    try:
        args = ["data", "price-snapshot", "--symbols", "AAA", "--start", "2026-01-01"]
        result = runner.invoke(app, args)
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["status"] == "BLOCKED" and payload["blocked_reasons"] == ["no_rows:AAA"]


def test_price_snapshot_cli_argument_error_is_blocked_json(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()

    def bad(*_a, **_k):
        raise ValueError("start is later than the latest completed session")

    monkeypatch.setattr("quant_system.cli.create_price_snapshot", bad)
    try:
        args = ["data", "price-snapshot", "--symbols", "AAA", "--start", "2999-01-01"]
        result = runner.invoke(app, args)
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 2 and "BLOCKED" in result.stdout


def test_journal_add_fill_rejects_fills_that_break_the_record(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    database = tmp_path / "data" / "db" / "operations.sqlite"

    def add(side, quantity, when, symbol="NVDA"):
        return runner.invoke(
            app,
            [
                *("journal", "add-fill", "--symbol", symbol, "--side", side),
                *("--quantity", str(quantity), "--price", "100", "--fill-time", when),
            ],
        )

    def count():
        with OperationsRegistry(database) as registry:
            return len(registry.manual_fills())

    try:
        with OperationsRegistry(database) as registry:
            registry.record_manual_fill(  # already broken record of another symbol
                symbol="AMD",
                side="SELL",
                quantity=1,
                price=1.0,
                fill_time_utc=datetime(2026, 7, 1, 14, tzinfo=UTC),
            )
        assert add("BUY", 10, "2026-07-27T13:30:00+00:00").exit_code == 0
        for quantity, when in (
            (11, "2026-07-28T13:30:00+00:00"),  # oversell
            (5, "2026-07-24T13:30:00+00:00"),  # sell dated before the buy
        ):
            result = add("SELL", quantity, when)
            assert result.exit_code != 0
            assert "exceeds" in result.output
            assert count() == 2
        assert add("SELL", 10, "2026-07-28T13:30:00+00:00").exit_code == 0
        assert count() == 3
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("label", ["unknown", "Mixed", "  "])
def test_journal_add_fill_rejects_reserved_strategy(tmp_path, monkeypatch, label):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    args = ["journal", "add-fill", "--symbol", "NVDA", "--side", "BUY"]
    try:
        result = runner.invoke(
            app, [*args, "--quantity", "1", "--price", "100", "--strategy", label]
        )
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 2 and isinstance(result.exception, SystemExit), result.output
    assert "strategy" in result.output
    database = tmp_path / "data" / "db" / "operations.sqlite"
    if database.exists():
        with OperationsRegistry(database) as registry:
            assert registry.manual_fills() == []


@pytest.mark.parametrize("broken", [False, True])
def test_journal_add_fill_backs_up_and_survives_backup_failure(tmp_path, monkeypatch, broken):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    if broken:

        def fail(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr("quant_system.cli.backup_journal", fail)
    args = ["journal", "add-fill", "--symbol", "NVDA", "--side", "BUY"]
    try:
        result = runner.invoke(app, [*args, "--quantity", "1", "--price", "100"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["symbol"] == "NVDA"
    assert len(list((tmp_path / "data" / "backups").glob("journal-*.sqlite"))) == (not broken)


def test_journal_add_fill_rejects_a_future_fill_time(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    database = tmp_path / "data" / "db" / "operations.sqlite"
    base = ["journal", "add-fill", "--symbol", "NVDA", "--side", "BUY"]
    base += ["--quantity", "1", "--price", "100"]
    try:
        result = runner.invoke(app, [*base, "--fill-time", "2099-01-02T15:00:00+00:00"])
        assert result.exit_code != 0 and "future" in result.output
        with OperationsRegistry(database) as registry:
            assert not registry.manual_fills()
        assert runner.invoke(app, base).exit_code == 0  # now
        assert runner.invoke(app, [*base, "--fill-time", "2026-07-01T15:00:00Z"]).exit_code == 0
        with OperationsRegistry(database) as registry:
            assert len(registry.manual_fills()) == 2
    finally:
        get_settings.cache_clear()
