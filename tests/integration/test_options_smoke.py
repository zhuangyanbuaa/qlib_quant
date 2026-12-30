"""B5 smoke: fake Ticker -> adapter -> raw Parquet -> view -> metrics -> CLI -> options.json."""

import json
import sys
from datetime import date
from pathlib import Path
from uuid import uuid4

from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parents[1] / "unit"))

from test_options_adapter import FETCH, SESSION, make_adapter

from quant_system.cli import app
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository


def test_options_board_end_to_end(tmp_path, monkeypatch) -> None:
    run_id = uuid4()
    snapshot = make_adapter().fetch_snapshot(
        ("NVDA", "MU"), started_at_utc=FETCH, clock=lambda: FETCH, run_id=run_id,
        earnings_dates={"NVDA": date(2027, 2, 3)},
    )  # fmt: skip
    assert not snapshot.errors and snapshot.stopped is None
    repo = ParquetRepository(tmp_path)
    repo.write_option_quotes(snapshot.quotes, run_id=run_id)
    repo.write_option_fetch_runs(snapshot.runs, run_id=run_id)

    with DuckDBAnalytics(tmp_path / "db" / "v.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        assert not db.query_option_quotes(cutoff_utc=FETCH).empty

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(
            app, ["options", "board", "--as-of", "2027-01-04T23:00:00Z"]
        )
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    path = tmp_path / "reports" / "options" / SESSION.isoformat() / "options.json"
    report = json.loads(path.read_text(), parse_constant=lambda c: (_ for _ in ()).throw(
        AssertionError(c)
    ))
    assert report["session"] == SESSION.isoformat()
    rows = {r["symbol"]: r for r in report["rows"]}
    assert set(rows) == {"NVDA", "MU"}
    nvda = rows["NVDA"]
    assert nvda["atm_iv"] == 0.4 and nvda["quote_session"] == SESSION.isoformat()
    assert nvda["earnings_date"] == "2027-02-03" and nvda["post_earnings_expiry"] == "2027-02-05"
    assert nvda["implied_move_pct"] is not None and nvda["implied_move_pct"] > 0
    assert "quote_time_unverified" in nvda["flags"] and "insufficient_history" in nvda["flags"]
    assert rows["MU"]["implied_move_pct"] is None
