"""Alpha Vantage EARNINGS_CALENDAR: one call for all symbols, filtered to ours.

Display only: the snapshot never feeds the earnings blackout and never writes
``earnings_schedule``. The response is CSV text and untrusted; it is stored as data.
"""

from __future__ import annotations

import csv
import io
import json
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
from uuid import UUID

import yaml
from pydantic import BaseModel, ConfigDict, Field

from quant_system.domain.models import EarningsCalendarFetch, UpcomingEarnings
from quant_system.ingestion.base import (
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)
from quant_system.ingestion.config import RetrySettings
from quant_system.ingestion.reliability import ProviderGuard, RequestBudgetExceeded

AV_SOURCE = "alpha_vantage"
AV_EARNINGS_SOURCE_VERSION = "av-earnings-calendar-v1"
AV_ENDPOINT = "https://www.alphavantage.co/query"
REQUIRED_COLUMNS = ("symbol", "reportDate")

# (url, query parameters, timeout seconds) -> response text
Transport = Callable[[str, dict[str, str], float], str]


class EarningsCalendarSettings(BaseModel):
    """Provider limits loaded from earnings_calendar.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "alpha_vantage_earnings"
    calls_per_minute: int = Field(default=5, ge=1)
    daily_call_budget: int = Field(default=1, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    horizon: str = Field(default="3month", pattern=r"^(3month|6month|12month)$")
    stale_after_days: int = Field(default=7, ge=1)
    shared_budget_provider: str = "alpha_vantage_news"
    shared_daily_call_budget: int = Field(default=25, ge=1)
    retry: RetrySettings = RetrySettings(attempts=1)
    verified_at: date
    source_urls: tuple[str, ...] = ()


def load_earnings_calendar_settings(path: Path) -> EarningsCalendarSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"earnings calendar config must be a mapping: {path}")
    return EarningsCalendarSettings.model_validate(payload)


class AllOfBudget:
    """Charge one call to several budgets; refuse (charging none) unless all allow it."""

    def __init__(self, *budgets) -> None:
        if not budgets:
            raise ValueError("at least one budget is required")
        self.budgets = budgets

    @property
    def used(self) -> int:
        return max(budget.used for budget in self.budgets)

    def consume(self) -> None:
        for budget in self.budgets:
            if budget.used >= budget.maximum_calls:
                raise RequestBudgetExceeded(
                    f"daily provider call budget exhausted ({budget.provider}:"
                    f"{budget.maximum_calls})"
                )
        for budget in self.budgets:
            budget.consume()


@dataclass(frozen=True)
class EarningsSnapshot:
    fetch: EarningsCalendarFetch
    rows: tuple[UpcomingEarnings, ...]
    provider_rows: int


class EarningsCalendarAdapter:
    name = "alpha_vantage_earnings"
    version = AV_EARNINGS_SOURCE_VERSION

    def __init__(
        self,
        *,
        api_key: str,
        horizon: str = "3month",
        timeout_seconds: float = 30,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
    ) -> None:
        if not api_key or not api_key.strip():
            raise ProviderUnavailableError("Alpha Vantage API key is not configured")
        self._api_key = api_key.strip()
        self.horizon = horizon
        self.timeout_seconds = timeout_seconds
        self.guard = guard
        self._transport = transport or _text_get

    def fetch_upcoming(
        self, symbols: Iterable[str], *, fetched_at_utc: datetime, run_id: UUID
    ) -> EarningsSnapshot:
        """One request without a symbol; rows are filtered to ``symbols`` afterwards."""
        if fetched_at_utc.utcoffset() is None:
            raise ValueError("fetched_at_utc must be timezone-aware")
        fetched_at_utc = fetched_at_utc.astimezone(UTC)
        wanted = {symbol.strip().upper() for symbol in symbols if symbol.strip()}
        params = {
            "function": "EARNINGS_CALENDAR",
            "horizon": self.horizon,
            "apikey": self._api_key,
        }

        def call() -> str:
            return self._transport(AV_ENDPOINT, params, self.timeout_seconds)

        text = self.guard.call(call) if self.guard else call()
        provider_rows = _parse_csv(text)
        rows: dict[tuple[str, date], UpcomingEarnings] = {}
        for raw in provider_rows:
            symbol = (raw.get("symbol") or "").strip().upper()
            if symbol not in wanted:
                continue
            record = _build_row(raw, symbol, fetched_at_utc, run_id)
            rows[(record.symbol, record.report_date)] = record
        ordered = tuple(rows[key] for key in sorted(rows, key=lambda k: (k[1], k[0])))
        fetch = EarningsCalendarFetch(
            source=AV_SOURCE,
            source_version=AV_EARNINGS_SOURCE_VERSION,
            fetched_at_utc=fetched_at_utc,
            available_at_utc=fetched_at_utc,
            ingestion_run_id=run_id,
            is_stale=False,
            quality_flags=(),
            row_count=len(ordered),
        )
        return EarningsSnapshot(fetch, ordered, len(provider_rows))


def _parse_csv(text: str) -> list[dict[str, str]]:
    stripped = text.lstrip()
    if stripped.startswith("{"):
        _raise_for_json_message(stripped)
    reader = csv.DictReader(io.StringIO(stripped))
    if reader.fieldnames is None or any(c not in reader.fieldnames for c in REQUIRED_COLUMNS):
        raise ProviderError("Alpha Vantage earnings calendar lacks the expected CSV header")
    return [row for row in reader]


def _raise_for_json_message(text: str) -> None:
    try:
        payload = json.loads(text)
    except ValueError:
        raise ProviderError("Alpha Vantage earnings calendar returned invalid JSON") from None
    message = ""
    if isinstance(payload, dict):
        message = str(
            payload.get("Error Message") or payload.get("Note") or payload.get("Information") or ""
        ).lower()
    if "premium" in message or ("invalid" in message and "key" in message):
        raise ProviderUnavailableError("earnings_calendar_entitlement_or_credentials_unavailable")
    if isinstance(payload, dict) and "Error Message" in payload:
        raise ProviderError("earnings_calendar_provider_rejected_request")
    raise TransientProviderError("earnings_calendar_provider_quota_or_transient_notice")


def _build_row(
    raw: dict[str, str], symbol: str, fetched_at_utc: datetime, run_id: UUID
) -> UpcomingEarnings:
    try:
        report_date = date.fromisoformat((raw.get("reportDate") or "").strip())
        fiscal_text = (raw.get("fiscalDateEnding") or "").strip()
        fiscal = date.fromisoformat(fiscal_text) if fiscal_text else None
        time_of_day = (raw.get("timeOfTheDay") or "").strip() or None
        return UpcomingEarnings(
            source=AV_SOURCE,
            source_version=AV_EARNINGS_SOURCE_VERSION,
            fetched_at_utc=fetched_at_utc,
            available_at_utc=fetched_at_utc,
            ingestion_run_id=run_id,
            is_stale=False,
            quality_flags=(),
            symbol=symbol,
            name=(raw.get("name") or "").strip(),
            report_date=report_date,
            fiscal_date_ending=fiscal,
            estimate=_parse_estimate(raw.get("estimate")),
            currency=(raw.get("currency") or "").strip(),
            time_of_day=time_of_day,
        )
    except ValueError as error:
        raise ProviderError(f"unexpected earnings calendar row for {symbol}: {error}") from None


def _parse_estimate(raw: str | None) -> float | None:
    try:
        value = float((raw or "").strip())
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _text_get(url: str, params: dict[str, str], timeout: float) -> str:
    """HTTP GET without echoing the URL (it carries the API key) in errors."""
    try:
        with urlopen(f"{url}?{urlencode(params)}", timeout=timeout) as response:
            return response.read().decode("utf-8")
    except HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise TransientProviderError(f"Alpha Vantage HTTP {error.code}") from None
        raise ProviderError(f"Alpha Vantage HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TransientProviderError("Alpha Vantage request failed") from None
    except UnicodeDecodeError:
        raise ProviderError("Alpha Vantage returned undecodable text") from None
