"""B6 agent entry (D-I16), due list and industry board (D-I18)."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.ingestion.industry.registry import load_industry_registry
from quant_system.operations import info_sources
from quant_system.settings import Settings, get_settings
from quant_system.storage.parquet import ParquetRepository

NOW = datetime(2026, 12, 20, 22, tzinfo=UTC)


def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path)


def entry(series="taiwan_export_orders", end="2026-11-30", value=60.0, **extra):
    config = load_industry_registry(info_sources.INDUSTRY_CONFIG_PATH).get(series)
    return {
        "series_id": series, "period_end": end, "value": value, "units": config.units,
        "source_url": f"https://{config.allowed_hosts[0]}/page", "source_locator": "table 1",
    } | extra  # fmt: skip


def load(tmp_path, *entries, at=NOW, confirm=()):
    return info_sources.industry_import(
        settings(tmp_path),
        json.dumps({"observations": list(entries)}),
        confirm=confirm,
        now_utc=at,
    )


def rows(tmp_path):
    return ParquetRepository(tmp_path).read_industry_observations().to_pylist()


def board(tmp_path, at=NOW):
    result = info_sources.industry_board(settings(tmp_path), now_utc=at)
    payload = json.loads(Path(result["json"]).read_text())
    return {item["series_id"]: item for item in payload["series"]}, payload


@pytest.mark.parametrize(
    "bad",
    [
        entry(series="semi_sales_3mma", value=70.0, units="usd"),
        entry(end="2026-11-29"),  # not a month end
        entry(end="2026-12-31"),  # future
        entry(source_url="http://www.moea.gov.tw/x"),
        entry(source_url="https://moea.gov.tw/x"),
        entry(source_url="https://www.moea.gov.tw.evil.test/x"),
        entry(source_url="https://www.moea.gov.tw@evil.test/x"),
        entry(source_locator=""),
        entry(source_locator="x" * 201),
        entry(value=5000.0),
        entry(value="60"),
        entry(published_date="2027-01-01"),
        entry(extra_field=1),
        entry(series="korea_chip_exports_20d", end="2026-11-30", value=20.0),
        {**entry(), "series_id": "tsmc_monthly_revenue", "units": "thousand_twd"},
        {**entry(), "series_id": "made_up"},
        entry(),  # duplicate of the good entry below
    ],
)
def test_one_bad_entry_rejects_the_whole_file(tmp_path, bad):
    result = load(tmp_path, entry(), bad)
    assert result["status"] == "INVALID" and result["errors"]
    assert rows(tmp_path) == []


def test_korea_20th_and_future_guidance_are_accepted(tmp_path):
    result = load(
        tmp_path,
        entry("korea_chip_exports_20d", "2026-12-20", 20.0),
        entry("capex_guidance_low_msft", "2027-06-30", 100.0),
    )
    assert result["status"] == "SUCCESS" and result["rows_written"] == 2


def test_repeat_import_writes_nothing_and_updates_last_checked(tmp_path):
    assert load(tmp_path, entry())["rows_written"] == 1
    later = NOW + timedelta(days=1)
    again = load(tmp_path, entry(), at=later)
    assert (again["rows_written"], again["unchanged"]) == (0, 1)
    assert len(rows(tmp_path)) == 1 and rows(tmp_path)[0]["quality_flags"] == ["agent_entry"]
    assert board(tmp_path, later)[0]["taiwan_export_orders"]["last_checked_utc"] == (
        later.isoformat()
    )


def test_unconfirmed_outlier_writes_nothing_and_confirm_releases_only_the_named(tmp_path):
    load(tmp_path, entry(end="2026-09-30"), entry("semi_sales_3mma", "2026-09-30", 60.0))
    batch = (
        entry(end="2026-10-31", value=200.0),
        entry("semi_sales_3mma", "2026-10-31", 200.0),
        entry("gev_gas_backlog_gw", "2026-09-30", 40.0),
    )
    held = load(tmp_path, *batch)
    assert held["status"] == "NEEDS_REVIEW" and len(rows(tmp_path)) == 2
    assert [r["confirm"] for r in held["needs_review"]] == [
        "semi_sales_3mma:2026-10-31",
        "taiwan_export_orders:2026-10-31",
    ]
    one = load(tmp_path, *batch, confirm=("semi_sales_3mma:2026-10-31",))
    assert [r["confirm"] for r in one["needs_review"]] == ["taiwan_export_orders:2026-10-31"]
    assert len(rows(tmp_path)) == 2
    done = load(tmp_path, *batch, confirm=tuple(r["confirm"] for r in held["needs_review"]))
    assert done["rows_written"] == 3
    flags = {(r["series_id"], r["period_end"]): r["quality_flags"] for r in rows(tmp_path)}
    assert flags["semi_sales_3mma", date(2026, 10, 31)] == ["agent_entry", "user_confirmed"]
    assert flags["gev_gas_backlog_gw", date(2026, 9, 30)] == ["agent_entry"]


def test_changed_value_of_a_non_revisable_period_needs_review(tmp_path):
    load(tmp_path, entry("gev_gas_backlog_gw", "2026-09-30", 40.0))
    held = load(tmp_path, entry("gev_gas_backlog_gw", "2026-09-30", 41.0))
    assert held["needs_review"][0]["reason"] == "non_revisable_change"
    assert len(rows(tmp_path)) == 1
    assert load(tmp_path, entry("gev_gas_backlog_gw", "2026-09-30", 40.0))["status"] == "SUCCESS"
    assert load(tmp_path, entry(), confirm=("taiwan_export_orders:2020-01-31",))["status"] == (
        "INVALID"
    )


def test_due_lists_never_entered_and_stale_agent_series(tmp_path):
    load(tmp_path, entry(), entry("semi_sales_3mma", "2026-08-31", 60.0))
    due = {r["series_id"]: r for r in info_sources.industry_due(
        settings(tmp_path), now_utc=NOW)["due"]}  # fmt: skip
    assert "taiwan_export_orders" not in due and "tsmc_monthly_revenue" not in due
    assert due["semi_sales_3mma"]["reason"] == "stale"
    assert due["gev_gas_backlog_gw"]["reason"] == "never_entered"
    assert due["gev_gas_backlog_gw"]["allowed_hosts"] == ["www.gevernova.com"]


def test_board_values_year_on_year_staleness_and_cutoff(tmp_path):
    load(
        tmp_path,
        entry(end="2025-11-30", value=50.0),
        entry(end="2026-10-31", value=55.0),
        entry(end="2026-11-30", value=60.0),
    )
    later = NOW + timedelta(days=2)
    load(tmp_path, entry(end="2026-11-30", value=62.0), at=later)
    series, payload = board(tmp_path)
    row = series["taiwan_export_orders"]
    assert (row["value"], row["previous_value"], row["change"]) == (60.0, 55.0, 5.0)
    assert row["year_on_year"] == pytest.approx(0.2) and row["stale"] is False
    assert [p["value"] for p in row["points"]] == [50.0, 55.0, 60.0]
    assert series["semi_sales_3mma"]["value"] is None
    assert "semi_sales_3mma" in payload["missing"]
    assert board(tmp_path, later)[0]["taiwan_export_orders"]["value"] == 62.0
    assert board(tmp_path, NOW - timedelta(seconds=1))[0]["taiwan_export_orders"]["value"] is None
    stale = board(tmp_path, NOW + timedelta(days=90))[0]["taiwan_export_orders"]
    assert stale["stale"] is True


def test_year_on_year_is_empty_without_the_same_period_a_year_earlier(tmp_path):
    load(tmp_path, entry(end="2025-10-31", value=50.0), entry(end="2026-11-30", value=60.0))
    assert board(tmp_path)[0]["taiwan_export_orders"]["year_on_year"] is None


def test_board_keeps_the_last_24_points(tmp_path):
    ends = [date(2024 + m // 12, m % 12 + 1, 1) - timedelta(days=1) for m in range(1, 31)]
    load(tmp_path, *(entry(end=d.isoformat(), value=60.0 + i) for i, d in enumerate(ends)))
    points = board(tmp_path)[0]["taiwan_export_orders"]["points"]
    assert len(points) == 24 and points[-1]["period_end"] == ends[-1].isoformat()


def test_cli_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    path = tmp_path / "in.json"

    def run(*items):
        path.write_text(json.dumps({"observations": list(items)}))
        return CliRunner().invoke(app, ["data", "import-industry", "--file", str(path)])

    try:
        good = run(entry("gev_gas_backlog_gw", "2026-06-30", 40.0))
        assert good.exit_code == 0, good.output
        assert run(entry("gev_gas_backlog_gw", "2026-06-30", 41.0)).exit_code == 2
        assert run(entry(value=-1.0)).exit_code == 1
        due = CliRunner().invoke(app, ["industry", "due"])
        assert due.exit_code == 0 and "www.gevernova.com" in due.output
        assert CliRunner().invoke(app, ["industry", "board"]).exit_code == 0
    finally:
        get_settings.cache_clear()
