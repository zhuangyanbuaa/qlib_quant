# ruff: noqa: RUF001
"""Macro board (D-M1..D-M6): what was visible at the cutoff. Display only."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.fred import MacroSourceSettings
from quant_system.storage.duckdb import DuckDBAnalytics

MONTHLY_POINTS = 24
DAILY_POINTS = 250
NY = ZoneInfo("America/New_York")

# key, name, series_id, calculation, units; the order is the display order (D-M2)
METRICS = (
    ("cpi_yoy", "CPI 同比", "CPIAUCNS", "yoy", "%"),
    ("cpi_mom", "CPI 环比（季调）", "CPIAUCSL", "mom", "%"),
    ("core_pce_yoy", "核心 PCE 同比", "PCEPILFE", "yoy", "%"),
    ("core_pce_mom", "核心 PCE 环比", "PCEPILFE", "mom", "%"),
    ("payrolls_change", "非农新增就业", "PAYEMS", "diff", "万人"),
    ("unemployment", "失业率", "UNRATE", "level", "%"),
    ("real_10y", "10 年期实际利率", "DFII10", "level", "%"),
)
DAILY_SERIES = {"DFII10"}


def _months_back(day: date, months: int) -> date:
    """The first of the month ``months`` earlier; monthly observations are dated the 1st."""
    year, month = divmod(day.year * 12 + day.month - 1 - months, 12)
    return date(year, month + 1, 1)


def _calculate(kind: str, day: date, values: dict[date, float]) -> float | None:
    """One metric at one date; a missing base is None, never the nearest one (D-M3)."""
    current = values.get(day)
    if current is None or kind == "level":
        return current
    base = values.get(_months_back(day, 12 if kind == "yoy" else 1))
    if base is None:
        return None
    if kind == "diff":
        return (current - base) / 10  # thousands of persons -> 万人
    return (current / base - 1) * 100 if base else None


def _metric(
    key: str,
    name: str,
    series_id: str,
    kind: str,
    units: str,
    rows: pd.DataFrame,
    stale_after_days: int,
    cutoff: datetime,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "key": key, "name": name, "series_id": series_id, "units": units, "value": None,
        "period": None, "previous_value": None, "change": None, "released_date": None,
        "stale": True, "flags": [], "source": None, "source_version": None,
        "fetched_at_utc": None, "points": [],
    }  # fmt: skip
    if rows.empty:
        return entry
    released = rows["released_at_utc"].max().to_pydatetime()
    entry["stale"] = (cutoff - released) > timedelta(days=stale_after_days)
    by_day = {row.observation_date.date(): row for row in rows.itertuples()}
    values = {day: float(row.value) for day, row in by_day.items() if not pd.isna(row.value)}
    if not values:
        return entry
    days = sorted(values)
    end = days[-1]
    latest = by_day[end]
    daily = series_id in DAILY_SERIES
    value = _calculate(kind, end, values)
    before = (days[-2] if len(days) > 1 else None) if daily else _months_back(end, 1)
    previous = None if before is None else _calculate(kind, before, values)
    points = [
        {"period": day.isoformat(), "value": result}
        for day in days
        if (result := _calculate(kind, day, values)) is not None
    ]
    flags = [str(flag) for flag in latest.quality_flags]
    if not daily and max(by_day) > end:  # daily series are null on every holiday
        flags.append("latest_period_missing")
    entry.update(
        value=value,
        period=end.isoformat(),
        previous_value=previous,
        change=None if value is None or previous is None else value - previous,
        released_date=latest.released_at_utc.astimezone(NY).date().isoformat(),
        flags=flags,
        source=latest.source,
        source_version=latest.source_version,
        fetched_at_utc=latest.fetched_at_utc.astimezone(UTC).isoformat(),
        points=points[-(DAILY_POINTS if daily else MONTHLY_POINTS) :],
    )
    return entry


def build_board(
    analytics: DuckDBAnalytics, config: MacroSourceSettings, *, cutoff: datetime
) -> dict[str, Any]:
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    cutoff = cutoff.astimezone(UTC)
    session = NyseSessionClock(availability_delay=timedelta(0)).latest_completed_session(cutoff)
    stale_days = {item.series_id: item.stale_after_days for item in config.series}
    analytics.refresh_macro_views()
    frame = analytics.query_macro_observations(
        cutoff_utc=cutoff, series_ids=tuple({metric[2] for metric in METRICS})
    )
    series = [
        _metric(*metric, frame[frame["series_id"] == metric[2]], stale_days[metric[2]], cutoff)
        for metric in METRICS
    ]
    return {
        "cutoff_utc": cutoff.isoformat(),
        "session": session.isoformat(),
        "series": series,
        "missing": [row["key"] for row in series if row["value"] is None],
    }


def write_board(board: dict[str, Any], reports_dir: Path) -> Path:
    out = reports_dir / "macro" / board["session"]
    out.mkdir(parents=True, exist_ok=True)
    path = out / "macro.json"
    path.write_text(json.dumps(board, indent=2, sort_keys=True, allow_nan=False) + "\n")
    return path
