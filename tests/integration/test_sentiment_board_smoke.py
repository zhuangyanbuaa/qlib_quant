"""B3 smoke: fixture prices + COT fixture (fake transport) + manual CSV -> raw -> views -> CLI."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parents[1] / "unit"))

from test_sentiment_board import LAST, write_prices

from quant_system.cli import app
from quant_system.ingestion.cftc_cot import CftcCotAdapter
from quant_system.ingestion.surveys import parse_survey_csv
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures"
FETCHED = datetime(2026, 12, 19, 20, 0, tzinfo=UTC)


def test_sentiment_board_end_to_end(tmp_path, monkeypatch) -> None:
    repo = write_prices(tmp_path)
    page_rows = json.loads((FIXTURES / "cftc_cot" / "tff_page.json").read_text())
    calls = []

    def transport(url, params, timeout):
        calls.append(url)
        offset, limit = int(params["$offset"]), int(params["$limit"])
        return page_rows[offset : offset + limit]

    run_id = uuid4()
    for page in CftcCotAdapter(transport=transport).iter_pages(
        since=datetime(2026, 1, 1).date(), clock=lambda: FETCHED, run_id=run_id
    ):
        repo.write_survey_observations(
            page.observations, run_id=run_id, batch_id=f"cot-{page.page}"
        )
    run_id = uuid4()
    records = parse_survey_csv(
        (FIXTURES / "surveys" / "naaim_ok.csv").read_text(), "naaim",
        fetched_at_utc=FETCHED, run_id=run_id,
    )  # fmt: skip
    ParquetRepository(tmp_path).write_survey_observations(records, run_id=run_id, batch_id="n")

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["sentiment", "board", "--as-of", "2026-12-21T12:00:00Z"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    path = tmp_path / "reports" / "sentiment" / LAST.isoformat() / "board.json"
    board = json.loads(path.read_text())
    assert board["session"] == LAST.isoformat() and len(board["indicators"]) == 10
    assert {r["name"] for r in board["indicators"] if r["flags"]} == {"gex", "dix"}  # not seeded
    surveys = {s["series"]: s for s in board["surveys"]}
    assert surveys["COT_ES_LEV_NET"]["value"] is not None
    assert surveys["NAAIM_EXPOSURE"]["value"] == 81.0
    assert surveys["AAII_BULLISH"]["flags"] == ["missing"]
    assert board["cnn_fear_greed"] is None
