"""Point-in-time domain models for external market data."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StringConstraints,
    field_validator,
    model_validator,
)

from quant_system.domain.enums import EventSeverity, NewsEventType

Symbol = Annotated[
    str,
    StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=32),
]
NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
NonNegativeFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]
PositiveFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class StrictModel(BaseModel):
    """Base model that rejects undeclared fields and accidental mutation."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class IngestionMetadata(StrictModel):
    """Lineage and point-in-time metadata required on every raw record."""

    source: NonEmptyString
    source_version: NonEmptyString
    fetched_at_utc: AwareDatetime
    available_at_utc: AwareDatetime
    ingestion_run_id: UUID
    is_stale: bool = False
    quality_flags: tuple[str, ...] = ()

    @field_validator("fetched_at_utc", "available_at_utc")
    @classmethod
    def require_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
            raise ValueError("timestamp must use UTC")
        return value

    @model_validator(mode="after")
    def fetched_after_available(self) -> IngestionMetadata:
        if self.fetched_at_utc < self.available_at_utc:
            raise ValueError("fetched_at_utc must not precede available_at_utc")
        return self


class DailyPrice(IngestionMetadata):
    """Adjusted or unadjusted OHLCV values for one New York trading session."""

    symbol: Symbol
    timestamp_utc: AwareDatetime
    session_date_ny: date
    open: PositiveFloat
    high: PositiveFloat
    low: PositiveFloat
    close: PositiveFloat
    volume: Annotated[int, Field(ge=0)]
    adjusted: bool
    split_factor: PositiveFloat = 1.0
    dividend: NonNegativeFloat = 0.0

    @field_validator("timestamp_utc")
    @classmethod
    def timestamp_is_utc(cls, value: datetime) -> datetime:
        if value.utcoffset() is None or value.utcoffset().total_seconds() != 0:
            raise ValueError("timestamp_utc must use UTC")
        return value

    @model_validator(mode="after")
    def validate_bar(self) -> DailyPrice:
        if self.low > min(self.open, self.close):
            raise ValueError("low must not exceed open or close")
        if self.high < max(self.open, self.close):
            raise ValueError("high must not be below open or close")
        if self.low > self.high:
            raise ValueError("low must not exceed high")
        if self.available_at_utc < self.timestamp_utc:
            raise ValueError("price cannot be available before its bar timestamp")
        return self


class MacroObservation(IngestionMetadata):
    """A point-in-time macroeconomic observation.

    ``value`` is None for a vintage that withdrew or lacks the value (FRED ".").
    """

    series_id: NonEmptyString
    observation_date: date
    value: Annotated[float, Field(allow_inf_nan=False)] | None
    units: NonEmptyString
    released_at_utc: AwareDatetime
    # ALFRED vintage end; None means the vintage is still current (FRED 9999-12-31).
    realtime_end: date | None = None

    @model_validator(mode="after")
    def released_before_available(self) -> MacroObservation:
        if self.available_at_utc < self.released_at_utc:
            raise ValueError("macro value cannot be available before release")
        return self


class MacroReleaseFetch(IngestionMetadata):
    """One successful FRED release-calendar fetch; an empty snapshot keeps its provenance."""

    release_id: Annotated[int, Field(ge=1)]
    row_count: Annotated[int, Field(ge=0)]


class MacroReleaseDate(IngestionMetadata):
    """One scheduled release date inside a fetch snapshot (local time is inferred)."""

    release_id: Annotated[int, Field(ge=1)]
    release_name: NonEmptyString
    release_date: date
    local_time: time
    timezone: NonEmptyString
    scheduled_at_utc: AwareDatetime


ManualEventType = Literal["korea_exports", "tsmc_monthly_revenue", "sia_monthly_sales", "other"]


class ManualEvent(IngestionMetadata):
    """A human-entered dated event (raw/manual_events); text is stored as data only."""

    event_id: UUID
    event_type: ManualEventType
    event_date: date
    local_time: time | None = None
    timezone: NonEmptyString
    title: NonEmptyString
    source_url: str = ""
    note: str = ""

    @field_validator("timezone")
    @classmethod
    def _iana_timezone(cls, value: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown IANA timezone: {value}") from None
        return value


class FederalRegisterDocument(IngestionMetadata):
    """One Federal Register document as fetched; title and abstract are untrusted data."""

    document_number: NonEmptyString
    publication_date: date
    title: NonEmptyString
    type: NonEmptyString
    abstract: str | None = None
    html_url: NonEmptyString
    pdf_url: str | None = None
    agency_slugs: tuple[str, ...] = ()
    matched_query: NonEmptyString


class SurveyObservation(IngestionMetadata):
    """One weekly or daily positioning value (COT, NAAIM, AAII, SQZME); display only.

    Availability is exact: ``available_at_utc`` equals the fetch / import time (D-S4b).
    """

    series_id: Annotated[str, Field(pattern=r"^(COT|NAAIM|AAII|SQZME)_[A-Z0-9_]+$")]
    observation_date: date
    value: Annotated[float, Field(allow_inf_nan=False)]
    units: NonEmptyString

    @model_validator(mode="after")
    def available_when_fetched(self) -> SurveyObservation:
        if self.available_at_utc != self.fetched_at_utc:
            raise ValueError("survey availability must equal fetch time")
        return self


class EarningsCalendarFetch(IngestionMetadata):
    """One successful upcoming-earnings fetch; an empty snapshot keeps its provenance."""

    row_count: Annotated[int, Field(ge=0)]


class UpcomingEarnings(IngestionMetadata):
    """One provider-announced upcoming report inside a fetch snapshot (never a blackout input)."""

    symbol: Symbol
    name: str = ""
    report_date: date
    fiscal_date_ending: date | None = None
    estimate: Annotated[float, Field(allow_inf_nan=False)] | None = None
    currency: str = ""
    time_of_day: str | None = None


class OptionQuote(IngestionMetadata):
    """One near-the-money option contract inside one fetch run (display only, never a rule input).

    ``quote_session`` is null for an intraday fetch; such rows are never read as snapshots.
    """

    contract_symbol: NonEmptyString
    symbol: Symbol
    expiry: date
    right: Literal["C", "P"]
    strike: PositiveFloat
    bid: Annotated[float, Field(allow_inf_nan=False)] | None = None
    ask: Annotated[float, Field(allow_inf_nan=False)] | None = None
    last_price: Annotated[float, Field(allow_inf_nan=False)] | None = None
    last_trade_utc: AwareDatetime | None = None
    volume: Annotated[int, Field(ge=0)] | None = None
    open_interest: Annotated[int, Field(ge=0)] | None = None
    implied_volatility: Annotated[float, Field(allow_inf_nan=False)] | None = None
    underlying_price: PositiveFloat
    underlying_time_utc: AwareDatetime | None = None
    quote_session: date | None = None
    purpose: Literal["atm_30d", "post_earnings"]
    earnings_date: date | None = None

    @model_validator(mode="after")
    def available_when_fetched(self) -> OptionQuote:
        if self.available_at_utc != self.fetched_at_utc:
            raise ValueError("option quote availability must equal fetch time")
        return self


class OptionFetchRun(IngestionMetadata):
    """Marker for one symbol attempt; rows are only visible through an ``ok`` marker."""

    symbol: Symbol
    quote_session: date | None = None
    row_count: Annotated[int, Field(ge=0)]
    status: Literal["ok", "empty", "failed"]


class NewsArticle(IngestionMetadata):
    """News metadata retained for deterministic sentiment reprocessing."""

    article_id: NonEmptyString
    published_at_utc: AwareDatetime
    title: NonEmptyString
    summary: str = ""
    url: HttpUrl
    source_domain: str = ""
    canonical_url: str = ""
    dedupe_key: NonEmptyString = "unknown"
    semantic_key: NonEmptyString = "unknown"
    language: NonEmptyString = "en"
    raw_tickers: tuple[str, ...] = ()
    raw_topics: tuple[str, ...] = ()
    matched_symbols: tuple[str, ...] = ()
    event_type: NewsEventType = NewsEventType.OTHER
    severity: EventSeverity = EventSeverity.LOW
    sentiment_label: NonEmptyString = "neutral"
    sentiment_score: Annotated[float, Field(ge=-1, le=1, allow_inf_nan=False)] = 0.0

    @model_validator(mode="after")
    def published_before_available(self) -> NewsArticle:
        if self.available_at_utc < self.published_at_utc:
            raise ValueError("article cannot be available before publication")
        return self


class CompanyEvent(IngestionMetadata):
    """A timestamped SEC or company event."""

    event_id: NonEmptyString = "unknown"
    cik: NonEmptyString
    symbol: Symbol
    form_type: NonEmptyString
    accession_number: NonEmptyString
    filed_at_utc: AwareDatetime
    accepted_at_utc: AwareDatetime
    filing_url: HttpUrl
    event_type: NewsEventType = NewsEventType.SEC_FILING
    severity: EventSeverity = EventSeverity.MEDIUM

    @model_validator(mode="after")
    def validate_event_times(self) -> CompanyEvent:
        if self.accepted_at_utc < self.filed_at_utc:
            raise ValueError("accepted_at_utc must not precede filed_at_utc")
        if self.available_at_utc < self.accepted_at_utc:
            raise ValueError("event cannot be available before SEC acceptance")
        return self


class ReferenceCik(IngestionMetadata):
    """One ticker-to-CIK row from the SEC company_tickers.json snapshot."""

    symbol: Symbol
    cik: NonEmptyString
    company_name: str


class EarningsSchedule(IngestionMetadata):
    """A human-entered next earnings reaction day (raw/earnings_schedule)."""

    symbol: Symbol
    reaction_date: date
    timing: Literal["amc", "bmo"]
    source_url: HttpUrl
