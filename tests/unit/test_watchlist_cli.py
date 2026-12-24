import json
from datetime import date
from pathlib import Path

from test_price_decision_cutoff import seed_smoke_prices
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.settings import Settings
from quant_system.storage.parquet import ParquetRepository


def test_decision_watchlist_cli_writes_report(tmp_path, monkeypatch):
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    seed_smoke_prices(ParquetRepository(settings.resolved_data_dir))
    monkeypatch.setattr("quant_system.cli.get_settings", lambda: settings)
    result = CliRunner().invoke(app, ["decision", "watchlist", "--date", "2026-06-30"])
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout)
    report = json.loads(Path(out["json"]).read_text())
    assert Path(out["json"]).name == "watchlist.json"
    assert report["metadata"]["as_of_session"] == date(2026, 6, 30).isoformat()
    assert out["counts"] == report["counts"] and out["counts"]["ok"] >= 3  # AAPL, SPY, QQQ
    assert out["counts"]["no_mapping"] > 0
