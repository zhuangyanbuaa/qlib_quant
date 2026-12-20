"""B1.3 smoke: fixtures -> adapters (fake transport) -> raw -> views -> events calendar CLI."""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from typer.testing import CliRunner

sys.path.insert(0, str(Path(__file__).parents[1] / "unit"))

from events_calendar_helpers import (
    FIXTURES,
    write_earnings,
    write_fred,
    write_manual,
)

from quant_system.cli import app
from quant_system.ingestion.federal_register import (
    FederalRegisterAdapter,
    FederalRegisterQuery,
)
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository


def test_events_calendar_end_to_end(tmp_path, monkeypatch) -> None:
    repo = ParquetRepository(tmp_path)
    write_fred(repo, datetime(2026, 12, 18, 12, 0, tzinfo=UTC))
    write_earnings(repo, datetime(2026, 12, 18, 12, 0, tzinfo=UTC))
    write_manual(repo, available=datetime(2026, 12, 18, 12, 0, tzinfo=UTC))
    pages = [json.loads((FIXTURES / "federal_register" / n).read_text())
             for n in ("page1.json", "page2.json")]  # fmt: skip
    calls = []

    def transport(url, params, timeout):
        calls.append(url)
        return pages[len(calls) - 1]

    run_id = uuid4()
    query = FederalRegisterQuery("bis_all", agencies=("industry-and-security-bureau",))
    for page in FederalRegisterAdapter(transport=transport).iter_pages(
        query, since=datetime(2026, 1, 1).date(),
        fetched_at_utc=datetime(2026, 12, 18, 12, 0, tzinfo=UTC), run_id=run_id,
    ):  # fmt: skip
        repo.write_federal_register_documents(
            page.documents, run_id=run_id, batch_id=f"fr-p{page.page}"
        )

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["events", "calendar", "--as-of", "2026-12-18T22:00:00Z"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    out = tmp_path / "reports" / "events" / "2026-12-18"
    payload = json.loads((out / "calendar.json").read_text())
    ics = (out / "calendar.ics").read_bytes().decode()
    top_level = {"fred_release_dates", "earnings_calendar", "manual_events", "federal_register"}
    assert not top_level & set(payload["missing_sources"])
    assert payload["recent_federal_register"]["rows"]
    assert ics.count("BEGIN:VEVENT") >= 4 and "\r\n" in ics
