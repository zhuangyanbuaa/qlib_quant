"""Agent-entered industry values (D-I16): validate the whole file, then write all or nothing.

A suspicious value (too large a change, or a changed value of a series that is not revised)
holds back the whole file until the user confirms that entry by name.
"""

from __future__ import annotations

import json
from calendar import monthrange
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from quant_system.ingestion.industry.registry import IndustryRegistry, SeriesConfig
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.schemas import IndustryFetchRun, IndustryObservation

VERSION = "industry-agent-v1"
SOURCE = "agent"


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    series_id: str
    period_end: str
    value: float = Field(allow_inf_nan=False)
    units: str
    source_url: str
    source_locator: str = Field(min_length=1, max_length=200)
    period_start: str | None = None
    published_date: str | None = None


class ImportFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    observations: list[Entry] = Field(min_length=1)


def check_source_name(series_id: str) -> str:
    """Marker source of one agent series, so each keeps its own last-checked time."""
    return f"{SOURCE}:{series_id}"


def _check(entry: Entry, registry: IndustryRegistry, today: date) -> tuple[SeriesConfig, dict]:
    config = registry.get(entry.series_id)
    if config.entry_method != "agent":
        raise ValueError("series is filled by an adapter, not by agent entry")
    if entry.units != config.units:
        raise ValueError(f"units must be {config.units}")
    end = date.fromisoformat(entry.period_end)
    start = date.fromisoformat(entry.period_start) if entry.period_start else None
    published = date.fromisoformat(entry.published_date) if entry.published_date else None
    month_end = end.day == monthrange(end.year, end.month)[1]
    if config.period_end_day:
        if end.day != config.period_end_day:
            raise ValueError(f"period_end must be day {config.period_end_day} of the month")
    elif config.period_type in {"month", "year"} and not month_end:
        raise ValueError(f"period_end of a {config.period_type} must be a month end")
    elif config.period_type == "quarter" and not (month_end and end.month % 3 == 0):
        raise ValueError("period_end of a quarter must be a quarter end")
    if start and start > end:
        raise ValueError("period_start is after period_end")
    if end > today and not config.allow_future:
        raise ValueError("period_end is in the future")
    if published and published > today:
        raise ValueError("published_date is in the future")
    url = urlsplit(entry.source_url)
    # netloc, not hostname: credentials and ports are not part of an allowed host
    if url.scheme != "https" or url.netloc.lower() not in config.allowed_hosts:
        raise ValueError(f"source_url must be https on {', '.join(config.allowed_hosts)}")
    if not config.bounds.min <= entry.value <= config.bounds.max:
        raise ValueError(f"value outside [{config.bounds.min}, {config.bounds.max}]")
    return config, {"period_start": start, "period_end": end, "published_date": published}


def _review_reason(
    value: float, end: date, config: SeriesConfig, known: dict[date, float]
) -> tuple[str | None, float | None]:
    """Compare with the same period, else the nearest earlier one, else the nearest later."""
    if end in known:
        baseline = known[end]
        if not config.revisable:
            return "non_revisable_change", baseline
    elif known:
        earlier = [day for day in known if day < end]
        baseline = known[max(earlier) if earlier else min(known)]
    else:
        return None, None
    limit = config.max_change_pct / 100 * abs(baseline)
    return ("change_exceeds_max_pct" if abs(value - baseline) > limit else None), baseline


def import_observations(
    payload: str,
    *,
    registry: IndustryRegistry,
    repository: ParquetRepository,
    analytics: DuckDBAnalytics,
    now_utc: datetime,
    run_id: UUID,
    confirm: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Status SUCCESS, NEEDS_REVIEW or INVALID; only SUCCESS writes anything."""
    now = now_utc.astimezone(UTC)
    try:
        entries = ImportFile.model_validate(json.loads(payload)).observations
    except (json.JSONDecodeError, ValidationError) as error:
        return {"status": "INVALID", "errors": [str(error)]}
    checked, errors, keys = [], [], set()
    for number, entry in enumerate(entries, 1):
        try:
            config, dates = _check(entry, registry, now.date())
            key = f"{config.series_id}:{dates['period_end']}"
            if key in keys:
                raise ValueError("duplicate series and period in the file")
            keys.add(key)
            checked.append((key, entry, config, dates))
        except ValueError as error:
            errors.append(f"#{number} {entry.series_id} {entry.period_end}: {error}")
    errors += [f"--confirm {name}: not in the file" for name in confirm if name not in keys]
    if errors:
        return {"status": "INVALID", "errors": errors}

    analytics.refresh_industry_views()
    series_ids = tuple({config.series_id for _, _, config, _ in checked})
    frame = analytics.query_industry_observations(cutoff_utc=now, series_ids=series_ids)
    known: dict[str, dict[date, float]] = {series_id: {} for series_id in series_ids}
    for row in frame.itertuples():
        known[row.series_id][row.period_end.date()] = row.value

    rows, review, unchanged = [], [], 0
    for key, entry, config, dates in sorted(checked, key=lambda i: (i[1].series_id, i[0])):
        end, values = dates["period_end"], known[config.series_id]
        if values.get(end) == entry.value:
            unchanged += 1
            continue
        reason, baseline = _review_reason(entry.value, end, config, values)
        flags = ("agent_entry",)
        if reason:
            if key not in confirm:
                review.append(
                    {"confirm": key, "reason": reason, "value": entry.value, "compared_with":
                     baseline, "max_change_pct": config.max_change_pct}
                )  # fmt: skip
            flags += ("user_confirmed",)
        values[end] = entry.value
        rows.append(
            IndustryObservation(
                series_id=config.series_id,
                period_type=config.period_type,
                value=entry.value,
                units=config.units,
                entry_method="agent",
                source_url=entry.source_url,
                source_locator=entry.source_locator,
                source=SOURCE,
                source_version=VERSION,
                fetched_at_utc=now,
                available_at_utc=now,
                ingestion_run_id=run_id,
                is_stale=(now.date() - end).days > config.stale_after_days,
                quality_flags=flags,
                **dates,
            )
        )
    if review:
        return {"status": "NEEDS_REVIEW", "needs_review": review, "rows_written": 0}
    # rows first, markers last: a crash in between leaves no visible rows
    repository.write_industry_observations(rows, run_id=run_id)
    repository.write_industry_fetch_runs(
        [
            IndustryFetchRun(
                status="success",
                rows_seen=sum(c.series_id == series_id for _, _, c, _ in checked),
                rows_written=sum(r.series_id == series_id for r in rows),
                source=check_source_name(series_id),
                source_version=VERSION,
                fetched_at_utc=now,
                available_at_utc=now,
                ingestion_run_id=run_id,
            )
            for series_id in sorted(series_ids)
        ],
        run_id=run_id,
    )
    return {
        "status": "SUCCESS", "rows_written": len(rows), "unchanged": unchanged,
        "ingestion_run_id": str(run_id),
    }  # fmt: skip


def due_series(
    analytics: DuckDBAnalytics, registry: IndustryRegistry, *, now_utc: datetime
) -> list[dict[str, Any]]:
    """Agent series never entered, or whose latest period is older than stale_after_days."""
    now = now_utc.astimezone(UTC)
    agent = tuple(item for item in registry.series if item.entry_method == "agent")
    analytics.refresh_industry_views()
    frame = analytics.query_industry_observations(
        cutoff_utc=now, series_ids=tuple(item.series_id for item in agent)
    )
    latest = {}
    for row in frame.itertuples():  # ordered by series and period
        latest[row.series_id] = (row.period_end.date(), row.value)
    due = []
    for item in agent:
        end, value = latest.get(item.series_id, (None, None))
        if end is not None and (now.date() - end).days <= item.stale_after_days:
            continue
        due.append(
            {
                "series_id": item.series_id,
                "name": item.name,
                "reason": "never_entered" if end is None else "stale",
                "latest_period_end": end.isoformat() if end else None,
                "latest_value": value,
                "units": item.units,
                "period_type": item.period_type,
                "allowed_hosts": list(item.allowed_hosts),
                "note": item.note,
            }
        )
    return due
