"""B6 industry raw tables, success-marker reader, and source runs end to end."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from quant_system.operations import info_sources
from quant_system.settings import Settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.schemas import IndustryFetchRun, IndustryObservation

FIXTURES = Path(__file__).parents[1] / "fixtures" / "industry"
NOW = datetime(2026, 12, 20, tzinfo=UTC)


def settings(tmp_path, **extra):
    return Settings(_env_file=None, data_dir=tmp_path, **extra)


def read(tmp_path, cutoff, **kwargs):
    repository = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db/a.duckdb", repository.daily_prices_root) as analytics:
        analytics.refresh_industry_views()
        return analytics.query_industry_observations(cutoff_utc=cutoff, **kwargs)


def meta(run_id, at):
    return {
        "source": "census", "source_version": "test", "fetched_at_utc": at,
        "available_at_utc": at, "ingestion_run_id": run_id,
    }  # fmt: skip


def observation(month, value, run_id, at):
    return IndustryObservation(
        series_id="census_data_center_construction", period_end=date(2026, month, 28),
        period_type="month", value=value, units="usd_millions_saar", entry_method="api",
        source_url="https://www.census.gov/x", source_locator="row", **meta(run_id, at),
    )  # fmt: skip


def marker(run_id, at, status="success"):
    return IndustryFetchRun(status=status, rows_seen=1, rows_written=1, **meta(run_id, at))


def test_reader_requires_success_marker(tmp_path):
    repository = ParquetRepository(tmp_path)
    assert read(tmp_path, NOW).empty
    first = uuid4()
    repository.write_industry_observations(
        [observation(1, 1, first, NOW), observation(2, 2, first, NOW)], run_id=first
    )
    repository.write_industry_fetch_runs([marker(first, NOW)], run_id=first)
    later = NOW + timedelta(days=1)
    killed, failed = uuid4(), uuid4()
    repository.write_industry_observations([observation(1, 10, killed, later)], run_id=killed)
    repository.write_industry_observations([observation(2, 20, failed, later)], run_id=failed)
    repository.write_industry_fetch_runs([marker(failed, later, "failed")], run_id=failed)
    assert sorted(read(tmp_path, later).value) == [1, 2]

    retry_at, retry = later + timedelta(hours=1), uuid4()
    repository.write_industry_observations(
        [observation(1, 10, retry, retry_at), observation(3, 3, retry, retry_at)], run_id=retry
    )
    repository.write_industry_fetch_runs([marker(retry, retry_at)], run_id=retry)
    assert sorted(read(tmp_path, retry_at).value) == [2, 3, 10]
    assert sorted(read(tmp_path, later).value) == [1, 2]
    assert read(tmp_path, retry_at, series_ids=("rpo_amzn",)).empty  # absent, never zero


def test_availability_must_equal_fetch_time():
    run_id = uuid4()
    values = observation(1, 1, run_id, NOW).model_dump()
    values["available_at_utc"] = NOW - timedelta(days=1)
    with pytest.raises(ValueError, match="availability"):
        IndustryObservation(**values)


def twse_transport(current="561906541", previous="586890319"):
    rows = json.loads((FIXTURES / "twse_t187ap05.json").read_text())
    for row in rows:
        if row["公司代號"] == "2330":
            row["營業收入-當月營收"] = current
            row["營業收入-上月營收"] = previous
    payload = json.dumps(rows).encode()
    return lambda url, headers, timeout, max_bytes: payload


def fetch(tmp_path, source, at, transport, **extra):
    return info_sources.industry_fetch(
        settings(tmp_path, **extra), source, now_utc=at, transport=transport
    )


def test_end_to_end_writes_only_changes_and_keeps_revisions(tmp_path):
    first = fetch(tmp_path, "twse", NOW, twse_transport())
    assert (first["status"], first["rows_written"]) == ("SUCCESS", 3)
    second_at = NOW + timedelta(days=1)
    assert fetch(tmp_path, "twse", second_at, twse_transport())["rows_written"] == 0
    third_at = NOW + timedelta(days=2)
    assert fetch(tmp_path, "twse", third_at, twse_transport("570000000"))["rows_written"] == 1

    repository = ParquetRepository(tmp_path)
    assert repository.read_industry_observations().num_rows == 4  # old and new both kept
    assert repository.read_industry_fetch_runs().num_rows == 3
    assert read(tmp_path, NOW - timedelta(seconds=1)).empty
    before = read(tmp_path, second_at)
    after = read(tmp_path, third_at)
    assert before.value.iloc[-1] == 561906541
    assert after.value.iloc[-1] == 570000000


def test_comparative_replaces_direct_value_only_when_different(tmp_path):
    fetch(tmp_path, "twse", NOW, twse_transport())  # November stored as direct
    repository = ParquetRepository(tmp_path)

    def next_month(previous):
        rows = json.loads((FIXTURES / "twse_t187ap05.json").read_text())
        row = next(r for r in rows if r["公司代號"] == "2330")
        row |= {"資料年月": "11512", "營業收入-上月營收": previous}
        payload = json.dumps([row]).encode()
        return lambda *args: payload

    fetch(tmp_path, "twse", NOW + timedelta(days=30), next_month("561906541"))
    november = [
        r for r in repository.read_industry_observations().to_pylist()
        if r["period_end"] == date(2026, 11, 30)
    ]  # fmt: skip
    assert len(november) == 1
    at = NOW + timedelta(days=31)
    fetch(tmp_path, "twse", at, next_month("560000000"))
    frame = read(tmp_path, at)
    row = frame[frame.period_end.dt.date == date(2026, 11, 30)].iloc[0]
    assert row.value == 560000000
    assert set(row.quality_flags) == {"from_comparative", "restated"}


def test_failed_fetch_leaves_failed_marker_and_no_rows(tmp_path):
    result = fetch(tmp_path, "census", NOW, lambda *args: b"junk")
    assert result["status"] == "FAILED"
    repository = ParquetRepository(tmp_path)
    assert repository.read_industry_observations().num_rows == 0
    assert repository.read_industry_fetch_runs().to_pylist()[0]["status"] == "failed"


def test_epoch_row_drop_compares_with_last_successful_run(tmp_path):
    full = (FIXTURES / "epoch_data_centers.csv").read_bytes()
    one = b"".join(full.splitlines(keepends=True)[:2])
    assert fetch(tmp_path, "epoch", NOW, lambda *a: full)["status"] == "SUCCESS"
    for day in (1, 2):  # a rejected run never becomes the new baseline
        result = fetch(tmp_path, "epoch", NOW + timedelta(days=day), lambda *a: one)
        assert result["status"] == "FAILED"


def test_sec_skips_without_contact_and_reads_all_series(tmp_path):
    calls = []

    def transport(url, headers, timeout, max_bytes):
        calls.append(headers["User-Agent"])
        if "RemainingPerformance" in url:
            name = "sec_msft_rpo.json"
        elif "CIK0001018724" in url:
            name = "sec_amzn_capex.json"
        else:
            name = "sec_msft_capex.json"
        return (FIXTURES / name).read_bytes()

    skipped = fetch(tmp_path, "sec_xbrl", NOW, transport, sec_user_agent="x@example.com")
    assert skipped == {"status": "SKIPPED", "reason": "sec_user_agent_missing"}
    assert not calls

    agent = "test-client ops@test.invalid"
    result = fetch(tmp_path, "sec_xbrl", NOW, transport, sec_user_agent=agent)
    assert result["status"] == "SUCCESS", result
    assert calls == [agent] * 8
    stored = set(read(tmp_path, NOW).series_id)
    assert {"capex_amzn", "capex_meta", "rpo_orcl"} <= stored
    assert not {"rpo_amzn", "rpo_meta"} & stored


@pytest.mark.parametrize("good", [True, False])
def test_availability_is_the_time_after_the_responses(tmp_path, good):
    current, cutoffs = [NOW], []
    respond = twse_transport() if good else lambda *args: b"junk"

    def transport(*args):
        cutoffs.append(current[0])
        current[0] += timedelta(minutes=1)
        return respond(*args)

    result = info_sources.industry_fetch(
        settings(tmp_path), "twse", clock=lambda: current[0], transport=transport
    )
    assert result["status"] == ("SUCCESS" if good else "FAILED")
    repository = ParquetRepository(tmp_path)
    (run,) = repository.read_industry_fetch_runs().to_pylist()
    assert run["fetched_at_utc"] == run["available_at_utc"] == current[0]
    assert read(tmp_path, cutoffs[0]).empty
    assert len(read(tmp_path, current[0])) == (3 if good else 0)


def test_unknown_source_raises(tmp_path):
    with pytest.raises(ValueError):
        fetch(tmp_path, "wsts", NOW, lambda *a: b"")
