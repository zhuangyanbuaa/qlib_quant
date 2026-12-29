"""B1.1 smoke: fixture -> adapter -> raw Parquet -> DuckDB view -> reader -> macro-latest JSON."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.ingestion.fred import (
    FredAdapter,
    load_macro_source_settings,
    release_configs,
)
from quant_system.settings import PROJECT_ROOT, get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures" / "fred"


def fake_transport(url, params, timeout):
    assert url.endswith("/fred/series/observations")
    page = {"0": "cpiaucsl_page1.json", "2": "cpiaucsl_page2.json"}[params["offset"]]
    return json.loads((FIXTURES / page).read_text())


def test_macro_smoke_end_to_end(tmp_path, monkeypatch) -> None:
    config = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
    cpi = next(item for item in config.series if item.series_id == "CPIAUCSL")
    run_id = uuid4()
    adapter = FredAdapter(api_key="test-key", page_limit=2, transport=fake_transport)
    result = adapter.fetch_series(cpi, fetched_at_utc=datetime.now(UTC), run_id=run_id)

    data = tmp_path / "data"
    repository = ParquetRepository(data)
    repository.write_macro_observations(result.observations, run_id=run_id)

    with DuckDBAnalytics(data / "db" / "analytics.duckdb", repository.daily_prices_root) as db:
        db.refresh_macro_views()
        frame = db.query_macro_observations(cutoff_utc=datetime(2015, 4, 1, tzinfo=UTC))
    assert len(frame) == 2

    monkeypatch.setenv("QUANT_DATA_DIR", str(data))
    get_settings.cache_clear()
    try:
        cli = CliRunner().invoke(
            app, ["data", "macro-latest", "--cutoff", "2015-04-01T00:00:00Z", "--json"]
        )
    finally:
        get_settings.cache_clear()
    assert cli.exit_code == 0, cli.output
    payload = json.loads(cli.output)
    cpi_row = next(row for row in payload["series"] if row["series_id"] == "CPIAUCSL")
    assert cpi_row["latest_value"] == 102.0
    assert cpi_row["latest_released_at_utc"] == "2015-03-15T12:30:00+00:00"
    assert cpi_row["stale"] is False


def test_release_dates_and_manual_events_smoke(tmp_path, monkeypatch) -> None:
    config = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
    release = next(r for r in release_configs(config.series) if r.release_id == 10)

    def transport(url, params, timeout):
        assert url.endswith("/fred/release/dates")
        page = {"0": "release_dates_page1.json", "2": "release_dates_page2.json"}
        return json.loads((FIXTURES / page[params["offset"]]).read_text())

    run_id = uuid4()
    adapter = FredAdapter(api_key="test-key", page_limit=2, transport=transport)
    snapshot = adapter.fetch_release_dates(
        release, fetched_at_utc=datetime.now(UTC), run_id=run_id
    )
    data = tmp_path / "data"
    repository = ParquetRepository(data)
    repository.write_macro_release_dates(snapshot.dates, run_id=run_id)
    repository.write_macro_release_fetches([snapshot.fetch], run_id=run_id)

    monkeypatch.setenv("QUANT_DATA_DIR", str(data))
    get_settings.cache_clear()
    try:
        added = CliRunner().invoke(
            app,
            ["data", "add-event", "--type", "tsmc_monthly_revenue", "--date", "2027-01-10",
             "--title", "TSMC Dec revenue", "--timezone", "Asia/Taipei"],
        )  # fmt: skip
    finally:
        get_settings.cache_clear()
    assert added.exit_code == 0, added.output

    now = datetime.now(UTC)
    with DuckDBAnalytics(data / "db" / "analytics.duckdb", repository.daily_prices_root) as db:
        db.refresh_macro_views()
        dates = db.query_macro_release_dates(cutoff_utc=now)
        events = db.query_manual_events(cutoff_utc=now)
    payload = json.loads(
        json.dumps(
            {
                "release_dates": [d.strftime("%Y-%m-%d") for d in dates["release_date"]],
                "events": events["event_type"].tolist(),
            }
        )
    )
    assert payload == {
        "release_dates": ["2027-01-10", "2027-02-10", "2027-03-10"],
        "events": ["tsmc_monthly_revenue"],
    }
