"""FOMC meeting calendar loaded from a hand-maintained, validated YAML file."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

DEFAULT_FOMC_PATH = Path(__file__).resolve().parents[3] / "configs" / "events" / "fomc.yaml"


@dataclass(frozen=True)
class FomcMeeting:
    start_date: date
    statement_date: date
    statement_local_time: time
    timezone: str
    sep: bool
    statement_at_utc: datetime


@dataclass(frozen=True)
class FomcCalendar:
    meetings: tuple[FomcMeeting, ...]
    sha256: str
    verified_at: date
    source_url: str

    def warnings(self, as_of: date) -> list[str]:
        """Warn (never raise) when the year after ``as_of`` has no meetings."""
        years = {meeting.start_date.year for meeting in self.meetings}
        next_year = as_of.year + 1
        if next_year in years:
            return []
        return [f"fomc calendar has no meetings for {next_year}; verified_at={self.verified_at}"]


def _parse_date(value: object, label: str) -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"fomc {label} must be a date, got {value!r}")
    return value


def _parse_meeting(item: object) -> FomcMeeting:
    if not isinstance(item, dict):
        raise ValueError("fomc meeting must be a mapping")
    missing = {
        "start_date",
        "statement_date",
        "statement_local_time",
        "timezone",
        "sep",
    } - set(item)
    if missing:
        raise ValueError(f"fomc meeting missing fields: {sorted(missing)}")
    start = _parse_date(item["start_date"], "start_date")
    statement = _parse_date(item["statement_date"], "statement_date")
    if statement != start + timedelta(days=1):
        raise ValueError(f"fomc statement_date must be the day after start_date: {start}")
    if not isinstance(item["sep"], bool):
        raise ValueError(f"fomc sep must be a bool: {start}")
    tz_name = item["timezone"]
    try:
        zone = ZoneInfo(str(tz_name))
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown IANA timezone: {tz_name}") from None
    try:
        local_time = time.fromisoformat(str(item["statement_local_time"]))
    except ValueError:
        raise ValueError(f"invalid statement_local_time: {item['statement_local_time']}") from None
    at_utc = datetime.combine(statement, local_time, tzinfo=zone).astimezone(UTC)
    return FomcMeeting(start, statement, local_time, str(tz_name), item["sep"], at_utc)


def load_fomc_calendar(path: Path = DEFAULT_FOMC_PATH) -> FomcCalendar:
    raw = path.read_bytes()
    payload = yaml.safe_load(raw)
    if not isinstance(payload, dict):
        raise ValueError(f"fomc calendar must be a mapping: {path}")
    verified_at = _parse_date(payload.get("verified_at"), "verified_at")
    source_url = payload.get("source_url")
    if not isinstance(source_url, str) or not source_url:
        raise ValueError("fomc calendar requires source_url")
    items = payload.get("meetings")
    if not isinstance(items, list) or not items:
        raise ValueError("fomc calendar requires a non-empty meetings list")
    meetings = tuple(_parse_meeting(item) for item in items)
    starts = [meeting.start_date for meeting in meetings]
    if len(set(starts)) != len(starts):
        raise ValueError("fomc calendar has duplicate meetings")
    if starts != sorted(starts):
        raise ValueError("fomc calendar meetings must be sorted by start_date")
    return FomcCalendar(
        meetings=meetings,
        sha256=hashlib.sha256(raw).hexdigest(),
        verified_at=verified_at,
        source_url=source_url,
    )
