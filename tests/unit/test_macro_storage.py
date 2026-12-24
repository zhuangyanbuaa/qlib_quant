from datetime import UTC, datetime
from uuid import uuid4

import pytest
from macro_helpers import FakeTransport, fetch

from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

LATE = datetime(2026, 12, 20, tzinfo=UTC)


def analytics_for(tmp_path):
    repo = ParquetRepository(tmp_path)
    return repo, DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root)


def store(repo, fetched_at=LATE):
    run_id, result = fetch(fetched_at, FakeTransport())
    repo.write_macro_observations(result.observations, run_id=run_id)
    return run_id


def scalar(db, sql):
    return db.connection.execute(sql).fetchone()[0]


def value_at(db, cutoff, observation_date):
    frame = db.query_macro_observations(cutoff_utc=cutoff)
    row = frame[frame["observation_date"].astype(str) == observation_date]
    return None if row.empty else (row.iloc[0]["value"], row.iloc[0]["released_at_utc"])


def test_vintage_selected_by_cutoff(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    with db:
        db.refresh_macro_views()
        # 2015-01-01: 101 from 2015-02-01, revised to 102 from 2015-03-15
        assert value_at(db, datetime(2015, 3, 1, tzinfo=UTC), "2015-01-01")[0] == 101.0
        assert value_at(db, datetime(2015, 3, 16, tzinfo=UTC), "2015-01-01")[0] == 102.0
        # exactly at the release instant the vintage is visible; one second before it is not
        assert value_at(db, datetime(2015, 3, 15, 12, 30, tzinfo=UTC), "2015-01-01")[0] == 102.0
        assert value_at(db, datetime(2015, 3, 15, 12, 29, 59, tzinfo=UTC), "2015-01-01")[0] == 101.0


def test_withdrawn_value_returns_null_after_withdrawal(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    with db:
        db.refresh_macro_views()
        assert value_at(db, datetime(2015, 2, 15, tzinfo=UTC), "2014-12-01")[0] == 100.0
        later = value_at(db, datetime(2015, 4, 1, tzinfo=UTC), "2014-12-01")
        assert later is not None and later[0] != later[0]  # NaN (SQL NULL) in pandas


def test_cutoff_before_first_vintage_is_empty(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    with db:
        db.refresh_macro_views()
        assert db.query_macro_observations(cutoff_utc=datetime(2015, 1, 31, tzinfo=UTC)).empty


def test_series_filter_and_naive_cutoff_rejected(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    with db:
        db.refresh_macro_views()
        assert db.query_macro_observations(cutoff_utc=LATE, series_ids=("GDP",)).empty
        assert len(db.query_macro_observations(cutoff_utc=LATE, series_ids=("CPIAUCSL",))) == 2
        with pytest.raises(ValueError, match="timezone-aware"):
            db.query_macro_observations(cutoff_utc=datetime(2026, 1, 1))


def test_refetch_appends_raw_but_view_dedupes(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    store(repo, datetime(2026, 12, 21, tzinfo=UTC))
    assert repo.read_macro_observations().num_rows == 8  # append-only raw
    with db:
        db.refresh_macro_views()
        assert scalar(db, "SELECT count(*) FROM raw_macro_observations") == 8
        assert scalar(db, "SELECT count(*) FROM macro_observations") == 4
        kept = scalar(db, "SELECT min(fetched_at_utc) FROM macro_observations")
        assert kept.day == 21  # latest fetch wins


def test_truncating_raw_after_cutoff_does_not_change_result(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    store(repo)
    cutoff = datetime(2015, 3, 2, tzinfo=UTC)
    with db:
        db.refresh_macro_views()
        before = db.query_macro_observations(cutoff_utc=cutoff).drop(columns=["ingestion_run_id"])
    # rebuild raw with only rows available at or before the cutoff
    other = tmp_path / "trunc"
    repo2 = ParquetRepository(other)
    run_id, result = fetch(LATE, FakeTransport())
    kept = [o for o in result.observations if o.available_at_utc <= cutoff]
    assert 0 < len(kept) < 4
    repo2.write_macro_observations(kept, run_id=run_id)
    db2 = DuckDBAnalytics(other / "db" / "a.duckdb", repo2.daily_prices_root)
    with db2:
        db2.refresh_macro_views()
        after = db2.query_macro_observations(cutoff_utc=cutoff).drop(columns=["ingestion_run_id"])
    assert before.reset_index(drop=True).equals(after.reset_index(drop=True))


def test_reader_does_not_filter_on_fetched_at(tmp_path) -> None:
    """ALFRED vintages are archives: a 2026 fetch reconstructs 2015 knowledge."""
    repo, db = analytics_for(tmp_path)
    store(repo)
    with db:
        db.refresh_macro_views()
        fetched = scalar(db, "SELECT min(fetched_at_utc) FROM macro_observations")
        assert fetched.year == 2026
        assert not db.query_macro_observations(cutoff_utc=datetime(2015, 3, 2, tzinfo=UTC)).empty


def test_empty_macro_view_when_no_parquet(tmp_path) -> None:
    _, db = analytics_for(tmp_path)
    with db:
        db.refresh_macro_views()
        assert db.query_macro_observations(cutoff_utc=LATE).empty


def test_corrupt_macro_parquet_does_not_break_refresh_views(tmp_path) -> None:
    repo, db = analytics_for(tmp_path)
    bad = repo.macro_observations_root / "year=2015" / "month=2"
    bad.mkdir(parents=True)
    (bad / f"part-{uuid4()}-fred-0.parquet").write_bytes(b"not parquet")
    with db:
        db.refresh_views()  # must not touch macro data
        names = {
            r[0]
            for r in db.connection.execute(
                "SELECT table_name FROM information_schema.tables"
            ).fetchall()
        }
        assert "macro_observations" not in names and "raw_macro_observations" not in names
        with pytest.raises(Exception):  # noqa: B017 - corrupt file surfaces only via macro views
            db.refresh_macro_views()
