"""CFTC COT (TFF, futures only) adapter: leveraged-fund and asset-manager positioning.

Response text is untrusted data. ``available_at_utc`` is the fetch time, never an inferred
release time (D-S4b). Field names follow the public Socrata TFF schema (not live-verified).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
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

COT_SOURCE = "cftc"
COT_SOURCE_VERSION = "cftc-cot-tff-v1"
COT_URL = "https://publicreporting.cftc.gov/resource/gpe5-46if.json"
COT_CONTRACTS = {"13874A": "ES", "1170E1": "VIX"}
DATE_FIELD = "report_date_as_yyyy_mm_dd"
CODE_FIELD = "cftc_contract_market_code"
COT_FIELDS = (
    CODE_FIELD,
    DATE_FIELD,
    "lev_money_positions_long",
    "lev_money_positions_short",
    "asset_mgr_positions_long",
    "asset_mgr_positions_short",
    "open_interest_all",
)
NY = ZoneInfo("America/New_York")

# (url, query parameters, timeout seconds) -> decoded JSON array
Transport = Callable[[str, dict[str, object], float], list[object]]


class CftcCotSettings(BaseModel):
    """Provider limits loaded from cftc_cot.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "cftc"
    calls_per_minute: int = Field(default=10, ge=1)
    daily_call_budget: int = Field(default=20, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    page_limit: int = Field(default=1000, ge=1, le=50000)
    first_run_lookback_days: int = Field(default=3650, ge=1)
    overlap_days: int = Field(default=21, ge=0)
    retry: RetrySettings = RetrySettings()
    source_urls: tuple[str, ...] = ()


def load_cftc_cot_settings(path: Path) -> CftcCotSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"cftc cot config must be a mapping: {path}")
    return CftcCotSettings.model_validate(payload)


def resume_since(stored_max: date | None, *, today: date, lookback_days: int, overlap_days: int):
    """First run: today - lookback; later runs: stored max observation date - overlap."""
    if stored_max is None:
        return today - timedelta(days=lookback_days)
    return stored_max - timedelta(days=overlap_days)


@dataclass(frozen=True)
class CotPage:
    page: int
    observations: tuple[SurveyObservation, ...]
    skipped_future: int
    provider_rows: int


class CftcCotAdapter:
    """Page through the TFF dataset oldest first; each page is yielded as it arrives."""

    name = COT_SOURCE
    version = COT_SOURCE_VERSION

    def __init__(
        self,
        *,
        page_limit: int = 1000,
        timeout_seconds: float = 30,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.page_limit = page_limit
        self.timeout_seconds = timeout_seconds
        self.guard = guard
        self._transport = transport or _json_get

    def iter_pages(
        self, *, since: date, fetched_at_utc: datetime, run_id: UUID
    ) -> Iterator[CotPage]:
        """Yield parsed pages; raises on the first failure (earlier pages stay valid)."""
        if fetched_at_utc.utcoffset() is None:
            raise ValueError("fetched_at_utc must be timezone-aware")
        fetched_at_utc = fetched_at_utc.astimezone(UTC)
        codes = ", ".join(f"'{code}'" for code in COT_CONTRACTS)
        where = (
            f"{CODE_FIELD} in ({codes}) AND "
            f"{DATE_FIELD} >= '{since.isoformat()}T00:00:00.000'"
        )
        offset = 0
        page_number = 0
        while True:
            params: dict[str, object] = {
                "$where": where,
                "$order": f"{DATE_FIELD}, {CODE_FIELD}",
                "$limit": str(self.page_limit),
                "$offset": str(offset),
            }
            rows = self._request(params)
            page_number += 1
            observations: list[SurveyObservation] = []
            skipped = 0
            for row in rows:
                parsed = _parse_row(row, fetched_at_utc, run_id)
                if parsed is None:
                    skipped += 1
                else:
                    observations += parsed
            yield CotPage(page_number, tuple(observations), skipped, len(rows))
            if len(rows) < self.page_limit:
                return
            offset += self.page_limit

    def _request(self, params: dict[str, object]) -> list[object]:
        def call() -> list[object]:
            return self._transport(COT_URL, params, self.timeout_seconds)

        rows = self.guard.call(call) if self.guard else call()
        if not isinstance(rows, list):
            raise ProviderError("CFTC response is not a list")
        return rows


def _number(row: dict[str, object], key: str) -> float:
    value = float(str(row[key]))
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"{key} is not finite")
    return value


def _parse_row(
    row: object, fetched_at_utc: datetime, run_id: UUID
) -> list[SurveyObservation] | None:
    """Series rows for one report; None when the report date is after the fetch date (NY)."""
    if not isinstance(row, dict):
        raise ProviderError("unexpected CFTC result row")
    try:
        code = str(row[CODE_FIELD])
        if code not in COT_CONTRACTS:
            raise ValueError(f"unexpected contract code {code!r}")
        prefix = f"COT_{COT_CONTRACTS[code]}"
        observed = date.fromisoformat(str(row[DATE_FIELD])[:10])
        if observed > fetched_at_utc.astimezone(NY).date():
            return None
        lev_net = _number(row, "lev_money_positions_long") - _number(
            row, "lev_money_positions_short"
        )
        am_net = _number(row, "asset_mgr_positions_long") - _number(
            row, "asset_mgr_positions_short"
        )
        open_interest = _number(row, "open_interest_all")
        values = [
            (f"{prefix}_LEV_NET", lev_net, "contracts"),
            (f"{prefix}_AM_NET", am_net, "contracts"),
        ]
        if open_interest > 0:
            pct = lev_net / open_interest * 100
            values.append((f"{prefix}_LEV_NET_PCT_OI", pct, "percent_of_open_interest"))
        return [
            SurveyObservation(
                source=COT_SOURCE,
                source_version=COT_SOURCE_VERSION,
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
            for series_id, value, units in values
        ]
    except (KeyError, ValueError, TypeError) as error:
        raise ProviderError(f"unexpected CFTC row: {error}") from None


def _json_get(url: str, params: dict[str, object], timeout: float) -> list[object]:
    request = Request(
        f"{url}?{urlencode(params)}", headers={"User-Agent": "qlib_quant/0.1"}
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise TransientProviderError(f"CFTC HTTP {error.code}") from None
        raise ProviderUnavailableError(f"CFTC HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TransientProviderError("CFTC request failed") from None
    except ValueError:
        raise ProviderError("CFTC returned invalid JSON") from None
    if not isinstance(payload, list):
        raise ProviderError("CFTC returned a non-array payload")
    return payload
