import json
from dataclasses import replace
from datetime import UTC, date, datetime, time

import pytest
from events_calendar_helpers import (
    FROZEN_NOW,
    STALE,
    WRITTEN,
    days_before,
    write_earnings,
    write_fred,
    write_manual,
)
from typer.testing import CliRunner

import quant_system.cli as cli_module
from quant_system.cli import app
from quant_system.events.calendar import build_calendar, report_session
from quant_system.events.fomc import load_fomc_calendar
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()
FOMC = load_fomc_calendar()


def build(tmp_path, cutoff, fomc=FOMC):
    repo = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        return build_calendar(db, cutoff=cutoff, fomc=fomc, stale=STALE)


def kinds(payload, window="1_month"):
    return {row["kind"] for row in payload["windows"][window]["rows"]}


def seed(tmp_path):
    repo = ParquetRepository(tmp_path)
    write_fred(repo)
    write_earnings(repo)
    write_manual(repo)
    return repo


def test_snapshots_written_before_cutoff_appear(tmp_path) -> None:
    seed(tmp_path)
    payload = build(tmp_path, FROZEN_NOW)
    assert {"macro_release", "earnings", "manual", "option_expiration"} <= kinds(payload)
    assert "federal_register" in payload["missing_sources"]
    assert "fred_release_dates" not in payload["missing_sources"]
    assert payload["session"] == "2026-12-18"


def test_as_of_before_writes_hides_them_without_error(tmp_path) -> None:
    seed(tmp_path)
    payload = build(tmp_path, datetime(2026, 12, 18, 21, 0, tzinfo=UTC))
    assert not {"macro_release", "earnings", "manual"} & kinds(payload)
    assert {
        "fred_release_dates", "earnings_calendar", "manual_events", "federal_register",
    } <= set(payload["missing_sources"])  # fmt: skip


def test_cli_default_as_of_is_run_time(tmp_path, monkeypatch) -> None:
    seed(tmp_path)

    monkeypatch.setattr(cli_module, "_utc_now", lambda: FROZEN_NOW)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["events", "calendar"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    path = tmp_path / "reports" / "events" / "2026-12-18" / "calendar.json"
    payload = json.loads(path.read_text())
    assert payload["cutoff_utc"] == "2026-12-18T22:00:00+00:00"
    assert "earnings" in kinds(payload)
    assert (path.parent / "calendar.ics").exists()


def test_cli_as_of_accepts_z_and_hides_later_rows(tmp_path, monkeypatch) -> None:
    seed(tmp_path)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["events", "calendar", "--as-of", "2026-12-18T21:00:00Z"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    payload = json.loads(
        (tmp_path / "reports" / "events" / "2026-12-18" / "calendar.json").read_text()
    )
    assert "earnings" not in kinds(payload)


def test_row_fields_and_untimed_earnings(tmp_path) -> None:
    seed(tmp_path)
    payload = build(tmp_path, FROZEN_NOW)
    rows = payload["windows"]["1_month"]["rows"]
    required = {
        "kind", "title", "local_date", "local_time", "timezone", "start_utc", "source",
        "source_version", "fetched_at_utc", "stale",
    }  # fmt: skip
    assert all(required <= set(row) for row in rows)
    mu = next(r for r in rows if r["title"] == "MU earnings")
    assert mu["local_date"] == "2026-12-21" and mu["local_time"] is None
    assert mu["start_utc"] is None and mu["fetched_at_utc"] == WRITTEN.isoformat()
    assert mu in payload["windows"]["next_3_sessions"]["rows"]
    release = next(r for r in rows if r["kind"] == "macro_release")
    assert release["local_time"] == "08:30" and release["start_utc"].endswith("+00:00")
    manual = next(r for r in rows if r["kind"] == "manual")
    assert manual["local_time"] is None and manual["timezone"] == "Asia/Taipei"


def test_manual_timed_event_has_utc_start(tmp_path) -> None:
    write_manual(ParquetRepository(tmp_path), local_time=time(9, 0))
    row = next(r for r in build(tmp_path, FROZEN_NOW)["windows"]["1_month"]["rows"]
               if r["kind"] == "manual")  # fmt: skip
    assert row["start_utc"] == "2027-01-08T01:00:00+00:00"


def test_option_expiration_marked_computed_unverified(tmp_path) -> None:
    row = next(r for r in build(tmp_path, FROZEN_NOW)["windows"]["1_week"]["rows"]
               if r["kind"] == "option_expiration")  # fmt: skip
    assert row["local_date"] == "2026-12-18"
    assert row["computed"] is True and row["rule_verified"] is False
    assert row["fetched_at_utc"] is None and row["source"] == "computed"


def test_fomc_verified_after_cutoff_flagged_with_warning(tmp_path) -> None:
    cutoff = datetime(2026, 11, 30, 22, 0, tzinfo=UTC)  # window covers the 2026-12-09 meeting
    payload = build(tmp_path, cutoff)
    fomc_rows = [r for r in payload["windows"]["1_month"]["rows"] if r["kind"] == "fomc"]
    assert fomc_rows and FOMC.verified_at.isoformat() == "2026-12-20"
    assert all(r["known_after_cutoff"] is True for r in fomc_rows)
    assert all(r["config_sha256"] == FOMC.sha256 and r["fetched_at_utc"] is None for r in fomc_rows)
    assert any("verified_at" in w and "after cutoff" in w for w in payload["warnings"])


def test_fomc_known_when_verified_before_cutoff(tmp_path) -> None:
    older = replace(FOMC, verified_at=date(2026, 1, 1))
    payload = build(tmp_path, datetime(2026, 11, 30, 22, 0, tzinfo=UTC), fomc=older)
    fomc_rows = [r for r in payload["windows"]["1_month"]["rows"] if r["kind"] == "fomc"]
    assert fomc_rows and all(r["known_after_cutoff"] is False for r in fomc_rows)
    assert not any("after cutoff" in w for w in payload["warnings"])


def test_stale_flag_uses_per_source_days(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    write_earnings(repo, days_before(WRITTEN, 10))  # 7-day limit exceeded
    write_fred(repo, days_before(WRITTEN, 10))  # 45-day limit not exceeded
    rows = build(tmp_path, FROZEN_NOW)["windows"]["1_month"]["rows"]
    assert next(r for r in rows if r["kind"] == "earnings")["stale"] is True
    assert next(r for r in rows if r["kind"] == "macro_release")["stale"] is False


def test_uid_stable_across_runs(tmp_path) -> None:
    seed(tmp_path)
    first = build(tmp_path, FROZEN_NOW)
    second = build(tmp_path, FROZEN_NOW)
    assert first == second
    uids = [r["uid"] for r in first["windows"]["1_month"]["rows"]]
    assert len(uids) == len(set(uids)) and all(u.endswith("@quant-system") for u in uids)


def test_weekend_run_uses_previous_session() -> None:
    assert report_session(datetime(2026, 12, 20, 15, 0, tzinfo=UTC)) == date(2026, 12, 18)
    assert report_session(datetime(2026, 12, 18, 21, 0, tzinfo=UTC)) == date(2026, 12, 18)
    assert report_session(datetime(2026, 12, 18, 20, 59, tzinfo=UTC)) == date(2026, 12, 17)


def test_naive_cutoff_rejected(tmp_path) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        build(tmp_path, datetime(2026, 12, 18, 22, 0))
