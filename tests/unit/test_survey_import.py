from datetime import UTC, date, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.domain.models import SurveyObservation
from quant_system.ingestion.surveys import parse_survey_csv
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures" / "surveys"
NOW = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
runner = CliRunner()


def parse(text, kind):
    return parse_survey_csv(text, kind, fetched_at_utc=NOW, run_id=uuid4())


def test_naaim_and_aaii_fixtures_parse() -> None:
    naaim = parse((FIXTURES / "naaim_ok.csv").read_text(), "naaim")
    assert [(r.series_id, r.value) for r in naaim] == [
        ("NAAIM_EXPOSURE", 72.5), ("NAAIM_EXPOSURE", 81.0)
    ]
    aaii = parse((FIXTURES / "aaii_ok.csv").read_text(), "aaii")
    assert len(aaii) == 6
    first = {r.series_id: r.value for r in aaii if r.observation_date.day == 10}
    assert first == {"AAII_BULLISH": 0.4, "AAII_NEUTRAL": 0.3, "AAII_BEARISH": 0.3}  # percents
    second = {r.series_id: r.value for r in aaii if r.observation_date.day == 17}
    assert second["AAII_BEARISH"] == 0.40  # fractions kept
    for r in (*naaim, *aaii):
        assert (r.source, r.source_version) == ("manual", "survey-manual-v1")
        assert r.quality_flags == ("manual_transcription",)
        assert r.available_at_utc == r.fetched_at_utc == NOW


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("naaim", "date,exposure\n2030-01-01,80\n"),
        ("naaim", "date,exposure\n2026-12-10,250\n"),
        ("naaim", "date,exposure\n2026-12-10,abc\n"),
        ("naaim", "date,value\n2026-12-10,5\n"),
        ("naaim", "date,exposure\n2026-12-10,5\n2026-12-10,6\n"),
        ("naaim", "date,exposure\n"),
        ("aaii", "date,bullish,neutral,bearish\n2026-12-10,120,-10,-10\n"),
        ("aaii", "date,bullish,neutral,bearish\n2026-12-10,0.5,0.3,0.3\n"),
        ("aaii", "date,bullish,neutral,bearish\n2026-12-10,40,30,20\n"),
    ],
)
def test_invalid_input_rejected(kind, text) -> None:
    with pytest.raises(ValueError):
        parse(text, kind)


def test_import_date_is_new_york_date() -> None:
    # 2026-12-21 03:00 UTC is still 2026-12-20 in New York
    late = datetime(2026, 12, 21, 3, tzinfo=UTC)
    kwargs = {"fetched_at_utc": late, "run_id": uuid4()}
    assert len(parse_survey_csv("date,exposure\n2026-12-20,5\n", "naaim", **kwargs)) == 1
    with pytest.raises(ValueError):
        parse_survey_csv("date,exposure\n2026-12-21,5\n", "naaim", **kwargs)


def invoke(tmp_path, monkeypatch, kind, name):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        args = ["data", "import-survey", "--kind", kind, "--file", str(FIXTURES / name)]
        return runner.invoke(app, args)
    finally:
        get_settings.cache_clear()


def test_cli_rejects_whole_file_and_writes_nothing(tmp_path, monkeypatch) -> None:
    for kind, name in (("naaim", "naaim_future.csv"), ("aaii", "aaii_bad.csv")):
        result = invoke(tmp_path, monkeypatch, kind, name)
        assert result.exit_code != 0
        assert ParquetRepository(tmp_path / "data").read_survey_observations().num_rows == 0


def test_cli_import_and_reader(tmp_path, monkeypatch) -> None:
    assert invoke(tmp_path, monkeypatch, "naaim", "naaim_ok.csv").exit_code == 0
    assert invoke(tmp_path, monkeypatch, "naaim", "naaim_ok.csv").exit_code == 0  # re-import
    assert invoke(tmp_path, monkeypatch, "aaii", "aaii_ok.csv").exit_code == 0
    repo = ParquetRepository(tmp_path / "data")
    assert repo.read_survey_observations().num_rows == 2 * 2 + 6  # append-only
    db = DuckDBAnalytics(tmp_path / "db.duckdb", tmp_path / "data/raw/prices")
    db.refresh_macro_views()
    now = datetime.now(UTC)
    frame = db.query_survey_observations(cutoff_utc=now)
    assert len(frame) == 2 + 6  # re-import deduped
    assert db.query_survey_observations(cutoff_utc=datetime(2020, 1, 1, tzinfo=UTC)).empty


def test_reader_ignores_observation_dates_after_cutoff_ny_date(tmp_path) -> None:
    repo = ParquetRepository(tmp_path / "data")
    run_id = uuid4()
    fetched = datetime(2026, 12, 12, 15, tzinfo=UTC)
    # A future-dated row cannot come through the importer; build it directly.
    records = [
        SurveyObservation(
            source="manual", source_version="survey-manual-v1", fetched_at_utc=fetched,
            available_at_utc=fetched, ingestion_run_id=run_id,
            quality_flags=("manual_transcription",), series_id="NAAIM_EXPOSURE",
            observation_date=observed, value=5.0, units="percent_exposure",
        )
        for observed in (date(2026, 12, 10), date(2026, 12, 18))
    ]  # fmt: skip
    repo.write_survey_observations(records, run_id=run_id, batch_id="t")
    db = DuckDBAnalytics(tmp_path / "db.duckdb", tmp_path / "data/raw/prices")
    db.refresh_macro_views()
    seen = db.query_survey_observations(cutoff_utc=datetime(2026, 12, 13, tzinfo=UTC))
    assert [d.date().isoformat() for d in seen["observation_date"]] == ["2026-12-10"]
