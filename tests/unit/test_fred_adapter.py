from datetime import UTC, date, datetime, time

import pyarrow as pa
import pytest
from macro_helpers import FakeTransport, fetch

from quant_system.ingestion.base import ProviderUnavailableError
from quant_system.ingestion.fred import (
    FredAdapter,
    load_macro_source_settings,
    release_time_utc,
)
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.schemas import DAILY_PRICE_SCHEMA, MACRO_OBSERVATION_SCHEMA

LATE = datetime(2026, 12, 20, tzinfo=UTC)


def test_requests_use_all_vintages_and_two_pages() -> None:
    transport = FakeTransport()
    _, result = fetch(LATE, transport)

    assert result.pages == 2 and len(result.observations) == 4
    assert [c[0] for c in transport.calls] == [
        "https://api.stlouisfed.org/fred/series/observations"
    ] * 2
    for call, offset in zip(transport.calls, ("0", "2"), strict=True):
        params = call[1]
        assert params["series_id"] == "CPIAUCSL"
        assert params["realtime_start"] == "1776-07-04"
        assert params["realtime_end"] == "9999-12-31"
        assert params["output_type"] == "1"
        assert params["file_type"] == "json"
        assert params["limit"] == "2" and params["offset"] == offset


def test_missing_value_is_written_as_null_with_flag() -> None:
    _, result = fetch(LATE)
    by_key = {(o.observation_date, o.released_at_utc.date()): o for o in result.observations}
    withdrawn = by_key[(date(2014, 12, 1), date(2015, 3, 1))]
    assert withdrawn.value is None
    assert withdrawn.quality_flags == ("inferred", "missing_value")
    assert withdrawn.realtime_end is None  # 9999-12-31 stored as null
    first = by_key[(date(2014, 12, 1), date(2015, 2, 1))]
    assert first.value == 100.0 and first.realtime_end == date(2015, 2, 28)


def test_quality_flags_inferred_and_first_vintage() -> None:
    _, result = fetch(LATE)
    flags = {
        (o.observation_date, o.released_at_utc.date()): o.quality_flags
        for o in result.observations
    }
    assert flags[(date(2015, 1, 1), date(2015, 2, 1))] == ("inferred", "alfred_first_vintage")
    assert flags[(date(2015, 1, 1), date(2015, 3, 15))] == ("inferred",)
    assert all(o.is_stale is False for o in result.observations)


def test_release_time_converted_with_dst_on_both_sides() -> None:
    _, result = fetch(LATE)
    released = {o.released_at_utc.date(): o.released_at_utc for o in result.observations}
    assert released[date(2015, 3, 1)] == datetime(2015, 3, 1, 13, 30, tzinfo=UTC)  # EST
    assert released[date(2015, 3, 15)] == datetime(2015, 3, 15, 12, 30, tzinfo=UTC)  # EDT
    assert release_time_utc(date(2015, 3, 2), time(16, 15), "America/New_York") == datetime(
        2015, 3, 2, 21, 15, tzinfo=UTC
    )
    assert release_time_utc(date(2015, 7, 1), time(16, 15), "America/New_York") == datetime(
        2015, 7, 1, 20, 15, tzinfo=UTC
    )


def test_future_releases_are_not_written_and_are_counted() -> None:
    _, result = fetch(datetime(2015, 3, 10, tzinfo=UTC))
    assert result.skipped_future == 1
    assert len(result.observations) == 3
    assert all(o.released_at_utc <= o.fetched_at_utc for o in result.observations)


def test_adapter_requires_a_key() -> None:
    with pytest.raises(ProviderUnavailableError):
        FredAdapter(api_key=" ", transport=FakeTransport())


def test_source_metadata() -> None:
    _, result = fetch(LATE)
    assert {(o.source, o.source_version) for o in result.observations} == {
        ("fred", "fred-alfred-v2")
    }


def test_macro_yaml_records_verified_values() -> None:
    config = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
    assert (config.calls_per_minute, config.daily_call_budget) == (60, 200)
    assert config.verified_at == date(2026, 12, 29) and config.source_urls
    releases = {s.series_id: (s.release_id, s.local_time) for s in config.series}
    assert releases == {
        "GDP": (53, time(8, 30)),
        "CPIAUCNS": (10, time(8, 30)),
        "CPIAUCSL": (10, time(8, 30)),
        "PCEPILFE": (54, time(8, 30)),
        "PAYEMS": (50, time(8, 30)),
        "UNRATE": (50, time(8, 30)),
        "DFII10": (18, time(16, 15)),
        "PPIFIS": (46, time(8, 30)),
        "RSAFS": (9, time(8, 30)),
        "TTLCONS": (229, time(10, 0)),
    }
    assert {s.timezone for s in config.series} == {"America/New_York"}


def test_canonicalize_rejects_nulls_only_in_non_nullable_columns(tmp_path) -> None:
    schema = MACRO_OBSERVATION_SCHEMA
    run_id, result = fetch(LATE)
    repo = ParquetRepository(tmp_path)
    repo.write_macro_observations(result.observations, run_id=run_id)
    table = repo.read_macro_observations()
    assert table["value"].null_count == 1 and table["realtime_end"].null_count == 2

    # nullable column accepts null (canonicalize passes)
    assert ParquetRepository._canonicalize_table(table, schema, "macro").num_rows == 4
    # non-nullable column still rejects null
    index = table.column_names.index("units")
    nulled = table.set_column(index, "units", pa.array([None] * 4, pa.string()))
    with pytest.raises(ValueError, match="units"):
        ParquetRepository._canonicalize_table(nulled, schema, "macro")


def test_canonicalize_still_rejects_nulls_in_existing_schemas() -> None:
    row = {name: None for name in DAILY_PRICE_SCHEMA.names}
    table = pa.Table.from_pylist([row], schema=DAILY_PRICE_SCHEMA)
    with pytest.raises(ValueError, match="non-null"):
        ParquetRepository._canonicalize_table(table, DAILY_PRICE_SCHEMA, "daily-price")
