import json
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.cftc_cot import (
    COT_URL,
    CftcCotAdapter,
    load_cftc_cot_settings,
    resume_since,
)
from quant_system.ingestion.factory import build_cftc_cot_adapter as real_build
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

ROOT = Path(__file__).parents[2]
FIXTURE = json.loads((ROOT / "tests/fixtures/cftc_cot/tff_page.json").read_text())
FETCHED = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
runner = CliRunner()


def fixture_transport(calls):
    def transport(url, params, timeout):
        calls.append((url, dict(params)))
        offset, limit = int(params["$offset"]), int(params["$limit"])
        return FIXTURE[offset : offset + limit]

    return transport


def test_request_shape_and_paging() -> None:
    calls = []
    adapter = CftcCotAdapter(page_limit=3, transport=fixture_transport(calls))
    pages = list(
        adapter.iter_pages(since=date(2016, 12, 20), fetched_at_utc=FETCHED, run_id=uuid4())
    )
    assert [len(p.observations) for p in pages] == [9, 3]  # 3 rows x 3 series, then 1 row
    url, first = calls[0]
    assert url == COT_URL == "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
    assert first["$where"] == (
        "cftc_contract_market_code in ('13874A', '1170E1') AND "
        "report_date_as_yyyy_mm_dd >= '2016-12-20T00:00:00.000'"
    )
    assert first["$order"] == "report_date_as_yyyy_mm_dd, cftc_contract_market_code"
    assert [(c[1]["$limit"], c[1]["$offset"]) for c in calls] == [("3", "0"), ("3", "3")]


def test_series_values_and_metadata() -> None:
    adapter = CftcCotAdapter(transport=fixture_transport([]))
    (page,) = adapter.iter_pages(since=date(2026, 1, 1), fetched_at_utc=FETCHED, run_id=uuid4())
    got = {(o.series_id, o.observation_date): o for o in page.observations}
    d = date(2026, 12, 15)
    assert got["COT_ES_LEV_NET", d].value == -80000
    assert got["COT_ES_LEV_NET_PCT_OI", d].value == pytest.approx(-80000 / 2100000 * 100)
    assert got["COT_ES_AM_NET", d].value == 620000
    assert got["COT_VIX_LEV_NET", d].value == -30000
    assert got["COT_VIX_LEV_NET_PCT_OI", d].value == pytest.approx(-30000 / 310000 * 100)
    assert got["COT_VIX_AM_NET", d].value == 22000
    assert len(got) == 12
    sample = got["COT_ES_LEV_NET", d]
    assert (sample.source, sample.source_version) == ("cftc", "cftc-cot-tff-v1")
    assert sample.available_at_utc == sample.fetched_at_utc == FETCHED


def test_future_report_date_skipped_and_bad_row_rejected() -> None:
    future = dict(FIXTURE[0], report_date_as_yyyy_mm_dd="2026-12-22T00:00:00.000")
    adapter = CftcCotAdapter(transport=lambda *a: [future, FIXTURE[1]])
    (page,) = adapter.iter_pages(since=date(2026, 1, 1), fetched_at_utc=FETCHED, run_id=uuid4())
    assert page.skipped_future == 1 and len(page.observations) == 3
    broken = {k: v for k, v in FIXTURE[0].items() if k != "open_interest_all"}
    with pytest.raises(ProviderError):
        list(CftcCotAdapter(transport=lambda *a: [broken]).iter_pages(
            since=date(2026, 1, 1), fetched_at_utc=FETCHED, run_id=uuid4()))


def test_resume_and_config() -> None:
    today = date(2026, 12, 20)
    kwargs = {"today": today, "lookback_days": 3650, "overlap_days": 21}
    assert resume_since(None, **kwargs) == date(2016, 12, 22)
    assert resume_since(date(2026, 12, 15), **kwargs) == date(2026, 11, 24)
    settings = load_cftc_cot_settings(ROOT / "configs/sources/cftc_cot.yaml")
    assert (settings.calls_per_minute, settings.daily_call_budget) == (10, 20)
    assert (settings.first_run_lookback_days, settings.overlap_days) == (3650, 21)


def _store(tmp_path, fetched):
    repo = ParquetRepository(tmp_path / "data")
    adapter = CftcCotAdapter(transport=fixture_transport([]))
    run_id = uuid4()
    for page in adapter.iter_pages(since=date(2026, 1, 1), fetched_at_utc=fetched, run_id=run_id):
        repo.write_survey_observations(page.observations, run_id=run_id, batch_id=f"p{page.page}")
    return repo


def test_cutoff_visibility_and_refetch_dedup(tmp_path) -> None:
    _store(tmp_path, FETCHED)
    _store(tmp_path, datetime(2026, 12, 22, 20, 0, tzinfo=UTC))  # re-fetch of the same rows
    db = DuckDBAnalytics(tmp_path / "db.duckdb", tmp_path / "data/raw/prices")
    db.refresh_macro_views()
    assert db.query_survey_observations(cutoff_utc=datetime(2026, 12, 14, 23, tzinfo=UTC)).empty
    seen = db.query_survey_observations(cutoff_utc=datetime(2026, 12, 21, 23, tzinfo=UTC))
    assert len(seen) == 12  # 2 dates x 6 series, one row each
    assert set(seen["fetched_at_utc"]) == {FETCHED}
    later = db.query_survey_observations(cutoff_utc=datetime(2026, 12, 23, tzinfo=UTC))
    assert len(later) == 12
    assert set(later["fetched_at_utc"]) == {datetime(2026, 12, 22, 20, 0, tzinfo=UTC)}
    only = db.query_survey_observations(
        cutoff_utc=datetime(2026, 12, 23, tzinfo=UTC), series_ids=("COT_ES_LEV_NET",)
    )
    assert set(only["series_id"]) == {"COT_ES_LEV_NET"}


def test_cli_fetches_and_resumes(tmp_path, monkeypatch) -> None:
    calls = []
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_cftc_cot_adapter",
        lambda settings, config: real_build(settings, config, transport=fixture_transport(calls)),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "cftc-cot"])
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["rows"] == 12
        assert ParquetRepository(tmp_path / "data").read_survey_observations().num_rows == 12
        again = runner.invoke(app, ["data", "cftc-cot"])
        assert again.exit_code == 0, again.output
        assert "2026-11-24T00:00:00.000" in calls[-1][1]["$where"]  # 2026-12-15 - 21 days
    finally:
        get_settings.cache_clear()
