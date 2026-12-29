"""Semiconductor-industry board (D-I18): what was visible at the cutoff. Display only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.industry.agent_import import check_source_name
from quant_system.ingestion.industry.registry import IndustryRegistry, SeriesConfig
from quant_system.storage.duckdb import DuckDBAnalytics

POINTS = 24


def _year_ago(end: date, rows: dict[date, Any], period_type: str) -> float | None:
    """The value of the same period one year earlier, or None; never the nearest one."""
    if period_type == "instant":
        day = 28 if (end.month, end.day) == (2, 29) else end.day
        found = rows.get(end.replace(year=end.year - 1, day=day))
        return None if found is None else found.value
    for other, row in rows.items():
        if (other.year, other.month) == (end.year - 1, end.month):
            return row.value
    return None


def _series_row(
    config: SeriesConfig, rows: dict[date, Any], last_checked: str | None, cutoff: datetime
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "series_id": config.series_id, "name": config.name, "group": config.group,
        "units": config.units, "period_type": config.period_type,
        "entry_method": config.entry_method, "attribution": config.attribution,
        "note": config.note, "last_checked_utc": last_checked, "value": None,
        "period_end": None, "previous_value": None, "previous_period_end": None,
        "change": None, "year_on_year": None, "points": [], "published_date": None,
        "stale": False, "source_url": None, "flags": [],
    }  # fmt: skip
    if not rows:
        return entry
    ends = sorted(rows)
    end = ends[-1]
    latest = rows[end]
    published = latest.published_date
    entry.update(
        value=latest.value,
        period_end=end.isoformat(),
        points=[{"period_end": d.isoformat(), "value": rows[d].value} for d in ends[-POINTS:]],
        published_date=None if pd.isna(published) else published.strftime("%Y-%m-%d"),
        stale=(cutoff.date() - end).days > config.stale_after_days,
        source_url=latest.source_url,
        flags=[str(flag) for flag in latest.quality_flags],
    )
    if len(ends) > 1:
        previous = rows[ends[-2]].value
        entry.update(
            previous_value=previous,
            previous_period_end=ends[-2].isoformat(),
            change=latest.value - previous,
        )
    base = _year_ago(end, rows, config.period_type)
    if base:  # no ratio against a missing or zero year-ago value
        entry["year_on_year"] = latest.value / base - 1
    return entry


def build_board(
    analytics: DuckDBAnalytics, registry: IndustryRegistry, *, cutoff: datetime
) -> dict[str, Any]:
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    cutoff = cutoff.astimezone(UTC)
    session = NyseSessionClock(availability_delay=timedelta(0)).latest_completed_session(cutoff)
    analytics.refresh_industry_views()
    visible: dict[str, dict[date, Any]] = {}
    for row in analytics.query_industry_observations(cutoff_utc=cutoff).itertuples():
        visible.setdefault(row.series_id, {})[row.period_end.date()] = row
    checked = {
        source: at.astimezone(UTC).isoformat()
        for source, at in analytics.connection.execute(
            "SELECT source, max(fetched_at_utc) FROM industry_fetch_runs WHERE status = 'success' "
            "AND fetched_at_utc <= ? AND available_at_utc <= ? GROUP BY source",
            [cutoff, cutoff],
        ).fetchall()
    }
    series = [
        _series_row(
            item,
            visible.get(item.series_id, {}),
            checked.get(item.source or check_source_name(item.series_id)),
            cutoff,
        )
        for item in registry.series
    ]
    return {
        "cutoff_utc": cutoff.isoformat(),
        "session": session.isoformat(),
        "series": series,
        "missing": [row["series_id"] for row in series if row["value"] is None],
    }


def write_board(board: dict[str, Any], reports_dir: Path) -> Path:
    out = reports_dir / "industry" / board["session"]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "industry.json"
    path.write_text(json.dumps(board, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return path
