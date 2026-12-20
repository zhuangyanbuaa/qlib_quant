"""FRED/ALFRED adapter: every vintage of a series as a point-in-time macro record.

Release timestamps are inferred (release date plus the configured local release time), so
every row carries the ``inferred`` quality flag.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from quant_system.domain.models import MacroObservation, MacroReleaseDate, MacroReleaseFetch
from quant_system.ingestion.base import (
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)
from quant_system.ingestion.config import RetrySettings
from quant_system.ingestion.reliability import ProviderGuard

FRED_BASE_URL = "https://api.stlouisfed.org/fred"
SERIES_OBSERVATIONS_PATH = "/series/observations"
FRED_SOURCE = "fred"
FRED_SOURCE_VERSION = "fred-alfred-v1"
RELEASE_DATES_PATH = "/release/dates"
FRED_RELEASE_SOURCE_VERSION = "fred-release-dates-v1"
RELEASE_DATES_MAX_LIMIT = 10000
REALTIME_START_ALL = "1776-07-04"
REALTIME_END_OPEN = "9999-12-31"

# (url, query parameters, timeout seconds) -> decoded JSON object
Transport = Callable[[str, dict[str, str], float], dict[str, object]]


class MacroSeriesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    series_id: str = Field(min_length=1)
    release_id: int = Field(ge=1)
    release_name: str = Field(min_length=1)
    local_time: time
    timezone: str
    units: str = Field(min_length=1)
    stale_after_days: int = Field(ge=1)

    @field_validator("timezone")
    @classmethod
    def _iana_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown IANA timezone: {value}") from None
        return value

    @field_validator("local_time", mode="before")
    @classmethod
    def _parse_local_time(cls, value: object) -> object:
        if isinstance(value, str):
            return time.fromisoformat(value)
        return value


class MacroSourceSettings(BaseModel):
    """Provider limits and series list loaded from macro.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "fred"
    calls_per_minute: int = Field(default=60, ge=1)
    daily_call_budget: int = Field(default=200, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    page_limit: int = Field(default=100000, ge=1, le=100000)
    retry: RetrySettings = RetrySettings()
    verified_at: date
    source_urls: tuple[str, ...] = ()
    series: tuple[MacroSeriesConfig, ...]


def load_macro_source_settings(path: Path) -> MacroSourceSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"macro source config must be a mapping: {path}")
    settings = MacroSourceSettings.model_validate(payload)
    ids = [item.series_id for item in settings.series]
    if len(set(ids)) != len(ids):
        raise ValueError("macro source config has duplicate series_id")
    release_configs(settings.series)  # rejects inconsistent release names or times
    return settings


def release_time_utc(release_date: date, local_time: time, timezone: str) -> datetime:
    """Convert a local release date and wall-clock time to UTC (DST-aware)."""
    wall_time = local_time.replace(tzinfo=None)
    local = datetime.combine(release_date, wall_time, tzinfo=ZoneInfo(timezone))
    return local.astimezone(UTC)


@dataclass(frozen=True)
class MacroReleaseConfig:
    """One FRED release derived from the series config (series sharing a release_id)."""

    release_id: int
    release_name: str
    local_time: time
    timezone: str


def release_configs(series: tuple[MacroSeriesConfig, ...]) -> tuple[MacroReleaseConfig, ...]:
    """Group series by release_id; the official FRED name must agree across members."""
    grouped: dict[int, list[MacroSeriesConfig]] = {}
    for item in series:
        grouped.setdefault(item.release_id, []).append(item)
    configs = []
    for release_id, members in sorted(grouped.items()):
        if len({(m.local_time, m.timezone) for m in members}) != 1:
            raise ValueError(f"release {release_id} series disagree on release time or timezone")
        if len({m.release_name for m in members}) != 1:
            raise ValueError(f"release {release_id} series disagree on release_name")
        configs.append(
            MacroReleaseConfig(
                release_id=release_id,
                release_name=members[0].release_name,
                local_time=members[0].local_time,
                timezone=members[0].timezone,
            )
        )
    return tuple(configs)


@dataclass(frozen=True)
class FredReleaseSnapshot:
    fetch: MacroReleaseFetch
    dates: tuple[MacroReleaseDate, ...]
    pages: int


@dataclass(frozen=True)
class FredFetchResult:
    observations: tuple[MacroObservation, ...]
    skipped_future: int
    pages: int


class FredAdapter:
    """Fetch all ALFRED vintages of a series (observations by real-time period)."""

    name = FRED_SOURCE
    version = FRED_SOURCE_VERSION

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 30,
        page_limit: int = 100000,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ProviderUnavailableError("FRED API key is not configured")
        self._api_key = api_key.strip()
        self.timeout_seconds = timeout_seconds
        self.page_limit = page_limit
        self.guard = guard
        self._transport = transport or _json_get

    def fetch_series(
        self,
        series: MacroSeriesConfig,
        *,
        fetched_at_utc: datetime,
        run_id: UUID,
    ) -> FredFetchResult:
        """Fetch every page, then build records; raises before returning partial data."""
        if fetched_at_utc.utcoffset() is None:
            raise ValueError("fetched_at_utc must be timezone-aware")
        fetched_at_utc = fetched_at_utc.astimezone(UTC)
        rows: list[dict[str, object]] = []
        offset = 0
        pages = 0
        while True:
            params = {
                "series_id": series.series_id,
                "api_key": self._api_key,
                "file_type": "json",
                "realtime_start": REALTIME_START_ALL,
                "realtime_end": REALTIME_END_OPEN,
                "output_type": "1",
                "limit": str(self.page_limit),
                "offset": str(offset),
            }
            payload = self._request(params)
            pages += 1
            page = payload.get("observations")
            if not isinstance(page, list):
                raise ProviderError(f"FRED response for {series.series_id} lacks observations")
            rows.extend(item for item in page if isinstance(item, dict))
            offset += len(page)
            count = payload.get("count")
            if not page or (isinstance(count, int) and offset >= count):
                break
            if not isinstance(count, int) and len(page) < self.page_limit:
                break
        return self._build(series, rows, fetched_at_utc, run_id, pages)

    def fetch_release_dates(
        self,
        release: MacroReleaseConfig,
        *,
        fetched_at_utc: datetime,
        run_id: UUID,
    ) -> FredReleaseSnapshot:
        """Fetch every page of a release's dates, then build the snapshot (all or nothing)."""
        if fetched_at_utc.utcoffset() is None:
            raise ValueError("fetched_at_utc must be timezone-aware")
        fetched_at_utc = fetched_at_utc.astimezone(UTC)
        limit = min(self.page_limit, RELEASE_DATES_MAX_LIMIT)
        rows: list[dict[str, object]] = []
        offset = 0
        pages = 0
        while True:
            params = {
                "release_id": str(release.release_id),
                "api_key": self._api_key,
                "file_type": "json",
                "include_release_dates_with_no_data": "true",
                "sort_order": "asc",
                "limit": str(limit),
                "offset": str(offset),
            }
            payload = self._request(params, path=RELEASE_DATES_PATH)
            pages += 1
            page = payload.get("release_dates")
            if not isinstance(page, list):
                raise ProviderError(
                    f"FRED response for release {release.release_id} lacks release_dates"
                )
            rows.extend(item for item in page if isinstance(item, dict))
            offset += len(page)
            count = payload.get("count")
            if not page or (isinstance(count, int) and offset >= count):
                break
            if not isinstance(count, int) and len(page) < limit:
                break
        flags = ("inferred",)
        dates: dict[date, MacroReleaseDate] = {}
        for row in rows:
            try:
                release_date = date.fromisoformat(str(row["date"]))
            except (KeyError, ValueError) as error:
                raise ProviderError(
                    f"unexpected FRED release date for {release.release_id}: {error}"
                ) from None
            dates[release_date] = MacroReleaseDate(
                source=FRED_SOURCE,
                source_version=FRED_RELEASE_SOURCE_VERSION,
                fetched_at_utc=fetched_at_utc,
                available_at_utc=fetched_at_utc,
                ingestion_run_id=run_id,
                is_stale=False,
                quality_flags=flags,
                release_id=release.release_id,
                release_name=release.release_name,
                release_date=release_date,
                local_time=release.local_time.replace(tzinfo=None),
                timezone=release.timezone,
                scheduled_at_utc=release_time_utc(
                    release_date, release.local_time, release.timezone
                ),
            )
        ordered = tuple(dates[key] for key in sorted(dates))
        fetch = MacroReleaseFetch(
            source=FRED_SOURCE,
            source_version=FRED_RELEASE_SOURCE_VERSION,
            fetched_at_utc=fetched_at_utc,
            available_at_utc=fetched_at_utc,
            ingestion_run_id=run_id,
            is_stale=False,
            quality_flags=(),
            release_id=release.release_id,
            row_count=len(ordered),
        )
        return FredReleaseSnapshot(fetch, ordered, pages)

    def _request(
        self, params: dict[str, str], *, path: str = SERIES_OBSERVATIONS_PATH
    ) -> dict[str, object]:
        url = FRED_BASE_URL + path

        def call() -> dict[str, object]:
            return self._transport(url, params, self.timeout_seconds)

        return self.guard.call(call) if self.guard else call()

    @staticmethod
    def _build(
        series: MacroSeriesConfig,
        rows: list[dict[str, object]],
        fetched_at_utc: datetime,
        run_id: UUID,
        pages: int,
    ) -> FredFetchResult:
        try:
            starts = [date.fromisoformat(str(row["realtime_start"])) for row in rows]
        except (KeyError, ValueError) as error:
            raise ProviderError(f"unexpected FRED row for {series.series_id}: {error}") from None
        first_vintage = min(starts) if starts else None
        records: list[MacroObservation] = []
        skipped = 0
        for row, start in zip(rows, starts, strict=True):
            released = release_time_utc(start, series.local_time, series.timezone)
            if released > fetched_at_utc:
                skipped += 1
                continue
            try:
                observation_date = date.fromisoformat(str(row["date"]))
                realtime_end = date.fromisoformat(str(row["realtime_end"]))
            except (KeyError, ValueError) as error:
                raise ProviderError(
                    f"unexpected FRED row for {series.series_id}: {error}"
                ) from None
            value = _parse_value(row.get("value"))
            flags = ["inferred"]
            if start == first_vintage:
                flags.append("alfred_first_vintage")
            if value is None:
                flags.append("missing_value")
            records.append(
                MacroObservation(
                    source=FRED_SOURCE,
                    source_version=FRED_SOURCE_VERSION,
                    fetched_at_utc=fetched_at_utc,
                    available_at_utc=released,
                    ingestion_run_id=run_id,
                    is_stale=False,
                    quality_flags=tuple(flags),
                    series_id=series.series_id,
                    observation_date=observation_date,
                    value=value,
                    units=series.units,
                    released_at_utc=released,
                    realtime_end=None if realtime_end == date(9999, 12, 31) else realtime_end,
                )
            )
        return FredFetchResult(tuple(records), skipped, pages)


def _parse_value(raw: object) -> float | None:
    try:
        value = float(str(raw))
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _json_get(url: str, params: dict[str, str], timeout: float) -> dict[str, object]:
    """HTTP GET without echoing the URL (it carries the API key) in errors."""
    request = Request(f"{url}?{urlencode(params)}", headers={"User-Agent": "qlib_quant/0.1"})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise TransientProviderError(f"FRED HTTP {error.code}") from None
        raise ProviderUnavailableError(f"FRED HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TransientProviderError("FRED request failed") from None
    except ValueError:
        raise ProviderError("FRED returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ProviderError("FRED returned a non-object payload")
    return payload
