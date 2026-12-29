import json

from macro_helpers import FakeTransport
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()


def test_fred_backfill_without_key_fails_clearly_without_calls(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("QUANT_FRED_API_KEY", raising=False)
    get_settings.cache_clear()
    calls = []
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_fred_adapter", lambda *a, **k: calls.append(1)
    )
    monkeypatch.setattr(get_settings(), "fred_api_key", None)
    try:
        result = runner.invoke(app, ["data", "fred-backfill"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1
    assert "QUANT_FRED_API_KEY" in result.output
    assert calls == []
    assert not (tmp_path / "data" / "raw" / "macro_observations").exists()
    assert not (tmp_path / "data" / "db" / "operations.sqlite").exists()


def test_fred_backfill_writes_vintages_and_macro_latest_reads_them(tmp_path, monkeypatch) -> None:
    from quant_system.ingestion.factory import build_fred_adapter as real_build

    transport = FakeTransport()
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUANT_FRED_API_KEY", "test-key")
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_fred_adapter",
        lambda settings, config: real_build(settings, config, transport=transport),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "fred-backfill", "--series", "CPIAUCSL"])
        assert result.exit_code == 0, result.output
        summary = json.loads(result.output)["series"][0]
        assert summary["rows_written"] == 4 and summary["skipped_future_release"] == 0
        assert ParquetRepository(tmp_path / "data").read_macro_observations().num_rows == 4

        latest = runner.invoke(
            app,
            ["data", "macro-latest", "--cutoff", "2015-04-01T00:00:00Z", "--json"],
        )
        assert latest.exit_code == 0, latest.output
        rows = {r["series_id"]: r for r in json.loads(latest.output)["series"]}
        assert rows["CPIAUCSL"]["latest_value"] == 102.0
        assert rows["CPIAUCSL"]["latest_observation_date"] == "2015-01-01"
        assert rows["CPIAUCSL"]["stale"] is False
        assert rows["GDP"]["latest_value"] is None and rows["GDP"]["stale"] is True
    finally:
        get_settings.cache_clear()


def test_fred_backfill_stops_after_provider_error(tmp_path, monkeypatch) -> None:
    from quant_system.ingestion.base import ProviderUnavailableError

    calls = []

    class Failing:
        def fetch_series(self, series, *, fetched_at_utc, run_id):
            calls.append(series.series_id)
            raise ProviderUnavailableError("FRED HTTP 400")

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUANT_FRED_API_KEY", "test-key")
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_fred_adapter",
        lambda settings, config: Failing(),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "fred-backfill"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1 and calls == ["GDP"]  # no further series, no retry loop
    assert "FRED HTTP 400" in result.output
