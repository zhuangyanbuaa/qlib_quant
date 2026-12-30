"""Macro board (D-M1..D-M6): hand-written vintages -> Parquet -> DuckDB -> macro.json."""

import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from quant_system.board import macro
from quant_system.cli import app
from quant_system.domain.models import MacroObservation
from quant_system.ingestion.fred import load_macro_source_settings
from quant_system.operations.info_refresh import STEPS
from quant_system.settings import PROJECT_ROOT, get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

CONFIG = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
RELEASED = datetime(2026, 12, 11, 13, 30, tzinfo=UTC)
CUTOFF = datetime(2026, 12, 18, 22, 0, tzinfo=UTC)


def obs(series_id, day, value, released=RELEASED, flags=()) -> MacroObservation:
    return MacroObservation(
        series_id=series_id, observation_date=date.fromisoformat(day), value=value,
        units="u", released_at_utc=released, source="fred", source_version="t-1",
        fetched_at_utc=released, available_at_utc=released, ingestion_run_id=uuid4(),
        quality_flags=flags,
    )  # fmt: skip


def store(root, records) -> ParquetRepository:
    repo = ParquetRepository(root)
    for record in records:
        run_id = record.ingestion_run_id
        repo.write_macro_observations([record], run_id=run_id)
    return repo


def board(root, records, cutoff=CUTOFF) -> dict:
    repo = store(root, records)
    with DuckDBAnalytics(root / "db" / "a.duckdb", repo.daily_prices_root) as db:
        result = macro.build_board(db, CONFIG, cutoff=cutoff)
    written = macro.write_board(result, root / "reports")
    assert written == root / "reports" / "macro" / result["session"] / "macro.json"
    return json.loads(written.read_text())


def by_key(result) -> dict:
    return {item["key"]: item for item in result["series"]}


def test_calculations_and_units(tmp_path) -> None:
    result = board(
        tmp_path,
        [
            obs("CPIAUCNS", "2025-10-01", 200.0),
            obs("CPIAUCNS", "2025-11-01", 200.0),
            obs("CPIAUCNS", "2026-10-01", 204.0),
            obs("CPIAUCNS", "2026-11-01", 206.0, flags=("inferred",)),
            obs("CPIAUCSL", "2026-09-01", 100.0),
            obs("CPIAUCSL", "2026-10-01", 101.0),
            obs("CPIAUCSL", "2026-11-01", 103.02),
            obs("PAYEMS", "2026-09-01", 159000.0),
            obs("PAYEMS", "2026-10-01", 159100.0),
            obs("PAYEMS", "2026-11-01", 159350.0),
            obs("UNRATE", "2026-10-01", 4.1),
            obs("UNRATE", "2026-11-01", 4.3),
            obs("DFII10", "2026-12-15", 1.80),
            obs("DFII10", "2026-12-16", None),
            obs("DFII10", "2026-12-17", 1.85),
            obs("DFII10", "2026-12-18", None),
        ],
    )
    rows = by_key(result)
    assert [item["key"] for item in result["series"]] == [m[0] for m in macro.METRICS]
    assert result["session"] == "2026-12-18"
    assert result["missing"] == ["core_pce_yoy", "core_pce_mom"]

    cpi = rows["cpi_yoy"]
    assert cpi["value"] == pytest.approx(3.0) and cpi["previous_value"] == pytest.approx(2.0)
    assert cpi["change"] == pytest.approx(1.0) and cpi["units"] == "%"
    assert (cpi["period"], cpi["released_date"]) == ("2026-11-01", "2026-12-11")
    assert (cpi["source"], cpi["source_version"], cpi["flags"]) == ("fred", "t-1", ["inferred"])
    assert cpi["fetched_at_utc"] == RELEASED.isoformat()
    assert [p["period"] for p in cpi["points"]] == ["2026-10-01", "2026-11-01"]
    mom = rows["cpi_mom"]
    assert mom["value"] == pytest.approx(2.0) and mom["previous_value"] == pytest.approx(1.0)
    jobs = rows["payrolls_change"]
    assert (jobs["value"], jobs["previous_value"], jobs["change"]) == (25.0, 10.0, 15.0)
    assert jobs["units"] == "万人"
    assert rows["unemployment"]["value"] == 4.3
    assert rows["unemployment"]["change"] == pytest.approx(0.2)
    real = rows["real_10y"]  # previous is the previous valued day; holidays are not "missing"
    assert (real["value"], real["previous_value"], real["period"]) == (1.85, 1.80, "2026-12-17")
    assert real["flags"] == []


@pytest.mark.parametrize("gap", ["absent", "null"])
def test_missing_month_never_uses_a_neighbour(tmp_path, gap) -> None:
    records = [
        obs("CPIAUCNS", "2025-10-01", 200.0),
        obs("CPIAUCNS", "2026-11-01", 206.0),  # no 2025-11 base
        obs("CPIAUCSL", "2026-09-01", 100.0),
        obs("CPIAUCSL", "2026-11-01", 102.0),  # no 2026-10
        obs("PAYEMS", "2026-09-01", 159000.0),
        obs("PAYEMS", "2026-11-01", 159100.0),
        obs("UNRATE", "2026-09-01", 4.0),
        obs("UNRATE", "2026-11-01", 4.2),
        obs("PCEPILFE", "2025-11-01", 0.0),  # zero divisor
        obs("PCEPILFE", "2026-10-01", 0.0),
        obs("PCEPILFE", "2026-11-01", 120.0),
    ]
    if gap == "null":
        records += [
            obs("CPIAUCNS", "2025-11-01", None),
            obs("CPIAUCSL", "2026-10-01", None),
            obs("PAYEMS", "2026-10-01", None),
            obs("UNRATE", "2026-10-01", None),
        ]
    rows = by_key(board(tmp_path, records))
    for key in ("cpi_yoy", "cpi_mom", "payrolls_change", "core_pce_yoy", "core_pce_mom"):
        assert (rows[key]["value"], rows[key]["change"]) == (None, None), key
        assert rows[key]["period"] == "2026-11-01", key  # no fallback to an earlier month
    unemployment = rows["unemployment"]
    assert (unemployment["value"], unemployment["previous_value"]) == (4.2, None)
    assert unemployment["change"] is None


def test_released_date_is_the_new_york_date(tmp_path) -> None:
    released = datetime(2026, 12, 18, 2, 0, tzinfo=UTC)  # still 12-17 in New York
    rows = by_key(board(tmp_path, [obs("UNRATE", "2026-11-01", 4.3, released=released)]))
    assert rows["unemployment"]["released_date"] == "2026-12-17"


def test_null_latest_month_is_flagged_for_monthly_series_only(tmp_path) -> None:
    rows = by_key(
        board(
            tmp_path,
            [
                obs("UNRATE", "2026-10-01", 4.1),
                obs("UNRATE", "2026-11-01", None),
                obs("DFII10", "2026-12-17", 1.85),
                obs("DFII10", "2026-12-18", None),
            ],
        )
    )
    assert rows["unemployment"]["flags"] == ["latest_period_missing"]
    assert rows["unemployment"]["period"] == "2026-10-01"
    assert rows["real_10y"]["flags"] == []


def test_cutoff_hides_later_revisions_and_releases(tmp_path) -> None:
    later = RELEASED + timedelta(days=30)
    records = [
        obs("UNRATE", "2026-11-01", 4.3),
        obs("UNRATE", "2026-11-01", 4.4, released=later),
    ]
    assert by_key(board(tmp_path, records))["unemployment"]["value"] == 4.3
    assert by_key(board(tmp_path, [], later))["unemployment"]["value"] == 4.4
    before = board(tmp_path, [], RELEASED - timedelta(seconds=1))
    assert by_key(before)["unemployment"]["value"] is None
    assert len(before["missing"]) == 7


@pytest.mark.parametrize(("series_id", "key", "days"), [
    ("UNRATE", "unemployment", 45), ("DFII10", "real_10y", 10),
])  # fmt: skip
def test_stale_boundary(tmp_path, series_id, key, days) -> None:
    edge = RELEASED + timedelta(days=days)
    rows = board(tmp_path, [obs(series_id, "2026-11-01", 1.0)], edge)
    assert by_key(rows)[key]["stale"] is False
    assert by_key(board(tmp_path, [], edge + timedelta(seconds=1)))[key]["stale"] is True


def test_points_are_capped(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    for series_id, dates in (
        ("UNRATE", [date(2024, 1, 1).replace(year=2024 + i // 12, month=i % 12 + 1)
                    for i in range(30)]),
        ("DFII10", [date(2026, 1, 1) + timedelta(days=i) for i in range(260)]),
    ):  # fmt: skip
        run_id = uuid4()
        records = [
            obs(series_id, day.isoformat(), 1.0).model_copy(update={"ingestion_run_id": run_id})
            for day in dates
        ]
        repo.write_macro_observations(records, run_id=run_id)
    rows = by_key(board(tmp_path, []))
    assert len(rows["unemployment"]["points"]) == 24
    assert len(rows["real_10y"]["points"]) == 250


def test_empty_store_writes_valid_json(tmp_path) -> None:
    result = board(tmp_path, [])
    assert result["missing"] == [m[0] for m in macro.METRICS]
    assert all(r["value"] is None and r["points"] == [] for r in result["series"])
    with pytest.raises(ValueError, match="timezone-aware"):
        macro.build_board(None, CONFIG, cutoff=datetime(2026, 12, 18))


def test_refresh_step_and_cli(tmp_path, monkeypatch) -> None:
    boards = [step.name for step in STEPS if step.phase == "boards"]
    assert boards.index("macro_board") == boards.index("events_calendar") + 1
    store(tmp_path, [obs("UNRATE", "2026-11-01", 4.3)])
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        cli = CliRunner().invoke(app, ["data", "macro-board", "--as-of", "2026-12-18T22:00:00Z"])
    finally:
        get_settings.cache_clear()
    assert cli.exit_code == 0, cli.output
    payload = json.loads(cli.output)
    assert "unemployment" not in payload["missing"] and "status" not in payload
    assert payload["json"].endswith("reports/macro/2026-12-18/macro.json")
