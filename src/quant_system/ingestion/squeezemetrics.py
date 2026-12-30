"""SqueezeMetrics public DIX / GEX CSV adapter: index-level estimates, display only.

Response text is untrusted data. The whole file is validated before any row is returned, and
``available_at_utc`` is the time the response arrived. The ``price`` column is not kept.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field

from quant_system.domain.models import SurveyObservation
from quant_system.ingestion.base import (
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)
from quant_system.ingestion.config import RetrySettings
from quant_system.ingestion.reliability import ProviderGuard

SQUEEZE_SOURCE = "squeezemetrics"
SQUEEZE_SOURCE_VERSION = "squeezemetrics-dix-csv-v1"
SQUEEZE_URL = "https://squeezemetrics.com/monitor/static/DIX.csv"
HEADER = "date,price,dix,gex"
MAX_BYTES = 5_000_000
NY = ZoneInfo("America/New_York")

# (url, timeout seconds) -> (body, Content-Length header or None)
Transport = Callable[[str, float], tuple[bytes, int | None]]


class RateLimitedError(ProviderError):
    """429 / 503: the source asks to back off, so no further request that day."""


class SqueezeMetricsSettings(BaseModel):
    """Provider limits loaded from squeezemetrics.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "squeezemetrics"
    calls_per_minute: int = Field(default=5, ge=1)
    daily_call_budget: int = Field(default=5, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    retry: RetrySettings = RetrySettings(attempts=1)


def load_squeezemetrics_settings(path: Path) -> SqueezeMetricsSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"squeezemetrics config must be a mapping: {path}")
    return SqueezeMetricsSettings.model_validate(payload)


@dataclass(frozen=True)
class SqueezeSnapshot:
    observations: tuple[SurveyObservation, ...]
    skipped_future: int
    fetched_at_utc: datetime


class SqueezeMetricsAdapter:
    """One GET of the whole history file."""

    name = SQUEEZE_SOURCE
    version = SQUEEZE_SOURCE_VERSION

    def __init__(
        self,
        *,
        timeout_seconds: float = 30,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.guard = guard
        self._transport = transport or _http_get

    def fetch(
        self, *, clock: Callable[[], datetime], run_id: UUID, stored_latest: date | None
    ) -> SqueezeSnapshot:
        def call() -> tuple[bytes, int | None]:
            return self._transport(SQUEEZE_URL, self.timeout_seconds)

        body, length = self.guard.call(call) if self.guard else call()
        fetched_at_utc = clock().astimezone(UTC)  # when the response arrived
        today = fetched_at_utc.astimezone(NY).date()
        rows = _parse(body, length)
        kept = [row for row in rows if row[0] <= today]
        if stored_latest is not None and (not kept or kept[-1][0] < stored_latest):
            raise ProviderError("SqueezeMetrics file ends before the stored latest date")
        observations = tuple(
            SurveyObservation(
                source=SQUEEZE_SOURCE,
                source_version=SQUEEZE_SOURCE_VERSION,
                fetched_at_utc=fetched_at_utc,
                available_at_utc=fetched_at_utc,
                ingestion_run_id=run_id,
                is_stale=False,
                quality_flags=(),
                series_id=series_id,
                observation_date=observed,
                value=value,
                units=units,
            )
            for observed, dix, gex in kept
            for series_id, value, units in (
                ("SQZME_DIX", dix, "fraction"),
                ("SQZME_GEX", gex, "usd_estimate"),
            )
        )
        return SqueezeSnapshot(observations, len(rows) - len(kept), fetched_at_utc)


def _parse(body: bytes, length: int | None) -> list[tuple[date, float, float]]:
    """(date, dix, gex) rows; any defect rejects the whole file."""
    if len(body) > MAX_BYTES:
        raise ProviderError("SqueezeMetrics response exceeds the size limit")
    if (length is not None and len(body) != length) or not body.endswith(b"\n"):
        raise ProviderError("SqueezeMetrics response is truncated")
    try:
        header, *lines = body.decode("utf-8").splitlines()
        if header != HEADER or not lines:
            raise ValueError("unexpected header or no data rows")
        rows: list[tuple[date, float, float]] = []
        for line in lines:
            day, _price, dix_text, gex_text = line.split(",")
            observed = date.fromisoformat(day)
            dix, gex = float(dix_text), float(gex_text)
            if observed.isoformat() != day or (rows and observed <= rows[-1][0]):
                raise ValueError(f"date {day!r} is not ISO or not increasing")
            if not 0 < dix < 1 or not math.isfinite(gex):
                raise ValueError(f"value out of range on {day}")
            rows.append((observed, dix, gex))
    except ValueError as error:
        raise ProviderError(f"unexpected SqueezeMetrics file: {error}") from None
    return rows


def _http_get(url: str, timeout: float) -> tuple[bytes, int | None]:
    request = Request(url, headers={"User-Agent": "market-data-client/1.0"})
    try:
        with urlopen(request, timeout=timeout) as response:
            length = response.headers.get("Content-Length")
            return response.read(MAX_BYTES + 1), int(length) if length else None
    except HTTPError as error:
        if error.code in (429, 503):
            raise RateLimitedError(f"SqueezeMetrics HTTP {error.code}") from None
        if error.code >= 500:
            raise TransientProviderError(f"SqueezeMetrics HTTP {error.code}") from None
        raise ProviderUnavailableError(f"SqueezeMetrics HTTP {error.code}") from None
    except (HTTPException, OSError, ValueError):
        raise TransientProviderError("SqueezeMetrics request failed") from None
