import json
from datetime import UTC, datetime

from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()


def add(tmp_path, monkeypatch, *extra, event_type="korea_exports", timezone="Asia/Seoul"):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        return runner.invoke(
            app,
            ["data", "add-event", "--type", event_type, "--date", "2027-01-01",
             "--title", "Korea exports Dec", "--timezone", timezone, *extra],
        )  # fmt: skip
    finally:
        get_settings.cache_clear()


def test_add_event_records_manual_entry(tmp_path, monkeypatch) -> None:
    result = add(tmp_path, monkeypatch, "--time", "09:00", "--note", "=1+1")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    repo = ParquetRepository(tmp_path / "data")
    row = repo.read_manual_events().to_pylist()[0]
    assert row["event_id"] == payload["event_id"] and row["local_time"] == "09:00"
    assert row["source"] == "manual" and row["source_version"] == "manual-events-v1"
    assert row["quality_flags"] == ["manual_entry"]
    assert row["available_at_utc"] == row["fetched_at_utc"]
    assert row["note"] == "=1+1"  # stored as data only


def test_add_event_rejects_bad_type_and_timezone(tmp_path, monkeypatch) -> None:
    assert add(tmp_path, monkeypatch, event_type="gdp").exit_code != 0
    assert add(tmp_path, monkeypatch, timezone="Mars/Base").exit_code != 0
    assert not (tmp_path / "data" / "raw" / "manual_events").exists()


def test_add_event_appends_and_cutoff_reads(tmp_path, monkeypatch) -> None:
    before = datetime.now(UTC)
    assert add(tmp_path, monkeypatch).exit_code == 0
    assert add(tmp_path, monkeypatch, "--note", "second").exit_code == 0
    repo = ParquetRepository(tmp_path / "data")
    assert repo.read_manual_events().num_rows == 2
    assert len(list(repo.manual_events_root.rglob("*.parquet"))) == 2
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        # also reachable without refresh_views(); an empty cutoff before entry reads nothing
        assert db.query_manual_events(cutoff_utc=before.replace(year=2000)).empty
        frame = db.query_manual_events(cutoff_utc=datetime.now(UTC))
        assert len(frame) == 2 and set(frame["event_type"]) == {"korea_exports"}
        assert db.query_manual_events(
            cutoff_utc=datetime.now(UTC), event_types=("other",)
        ).empty
