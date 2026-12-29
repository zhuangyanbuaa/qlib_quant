import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from uuid import uuid4

import pytest
from macro_helpers import CPI, FIXTURES

from quant_system.ingestion.base import TransientProviderError
from quant_system.ingestion.fred import FredAdapter, load_macro_source_settings, release_configs
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

RELEASE = release_configs((CPI,))[0]
T1 = datetime(2026, 12, 1, tzinfo=UTC)
T2 = datetime(2026, 12, 10, tzinfo=UTC)
T3 = datetime(2026, 12, 20, tzinfo=UTC)


class ReleaseTransport:
    def __init__(self, pages, fail_offset=None):
        self.pages = pages
        self.fail_offset = fail_offset
        self.calls = []

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params)))
        if self.fail_offset is not None and int(params["offset"]) == self.fail_offset:
            raise TransientProviderError("boom")
        return json.loads((FIXTURES / self.pages[int(params["offset"])]).read_text())


PAGED = {0: "release_dates_page1.json", 2: "release_dates_page2.json"}


def snapshot(transport, fetched_at):
    adapter = FredAdapter(api_key="k", page_limit=2, transport=transport)
    return adapter.fetch_release_dates(RELEASE, fetched_at_utc=fetched_at, run_id=uuid4())


def test_request_path_params_and_pagination() -> None:
    transport = ReleaseTransport(PAGED)
    result = snapshot(transport, T1)
    assert [c[0] for c in transport.calls] == [
        "https://api.stlouisfed.org/fred/release/dates"
    ] * 2
    first, second = (c[1] for c in transport.calls)
    assert first["release_id"] == "10" and first["limit"] == "2" and first["offset"] == "0"
    assert first["include_release_dates_with_no_data"] == "true"
    assert second["offset"] == "2"
    assert [d.release_date for d in result.dates] == [
        date(2027, 1, 10), date(2027, 2, 10), date(2027, 3, 10)
    ]
    assert result.fetch.row_count == 3 and result.pages == 2
    assert result.dates[0].source_version == "fred-release-dates-v1"
    assert result.dates[0].available_at_utc == T1


def test_scheduled_time_uses_local_time_and_new_york_zone() -> None:
    result = snapshot(ReleaseTransport(PAGED), T1)
    # 2027-01-10 is EST (UTC-5); 2027-03-10 is EST too; DST starts 2027-03-14.
    assert result.dates[0].scheduled_at_utc == datetime(2027, 1, 10, 13, 30, tzinfo=UTC)
    assert result.dates[0].local_time == time(8, 30)
    assert result.dates[0].timezone == "America/New_York"
    assert result.dates[2].scheduled_at_utc == datetime(2027, 3, 10, 13, 30, tzinfo=UTC)


def test_failed_second_page_records_nothing(tmp_path) -> None:
    transport = ReleaseTransport(PAGED, fail_offset=2)
    with pytest.raises(TransientProviderError):
        snapshot(transport, T1)
    assert len(transport.calls) == 2
    repo = ParquetRepository(tmp_path)
    assert repo.read_macro_release_fetches().num_rows == 0
    assert repo.read_macro_release_dates().num_rows == 0


def store(repo, pages, fetched_at):
    result = snapshot(ReleaseTransport(pages), fetched_at)
    run_id = result.fetch.ingestion_run_id
    repo.write_macro_release_dates(result.dates, run_id=run_id)
    repo.write_macro_release_fetches([result.fetch], run_id=run_id)


def dates_at(db, cutoff):
    frame = db.query_macro_release_dates(cutoff_utc=cutoff)
    return [d.strftime("%Y-%m-%d") for d in frame["release_date"]]


def test_reschedule_and_empty_snapshot_semantics(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    store(repo, {0: "release_dates_page1.json", 2: "release_dates_page2.json"}, T1)
    store(repo, {0: "release_dates_rescheduled.json"}, T2)
    store(repo, {0: "release_dates_empty.json"}, T3)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        assert dates_at(db, datetime(2026, 11, 1, tzinfo=UTC)) == []
        assert dates_at(db, datetime(2026, 12, 5, tzinfo=UTC)) == [
            "2027-01-10", "2027-02-10", "2027-03-10"
        ]
        assert dates_at(db, datetime(2026, 12, 15, tzinfo=UTC)) == ["2027-01-12"]
        assert dates_at(db, T3) == []
        assert db.query_macro_release_dates(cutoff_utc=T3, release_ids=(99,)).empty
        fetches = db.connection.execute("SELECT count(*) FROM macro_release_fetches").fetchone()
        assert fetches[0] == 3  # the empty snapshot keeps its provenance row


def test_release_configs_group_series_and_reject_time_mismatch() -> None:
    payems = CPI.model_copy(
        update={"series_id": "PAYEMS", "release_id": 50, "release_name": "Employment Situation"}
    )
    unrate = payems.model_copy(update={"series_id": "UNRATE"})
    configs = release_configs((CPI, payems, unrate))
    assert [c.release_id for c in configs] == [10, 50]
    assert [c.release_name for c in configs] == [CPI.release_name, "Employment Situation"]
    clash = unrate.model_copy(update={"local_time": time(16, 15)})
    with pytest.raises(ValueError):
        release_configs((payems, clash))


def test_release_configs_reject_inconsistent_release_name() -> None:
    payems = CPI.model_copy(
        update={"series_id": "PAYEMS", "release_id": 50, "release_name": "Employment Situation"}
    )
    other = payems.model_copy(update={"series_id": "UNRATE", "release_name": "Jobs"})
    with pytest.raises(ValueError, match="release_name"):
        release_configs((payems, other))


def test_loader_requires_release_name_and_real_names(tmp_path: Path) -> None:
    config = load_macro_source_settings(Path("configs/sources/macro.yaml"))
    names = {s.release_id: s.release_name for s in config.series}
    assert names == {
        53: "Gross Domestic Product",
        10: "Consumer Price Index",
        54: "Personal Income and Outlays",
        50: "Employment Situation",
        18: "H.15 Selected Interest Rates",
        46: "Producer Price Index",
        9: "Advance Monthly Sales for Retail and Food Services",
        229: "Construction Spending",
    }
    text = Path("configs/sources/macro.yaml").read_text(encoding="utf-8")
    broken = tmp_path / "macro.yaml"
    broken.write_text(text.replace(', release_name: "Consumer Price Index"', ""), encoding="utf-8")
    with pytest.raises(ValueError):
        load_macro_source_settings(broken)
    clash = tmp_path / "clash.yaml"
    clash.write_text(
        text.replace('release_name: "Employment Situation", local_time: "08:30", '
                     'timezone: America/New_York, units: "Percent"',
                     'release_name: "Jobs", local_time: "08:30", '
                     'timezone: America/New_York, units: "Percent"'),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="release_name"):
        load_macro_source_settings(clash)
