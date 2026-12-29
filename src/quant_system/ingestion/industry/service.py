"""Run one source: fetch, validate, keep new or changed values, write rows then the marker."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry import census, epoch, sec_xbrl, twse
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point
from quant_system.ingestion.industry.registry import IndustryRegistry, SeriesConfig
from quant_system.ingestion.reliability import RequestBudgetExceeded
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.schemas import IndustryFetchRun, IndustryObservation

VERSIONS = {
    "twse": twse.VERSION,
    "census": census.VERSION,
    "epoch": epoch.VERSION,
    "sec_xbrl": sec_xbrl.VERSION,
}


def _previous_rows(repository: ParquetRepository, source: str, cutoff: datetime) -> int | None:
    runs = [
        row
        for row in repository.read_industry_fetch_runs().to_pylist()
        if (row["source"], row["status"]) == (source, "success") and row["fetched_at_utc"] <= cutoff
    ]
    return max(runs, key=lambda r: r["fetched_at_utc"])["rows_seen"] if runs else None


def _fetcher_for(
    source: str,
    series: tuple[SeriesConfig, ...],
    fetcher: Fetcher,
    repository: ParquetRepository,
    now: datetime,
    user_agent: str,
) -> Callable[[], FetchResult]:
    if source == "twse":
        return lambda: twse.fetch(fetcher, series[0])
    if source == "census":
        return lambda: census.fetch(fetcher, series[0])
    if source == "epoch":
        previous = _previous_rows(repository, source, now)
        return lambda: epoch.fetch(fetcher, series, on=now.date(), previous_rows=previous)
    return lambda: sec_xbrl.fetch(fetcher, series, user_agent=user_agent)


def _changed_rows(
    points: tuple[Point, ...],
    *,
    source: str,
    registry: IndustryRegistry,
    analytics: DuckDBAnalytics,
    now: datetime,
    run_id: UUID,
) -> list[IndustryObservation]:
    """Validate against the registry and drop values equal to the visible ones."""
    series = {item.series_id: item for item in registry.for_source(source)}
    analytics.refresh_industry_views()
    frame = analytics.query_industry_observations(cutoff_utc=now, series_ids=tuple(series))
    visible = {
        (row.series_id, row.period_end.date()): (row.value, row.units, tuple(row.quality_flags))
        for row in frame.itertuples()
    }
    newest = {
        sid: max((p.period_end for p in points if p.series_id == sid), default=None)
        for sid in series
    }
    rows = []
    for point in points:
        if point.series_id not in series:
            raise ProviderError(f"unregistered series from {source}: {point.series_id}")
        config = series[point.series_id]
        if not config.bounds.min <= point.value <= config.bounds.max:
            raise ProviderError(f"{point.series_id} {point.period_end}: value out of bounds")
        flags = point.flags
        stored = visible.get((point.series_id, point.period_end))
        if stored is not None:
            if stored[:2] == (point.value, config.units):
                continue
            if "from_comparative" in flags and "from_comparative" not in stored[2]:
                flags = (*flags, "restated")
        stale = (
            point.period_end == newest[point.series_id]
            and (now.date() - point.period_end).days > config.stale_after_days
        )
        rows.append(
            IndustryObservation(
                series_id=point.series_id,
                period_start=point.period_start,
                period_end=point.period_end,
                period_type=config.period_type,
                value=point.value,
                units=config.units,
                entry_method="api",
                source_url=point.source_url,
                source_locator=point.source_locator[:200],
                published_date=point.published_date,
                source=source,
                source_version=VERSIONS[source],
                fetched_at_utc=now,
                available_at_utc=now,
                ingestion_run_id=run_id,
                is_stale=stale,
                quality_flags=flags,
            )
        )
    return rows


def run_source(
    source: str,
    *,
    registry: IndustryRegistry,
    fetcher: Fetcher,
    repository: ParquetRepository,
    analytics: DuckDBAnalytics,
    clock: Callable[[], datetime],
    run_id: UUID,
    user_agent: str = "",
) -> dict[str, Any]:
    """Return status SUCCESS / FAILED. Every check leaves a marker; failures write no rows.

    Rows and markers carry the time after all responses arrived, never the request time.
    """
    started = clock().astimezone(UTC)
    series = registry.for_source(source)
    result: dict[str, Any] = {
        "status": "SUCCESS", "source": source, "rows_seen": 0, "rows_written": 0,
        "ingestion_run_id": str(run_id),
    }  # fmt: skip
    rows: list[IndustryObservation] = []
    try:
        try:
            fetched = _fetcher_for(source, series, fetcher, repository, started, user_agent)()
        finally:
            now = clock().astimezone(UTC)
        result["rows_seen"] = fetched.rows_seen
        rows = _changed_rows(
            fetched.points, source=source, registry=registry, analytics=analytics,
            now=now, run_id=run_id,
        )  # fmt: skip
    except (ProviderError, RequestBudgetExceeded, ValueError) as error:
        result.update(status="FAILED", error=str(error))
    # rows first, marker last: a crash in between leaves no visible rows
    repository.write_industry_observations(rows, run_id=run_id)
    result["rows_written"] = len(rows)
    repository.write_industry_fetch_runs(
        [
            IndustryFetchRun(
                status="success" if result["status"] == "SUCCESS" else "failed",
                rows_seen=result["rows_seen"],
                rows_written=len(rows),
                source=source,
                source_version=VERSIONS[source],
                fetched_at_utc=now,
                available_at_utc=now,
                ingestion_run_id=run_id,
            )
        ],
        run_id=run_id,
    )
    return result
