"""Canonical Arrow schemas for persisted datasets."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

import pyarrow as pa
from pydantic import Field, model_validator

from quant_system.domain.models import IngestionMetadata

SCHEMA_VERSION = "1"

INGESTION_FIELDS = [
    pa.field("source", pa.string(), nullable=False),
    pa.field("source_version", pa.string(), nullable=False),
    pa.field("fetched_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("available_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
    pa.field("ingestion_run_id", pa.string(), nullable=False),
    pa.field("is_stale", pa.bool_(), nullable=False),
    pa.field("quality_flags", pa.list_(pa.string()), nullable=False),
]

MARKET_OBSERVATION_SCHEMA = pa.schema(
    [
        pa.field("series_id", pa.string(), nullable=False),
        pa.field("observed_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("observation_date", pa.date32(), nullable=False),
        pa.field("value", pa.float64(), nullable=False),
        pa.field("units", pa.string(), nullable=False),
        pa.field("label", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("input_reference", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"market_observations", b"schema_version": b"1"},
)

INTRADAY_SNAPSHOT_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("last_price", pa.float64(), nullable=False),
        pa.field("quote_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("session_date_ny", pa.date32(), nullable=False),
        pa.field("news_risk", pa.string(), nullable=False),
        pa.field("liquidity_status", pa.string(), nullable=False),
        pa.field("note", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"intraday_snapshots", b"schema_version": b"1"},
)

COMPANY_MAPPING_SCHEMA = pa.schema(
    [
        pa.field(name, pa.string(), nullable=False)
        for name in ("mapping_id", "symbol", "cik", "source_url")
    ]
    + [pa.field("aliases", pa.list_(pa.string()), nullable=False), *INGESTION_FIELDS],
    metadata={b"schema_name": b"company_mappings", b"schema_version": b"1"},
)

MANUAL_RESEARCH_SCHEMA = pa.schema(
    [
        pa.field(name, pa.string(), nullable=False)
        for name in (
            "review_id",
            "package_id",
            "package_sha256",
            "parent_run_id",
            "result_sha256",
            "result_json",
            "reviewed_by",
        )
    ]
    + [pa.field("signal_session", pa.date32(), nullable=False), *INGESTION_FIELDS],
    metadata={b"schema_name": b"manual_research", b"schema_version": b"1"},
)

SECURITY_LIFECYCLE_SCHEMA = pa.schema(
    [
        pa.field(name, pa.string(), nullable=False)
        for name in (
            "event_id",
            "security_id",
            "symbol",
            "event_type",
            "successor_symbol",
            "successor_security_id",
            "source_url",
        )
    ]
    + [pa.field("effective_session", pa.date32(), nullable=False), *INGESTION_FIELDS],
    metadata={b"schema_name": b"security_lifecycle", b"schema_version": b"1"},
)

NEWS_COVERAGE_SCHEMA = pa.schema(
    [
        pa.field(name, pa.string(), nullable=False)
        for name in ("coverage_id", "symbol", "channel", "result", "reason")
    ]
    + [
        pa.field("window_start_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("window_end_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("rows_returned", pa.int64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"news_coverage", b"schema_version": b"1"},
)

DAILY_PRICE_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("timestamp_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("session_date_ny", pa.date32(), nullable=False),
        pa.field("open", pa.float64(), nullable=False),
        pa.field("high", pa.float64(), nullable=False),
        pa.field("low", pa.float64(), nullable=False),
        pa.field("close", pa.float64(), nullable=False),
        pa.field("volume", pa.int64(), nullable=False),
        pa.field("adjusted", pa.bool_(), nullable=False),
        pa.field("split_factor", pa.float64(), nullable=False),
        pa.field("dividend", pa.float64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"daily_prices", b"schema_version": SCHEMA_VERSION.encode()},
)

MACRO_OBSERVATION_SCHEMA = pa.schema(
    [
        pa.field("series_id", pa.string(), nullable=False),
        pa.field("observation_date", pa.date32(), nullable=False),
        pa.field("value", pa.float64(), nullable=True),
        pa.field("units", pa.string(), nullable=False),
        pa.field("released_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("realtime_end", pa.date32(), nullable=True),
        *INGESTION_FIELDS,
    ],
    metadata={
        b"schema_name": b"macro_observations",
        b"schema_version": b"2",
    },
)

NEWS_ARTICLE_SCHEMA = pa.schema(
    [
        pa.field("article_id", pa.string(), nullable=False),
        pa.field("published_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("summary", pa.string(), nullable=False),
        pa.field("url", pa.string(), nullable=False),
        pa.field("source_domain", pa.string(), nullable=False),
        pa.field("canonical_url", pa.string(), nullable=False),
        pa.field("dedupe_key", pa.string(), nullable=False),
        pa.field("semantic_key", pa.string(), nullable=False),
        pa.field("language", pa.string(), nullable=False),
        pa.field("raw_tickers", pa.list_(pa.string()), nullable=False),
        pa.field("raw_topics", pa.list_(pa.string()), nullable=False),
        pa.field("matched_symbols", pa.list_(pa.string()), nullable=False),
        pa.field("event_type", pa.string(), nullable=False),
        pa.field("severity", pa.string(), nullable=False),
        pa.field("sentiment_label", pa.string(), nullable=False),
        pa.field("sentiment_score", pa.float64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"news_articles", b"schema_version": SCHEMA_VERSION.encode()},
)

COMPANY_EVENT_SCHEMA = pa.schema(
    [
        pa.field("event_id", pa.string(), nullable=False),
        pa.field("cik", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("form_type", pa.string(), nullable=False),
        pa.field("accession_number", pa.string(), nullable=False),
        pa.field("filed_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("accepted_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("filing_url", pa.string(), nullable=False),
        pa.field("event_type", pa.string(), nullable=False),
        pa.field("severity", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"company_events", b"schema_version": SCHEMA_VERSION.encode()},
)

REFERENCE_CIK_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("cik", pa.string(), nullable=False),
        pa.field("company_name", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"reference_cik", b"schema_version": SCHEMA_VERSION.encode()},
)

EARNINGS_SCHEDULE_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("reaction_date", pa.date32(), nullable=False),
        pa.field("timing", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"earnings_schedule", b"schema_version": SCHEMA_VERSION.encode()},
)

MACRO_RELEASE_FETCH_SCHEMA = pa.schema(
    [
        pa.field("release_id", pa.int64(), nullable=False),
        pa.field("row_count", pa.int64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"macro_release_fetches", b"schema_version": b"1"},
)

MACRO_RELEASE_DATE_SCHEMA = pa.schema(
    [
        pa.field("release_id", pa.int64(), nullable=False),
        pa.field("release_name", pa.string(), nullable=False),
        pa.field("release_date", pa.date32(), nullable=False),
        pa.field("local_time", pa.string(), nullable=False),
        pa.field("timezone", pa.string(), nullable=False),
        pa.field("scheduled_at_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"macro_release_dates", b"schema_version": b"1"},
)

MANUAL_EVENT_SCHEMA = pa.schema(
    [
        pa.field("event_id", pa.string(), nullable=False),
        pa.field("event_type", pa.string(), nullable=False),
        pa.field("event_date", pa.date32(), nullable=False),
        pa.field("local_time", pa.string(), nullable=True),
        pa.field("timezone", pa.string(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("note", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"manual_events", b"schema_version": b"1"},
)

FEDERAL_REGISTER_DOCUMENT_SCHEMA = pa.schema(
    [
        pa.field("document_number", pa.string(), nullable=False),
        pa.field("publication_date", pa.date32(), nullable=False),
        pa.field("title", pa.string(), nullable=False),
        pa.field("type", pa.string(), nullable=False),
        pa.field("abstract", pa.string(), nullable=True),
        pa.field("html_url", pa.string(), nullable=False),
        pa.field("pdf_url", pa.string(), nullable=True),
        pa.field("agency_slugs", pa.list_(pa.string()), nullable=False),
        pa.field("matched_query", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"federal_register_documents", b"schema_version": b"1"},
)

EARNINGS_CALENDAR_FETCH_SCHEMA = pa.schema(
    [
        pa.field("row_count", pa.int64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"earnings_calendar_fetches", b"schema_version": b"1"},
)

EARNINGS_CALENDAR_UPCOMING_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("name", pa.string(), nullable=False),
        pa.field("report_date", pa.date32(), nullable=False),
        pa.field("fiscal_date_ending", pa.date32(), nullable=True),
        pa.field("estimate", pa.float64(), nullable=True),
        pa.field("currency", pa.string(), nullable=False),
        pa.field("time_of_day", pa.string(), nullable=True),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"earnings_calendar_upcoming", b"schema_version": b"1"},
)

OPTION_QUOTE_SCHEMA = pa.schema(
    [
        pa.field("contract_symbol", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("expiry", pa.date32(), nullable=False),
        pa.field("right", pa.string(), nullable=False),
        pa.field("strike", pa.float64(), nullable=False),
        pa.field("bid", pa.float64(), nullable=True),
        pa.field("ask", pa.float64(), nullable=True),
        pa.field("last_price", pa.float64(), nullable=True),
        pa.field("last_trade_utc", pa.timestamp("us", tz="UTC"), nullable=True),
        pa.field("volume", pa.int64(), nullable=True),
        pa.field("open_interest", pa.int64(), nullable=True),
        pa.field("implied_volatility", pa.float64(), nullable=True),
        pa.field("underlying_price", pa.float64(), nullable=False),
        pa.field("underlying_time_utc", pa.timestamp("us", tz="UTC"), nullable=True),
        pa.field("quote_session", pa.date32(), nullable=True),
        pa.field("purpose", pa.string(), nullable=False),
        pa.field("earnings_date", pa.date32(), nullable=True),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"option_quotes", b"schema_version": b"1"},
)

OPTION_FETCH_RUN_SCHEMA = pa.schema(
    [
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("quote_session", pa.date32(), nullable=True),
        pa.field("row_count", pa.int64(), nullable=False),
        pa.field("status", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"option_fetch_runs", b"schema_version": b"1"},
)

SURVEY_OBSERVATION_SCHEMA = pa.schema(
    [
        pa.field("series_id", pa.string(), nullable=False),
        pa.field("observation_date", pa.date32(), nullable=False),
        pa.field("value", pa.float64(), nullable=False),
        pa.field("units", pa.string(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"survey_observations", b"schema_version": b"1"},
)


class IndustryObservation(IngestionMetadata):
    """One semiconductor-industry value (raw/industry_observations); display only.

    Availability is the fetch / entry time; values are never backdated (D-I13).
    """

    series_id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    period_start: date | None = None
    period_end: date
    period_type: Literal["month", "quarter", "year", "instant"]
    value: Annotated[float, Field(allow_inf_nan=False)]
    units: Annotated[str, Field(min_length=1)]
    entry_method: Literal["api", "agent"]
    source_url: Annotated[str, Field(pattern=r"^https://")]
    source_locator: Annotated[str, Field(min_length=1, max_length=200)]
    published_date: date | None = None

    @model_validator(mode="after")
    def available_when_fetched(self) -> IndustryObservation:
        if self.available_at_utc != self.fetched_at_utc:
            raise ValueError("industry availability must equal fetch time")
        return self


class IndustryFetchRun(IngestionMetadata):
    """Marker of one source check, written last; rows are visible only through ``success``."""

    status: Literal["success", "failed"]
    rows_seen: Annotated[int, Field(ge=0)]
    rows_written: Annotated[int, Field(ge=0)]


INDUSTRY_OBSERVATION_SCHEMA = pa.schema(
    [
        pa.field("series_id", pa.string(), nullable=False),
        pa.field("period_start", pa.date32(), nullable=True),
        pa.field("period_end", pa.date32(), nullable=False),
        pa.field("period_type", pa.string(), nullable=False),
        pa.field("value", pa.float64(), nullable=False),
        pa.field("units", pa.string(), nullable=False),
        pa.field("entry_method", pa.string(), nullable=False),
        pa.field("source_url", pa.string(), nullable=False),
        pa.field("source_locator", pa.string(), nullable=False),
        pa.field("published_date", pa.date32(), nullable=True),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"industry_observations", b"schema_version": b"1"},
)

INDUSTRY_FETCH_RUN_SCHEMA = pa.schema(
    [
        pa.field("status", pa.string(), nullable=False),
        pa.field("rows_seen", pa.int64(), nullable=False),
        pa.field("rows_written", pa.int64(), nullable=False),
        *INGESTION_FIELDS,
    ],
    metadata={b"schema_name": b"industry_fetch_runs", b"schema_version": b"1"},
)
