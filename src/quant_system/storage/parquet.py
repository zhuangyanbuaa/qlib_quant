"""Immutable Parquet repository for raw point-in-time facts."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Iterable
from datetime import time
from pathlib import Path
from uuid import UUID

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds

from quant_system.domain.companies import ReviewedCompanyMapping
from quant_system.domain.coverage import NewsCoverageObservation
from quant_system.domain.manual_research import ManualResearchObservation
from quant_system.domain.market_context import MarketObservation
from quant_system.domain.models import (
    CompanyEvent,
    DailyPrice,
    EarningsCalendarFetch,
    EarningsSchedule,
    FederalRegisterDocument,
    MacroObservation,
    MacroReleaseDate,
    MacroReleaseFetch,
    ManualEvent,
    NewsArticle,
    OptionFetchRun,
    OptionQuote,
    ReferenceCik,
    SurveyObservation,
    UpcomingEarnings,
)
from quant_system.domain.securities import SecurityLifecycleEvent
from quant_system.domain.snapshots import IntradaySnapshot
from quant_system.storage.schemas import (
    COMPANY_EVENT_SCHEMA,
    COMPANY_MAPPING_SCHEMA,
    DAILY_PRICE_SCHEMA,
    EARNINGS_CALENDAR_FETCH_SCHEMA,
    EARNINGS_CALENDAR_UPCOMING_SCHEMA,
    EARNINGS_SCHEDULE_SCHEMA,
    FEDERAL_REGISTER_DOCUMENT_SCHEMA,
    INDUSTRY_FETCH_RUN_SCHEMA,
    INDUSTRY_OBSERVATION_SCHEMA,
    INTRADAY_SNAPSHOT_SCHEMA,
    MACRO_OBSERVATION_SCHEMA,
    MACRO_RELEASE_DATE_SCHEMA,
    MACRO_RELEASE_FETCH_SCHEMA,
    MANUAL_EVENT_SCHEMA,
    MANUAL_RESEARCH_SCHEMA,
    MARKET_OBSERVATION_SCHEMA,
    NEWS_ARTICLE_SCHEMA,
    NEWS_COVERAGE_SCHEMA,
    OPTION_FETCH_RUN_SCHEMA,
    OPTION_QUOTE_SCHEMA,
    REFERENCE_CIK_SCHEMA,
    SECURITY_LIFECYCLE_SCHEMA,
    SURVEY_OBSERVATION_SCHEMA,
    IndustryFetchRun,
    IndustryObservation,
)

_SAFE_BATCH_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def daily_prices_to_table(records: Iterable[DailyPrice]) -> pa.Table:
    """Convert validated domain records to the canonical Arrow schema."""
    rows: list[dict[str, object]] = []
    for record in records:
        row = record.model_dump(mode="python")
        row["ingestion_run_id"] = str(row["ingestion_run_id"])
        row["quality_flags"] = list(row["quality_flags"])
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=DAILY_PRICE_SCHEMA)


def news_articles_to_table(records: Iterable[NewsArticle]) -> pa.Table:
    """Convert validated news records to the canonical Arrow schema."""
    rows: list[dict[str, object]] = []
    for record in records:
        row = record.model_dump(mode="python")
        row["url"] = str(row["url"])
        row["raw_tickers"] = list(row["raw_tickers"])
        row["raw_topics"] = list(row["raw_topics"])
        row["matched_symbols"] = list(row["matched_symbols"])
        row["event_type"] = str(row["event_type"])
        row["severity"] = str(row["severity"])
        row["ingestion_run_id"] = str(row["ingestion_run_id"])
        row["quality_flags"] = list(row["quality_flags"])
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=NEWS_ARTICLE_SCHEMA)


def company_events_to_table(records: Iterable[CompanyEvent]) -> pa.Table:
    """Convert validated SEC/company-event records to the canonical Arrow schema."""
    rows: list[dict[str, object]] = []
    for record in records:
        row = record.model_dump(mode="python")
        row["filing_url"] = str(row["filing_url"])
        row["event_type"] = str(row["event_type"])
        row["severity"] = str(row["severity"])
        row["ingestion_run_id"] = str(row["ingestion_run_id"])
        row["quality_flags"] = list(row["quality_flags"])
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=COMPANY_EVENT_SCHEMA)


class ParquetRepository:
    """Write immutable partitioned datasets beneath a local data root."""

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root.resolve()
        self.daily_prices_root = self.data_root / "raw" / "prices"
        self.news_articles_root = self.data_root / "raw" / "news"
        self.company_events_root = self.data_root / "raw" / "company_events"
        self.security_lifecycle_root = self.data_root / "raw" / "security_lifecycle"
        self.reference_cik_root = self.data_root / "raw" / "reference_cik"
        self.earnings_schedule_root = self.data_root / "raw" / "earnings_schedule"
        self.news_coverage_root = self.data_root / "raw" / "news_coverage"
        self.company_mappings_root = self.data_root / "raw" / "company_mappings"
        self.manual_research_root = self.data_root / "raw" / "manual_research"
        self.intraday_snapshots_root = self.data_root / "raw" / "intraday_snapshots"
        self.market_observations_root = self.data_root / "raw" / "market_observations"
        self.macro_observations_root = self.data_root / "raw" / "macro_observations"
        self.macro_release_fetches_root = self.data_root / "raw" / "macro_release_fetches"
        self.macro_release_dates_root = self.data_root / "raw" / "macro_release_dates"
        self.manual_events_root = self.data_root / "raw" / "manual_events"
        self.federal_register_root = self.data_root / "raw" / "federal_register_documents"
        self.survey_observations_root = self.data_root / "raw" / "survey_observations"
        self.earnings_calendar_fetches_root = (
            self.data_root / "raw" / "earnings_calendar_fetches"
        )
        self.earnings_calendar_upcoming_root = (
            self.data_root / "raw" / "earnings_calendar_upcoming"
        )
        self.option_quotes_root = self.data_root / "raw" / "option_quotes"
        self.option_fetch_runs_root = self.data_root / "raw" / "option_fetch_runs"
        self.industry_observations_root = self.data_root / "raw" / "industry_observations"
        self.industry_fetch_runs_root = self.data_root / "raw" / "industry_fetch_runs"

    def write_market_observations(
        self, records: Iterable[MarketObservation], *, run_id: UUID, batch_id: str = "context"
    ) -> list[Path]:
        rows = []
        for record in records:
            if record.ingestion_run_id != run_id:
                raise ValueError("market observation run ID must match the write run")
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=MARKET_OBSERVATION_SCHEMA),
            root=self.market_observations_root,
            schema=MARKET_OBSERVATION_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="market-observation",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_market_observations(self) -> pa.Table:
        return self._read_table(self.market_observations_root, MARKET_OBSERVATION_SCHEMA)

    def write_macro_observations(
        self, records: Iterable[MacroObservation], *, run_id: UUID, batch_id: str = "fred"
    ) -> list[Path]:
        """Append macro vintages; never rewrites earlier files."""
        rows = []
        for record in records:
            if record.ingestion_run_id != run_id:
                raise ValueError("macro observation run ID must match the write run")
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=MACRO_OBSERVATION_SCHEMA),
            root=self.macro_observations_root,
            schema=MACRO_OBSERVATION_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="macro-observation",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_macro_observations(self) -> pa.Table:
        return self._read_table(self.macro_observations_root, MACRO_OBSERVATION_SCHEMA)

    def _write_simple(
        self, records, model, *, run_id: UUID, batch_id: str, root: Path, schema, name: str
    ) -> list[Path]:
        rows = []
        for record in records:
            if not isinstance(record, model):
                raise TypeError(f"expected {model.__name__}")
            if record.ingestion_run_id != run_id:
                raise ValueError(f"{name} run ID must match the write run")
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            for key, value in row.items():
                if isinstance(value, UUID):
                    row[key] = str(value)
                elif isinstance(value, time):
                    row[key] = value.strftime("%H:%M")
                elif isinstance(value, tuple):
                    row[key] = list(value)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=schema),
            root=root,
            schema=schema,
            partition_source_column="available_at_utc",
            dataset_name=name,
            run_id=run_id,
            batch_id=batch_id,
        )

    def write_macro_release_dates(
        self, records: Iterable[MacroReleaseDate], *, run_id: UUID, batch_id: str = "fred"
    ) -> list[Path]:
        """Append release-date snapshot rows; write these before the fetch marker."""
        return self._write_simple(
            records, MacroReleaseDate, run_id=run_id, batch_id=batch_id,
            root=self.macro_release_dates_root, schema=MACRO_RELEASE_DATE_SCHEMA,
            name="macro-release-date",
        )  # fmt: skip

    def write_macro_release_fetches(
        self, records: Iterable[MacroReleaseFetch], *, run_id: UUID, batch_id: str = "fred"
    ) -> list[Path]:
        return self._write_simple(
            records, MacroReleaseFetch, run_id=run_id, batch_id=batch_id,
            root=self.macro_release_fetches_root, schema=MACRO_RELEASE_FETCH_SCHEMA,
            name="macro-release-fetch",
        )  # fmt: skip

    def read_macro_release_dates(self) -> pa.Table:
        return self._read_table(self.macro_release_dates_root, MACRO_RELEASE_DATE_SCHEMA)

    def read_macro_release_fetches(self) -> pa.Table:
        return self._read_table(self.macro_release_fetches_root, MACRO_RELEASE_FETCH_SCHEMA)

    def write_federal_register_documents(
        self, records: Iterable[FederalRegisterDocument], *, run_id: UUID, batch_id: str
    ) -> list[Path]:
        """Append one page of documents; use a distinct batch_id per page of a run."""
        return self._write_simple(
            records, FederalRegisterDocument, run_id=run_id, batch_id=batch_id,
            root=self.federal_register_root, schema=FEDERAL_REGISTER_DOCUMENT_SCHEMA,
            name="federal-register-document",
        )  # fmt: skip

    def read_federal_register_documents(self) -> pa.Table:
        return self._read_table(self.federal_register_root, FEDERAL_REGISTER_DOCUMENT_SCHEMA)

    def write_survey_observations(
        self, records: Iterable[SurveyObservation], *, run_id: UUID, batch_id: str
    ) -> list[Path]:
        """Append COT / survey rows; use a distinct batch_id per page of a run."""
        return self._write_simple(
            records, SurveyObservation, run_id=run_id, batch_id=batch_id,
            root=self.survey_observations_root, schema=SURVEY_OBSERVATION_SCHEMA,
            name="survey-observation",
        )  # fmt: skip

    def read_survey_observations(self) -> pa.Table:
        return self._read_table(self.survey_observations_root, SURVEY_OBSERVATION_SCHEMA)

    def write_upcoming_earnings(
        self, records: Iterable[UpcomingEarnings], *, run_id: UUID, batch_id: str = "av"
    ) -> list[Path]:
        """Append snapshot rows; write these before the fetch marker."""
        return self._write_simple(
            records, UpcomingEarnings, run_id=run_id, batch_id=batch_id,
            root=self.earnings_calendar_upcoming_root,
            schema=EARNINGS_CALENDAR_UPCOMING_SCHEMA, name="earnings-calendar-upcoming",
        )  # fmt: skip

    def write_earnings_calendar_fetches(
        self, records: Iterable[EarningsCalendarFetch], *, run_id: UUID, batch_id: str = "av"
    ) -> list[Path]:
        return self._write_simple(
            records, EarningsCalendarFetch, run_id=run_id, batch_id=batch_id,
            root=self.earnings_calendar_fetches_root,
            schema=EARNINGS_CALENDAR_FETCH_SCHEMA, name="earnings-calendar-fetch",
        )  # fmt: skip

    def read_upcoming_earnings(self) -> pa.Table:
        return self._read_table(
            self.earnings_calendar_upcoming_root, EARNINGS_CALENDAR_UPCOMING_SCHEMA
        )

    def read_earnings_calendar_fetches(self) -> pa.Table:
        return self._read_table(
            self.earnings_calendar_fetches_root, EARNINGS_CALENDAR_FETCH_SCHEMA
        )

    def write_option_quotes(
        self, records: Iterable[OptionQuote], *, run_id: UUID, batch_id: str = "yahoo"
    ) -> list[Path]:
        """Append quote rows; write these before the run markers."""
        return self._write_simple(
            records, OptionQuote, run_id=run_id, batch_id=batch_id,
            root=self.option_quotes_root, schema=OPTION_QUOTE_SCHEMA, name="option-quote",
        )  # fmt: skip

    def write_option_fetch_runs(
        self, records: Iterable[OptionFetchRun], *, run_id: UUID, batch_id: str = "yahoo"
    ) -> list[Path]:
        return self._write_simple(
            records, OptionFetchRun, run_id=run_id, batch_id=batch_id,
            root=self.option_fetch_runs_root, schema=OPTION_FETCH_RUN_SCHEMA,
            name="option-fetch-run",
        )  # fmt: skip

    def read_option_quotes(self) -> pa.Table:
        return self._read_table(self.option_quotes_root, OPTION_QUOTE_SCHEMA)

    def read_option_fetch_runs(self) -> pa.Table:
        return self._read_table(self.option_fetch_runs_root, OPTION_FETCH_RUN_SCHEMA)

    def write_industry_observations(
        self, records: Iterable[IndustryObservation], *, run_id: UUID, batch_id: str = "industry"
    ) -> list[Path]:
        """Append industry values; write these before the run marker."""
        return self._write_simple(
            records, IndustryObservation, run_id=run_id, batch_id=batch_id,
            root=self.industry_observations_root, schema=INDUSTRY_OBSERVATION_SCHEMA,
            name="industry-observation",
        )  # fmt: skip

    def write_industry_fetch_runs(
        self, records: Iterable[IndustryFetchRun], *, run_id: UUID, batch_id: str = "industry"
    ) -> list[Path]:
        return self._write_simple(
            records, IndustryFetchRun, run_id=run_id, batch_id=batch_id,
            root=self.industry_fetch_runs_root, schema=INDUSTRY_FETCH_RUN_SCHEMA,
            name="industry-fetch-run",
        )  # fmt: skip

    def read_industry_observations(self) -> pa.Table:
        return self._read_table(self.industry_observations_root, INDUSTRY_OBSERVATION_SCHEMA)

    def read_industry_fetch_runs(self) -> pa.Table:
        return self._read_table(self.industry_fetch_runs_root, INDUSTRY_FETCH_RUN_SCHEMA)

    def write_manual_events(
        self, records: Iterable[ManualEvent], *, run_id: UUID, batch_id: str = "manual"
    ) -> list[Path]:
        """Append manual events; every entry is a new file, nothing is overwritten."""
        return self._write_simple(
            records, ManualEvent, run_id=run_id, batch_id=batch_id,
            root=self.manual_events_root, schema=MANUAL_EVENT_SCHEMA, name="manual-event",
        )  # fmt: skip

    def read_manual_events(self) -> pa.Table:
        return self._read_table(self.manual_events_root, MANUAL_EVENT_SCHEMA)

    def write_intraday_snapshots(
        self, records: Iterable[IntradaySnapshot], *, run_id: UUID, batch_id: str = "quotes"
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=INTRADAY_SNAPSHOT_SCHEMA),
            root=self.intraday_snapshots_root,
            schema=INTRADAY_SNAPSHOT_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="intraday-snapshot",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_intraday_snapshots(self) -> pa.Table:
        return self._read_table(self.intraday_snapshots_root, INTRADAY_SNAPSHOT_SCHEMA)

    def write_manual_research(
        self, records: Iterable[ManualResearchObservation], *, run_id: UUID
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            for field in ("review_id", "package_id", "parent_run_id", "ingestion_run_id"):
                row[field] = str(row[field])
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=MANUAL_RESEARCH_SCHEMA),
            root=self.manual_research_root,
            schema=MANUAL_RESEARCH_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="manual-research",
            run_id=run_id,
            batch_id="reviewed",
        )

    def read_manual_research(self) -> pa.Table:
        return self._read_table(self.manual_research_root, MANUAL_RESEARCH_SCHEMA)

    def write_company_mappings(
        self, records: Iterable[ReviewedCompanyMapping], *, run_id: UUID
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            row["aliases"] = list(record.aliases)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=COMPANY_MAPPING_SCHEMA),
            root=self.company_mappings_root,
            schema=COMPANY_MAPPING_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="company-mapping",
            run_id=run_id,
            batch_id="reviewed",
        )

    def read_company_mappings(self) -> pa.Table:
        return self._read_table(self.company_mappings_root, COMPANY_MAPPING_SCHEMA)

    def write_news_coverage(
        self, records: Iterable[NewsCoverageObservation], *, run_id: UUID, batch_id: str = "0000"
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=NEWS_COVERAGE_SCHEMA),
            root=self.news_coverage_root,
            schema=NEWS_COVERAGE_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="news-coverage",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_news_coverage(self) -> pa.Table:
        return self._read_table(self.news_coverage_root, NEWS_COVERAGE_SCHEMA)

    def write_reference_cik(
        self, records: Iterable[ReferenceCik], *, run_id: UUID, batch_id: str = "sec"
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=REFERENCE_CIK_SCHEMA),
            root=self.reference_cik_root,
            schema=REFERENCE_CIK_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="reference-cik",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_reference_cik(self) -> pa.Table:
        return self._read_table(self.reference_cik_root, REFERENCE_CIK_SCHEMA)

    def write_earnings_schedule(
        self, records: Iterable[EarningsSchedule], *, run_id: UUID, batch_id: str = "manual"
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["source_url"] = str(record.source_url)
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=EARNINGS_SCHEDULE_SCHEMA),
            root=self.earnings_schedule_root,
            schema=EARNINGS_SCHEDULE_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="earnings-schedule",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_earnings_schedule(self) -> pa.Table:
        return self._read_table(self.earnings_schedule_root, EARNINGS_SCHEDULE_SCHEMA)

    def write_security_lifecycle(
        self,
        records: Iterable[SecurityLifecycleEvent],
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        rows = []
        for record in records:
            row = record.model_dump(mode="python")
            row["ingestion_run_id"] = str(record.ingestion_run_id)
            row["quality_flags"] = list(record.quality_flags)
            rows.append(row)
        return self._write_partitioned_table(
            pa.Table.from_pylist(rows, schema=SECURITY_LIFECYCLE_SCHEMA),
            root=self.security_lifecycle_root,
            schema=SECURITY_LIFECYCLE_SCHEMA,
            partition_source_column="available_at_utc",
            dataset_name="security-lifecycle",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_security_lifecycle(self) -> pa.Table:
        return self._read_table(self.security_lifecycle_root, SECURITY_LIFECYCLE_SCHEMA)

    def write_daily_prices(
        self,
        records: Iterable[DailyPrice],
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Validate and write daily-price records without replacing prior files."""
        return self.write_daily_price_table(
            daily_prices_to_table(records),
            run_id=run_id,
            batch_id=batch_id,
        )

    def write_daily_price_table(
        self,
        table: pa.Table,
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Atomically append a canonical table partitioned by NY session month."""
        if not _SAFE_BATCH_ID.fullmatch(batch_id):
            raise ValueError("batch_id may contain only letters, numbers, '_' and '-'")
        if table.num_rows == 0:
            return []

        canonical = self._canonicalize_table(table, DAILY_PRICE_SCHEMA, "daily-price")
        partitioned = canonical.append_column(
            "year",
            pc.year(canonical["session_date_ny"]),
        ).append_column(
            "month",
            pc.month(canonical["session_date_ny"]),
        )
        basename = f"part-{run_id}-{batch_id}-{{i}}.parquet"

        self.daily_prices_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=".daily-prices-",
            dir=self.daily_prices_root,
        ) as temporary_directory:
            staging = Path(temporary_directory)
            ds.write_dataset(
                partitioned,
                base_dir=staging,
                format="parquet",
                partitioning=ds.partitioning(
                    pa.schema([pa.field("year", pa.int64()), pa.field("month", pa.int64())]),
                    flavor="hive",
                ),
                basename_template=basename,
                existing_data_behavior="error",
                max_rows_per_file=250_000,
                max_rows_per_group=64_000,
            )
            staged_files = sorted(staging.rglob("*.parquet"))
            destinations = [
                self.daily_prices_root / staged.relative_to(staging) for staged in staged_files
            ]
            collisions = [path for path in destinations if path.exists()]
            if collisions:
                raise FileExistsError(f"immutable Parquet file already exists: {collisions[0]}")

            for staged, destination in zip(staged_files, destinations, strict=True):
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(staged, destination)

        return destinations

    def write_news_articles(
        self,
        records: Iterable[NewsArticle],
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Append raw news article records partitioned by publication month."""
        table = news_articles_to_table(records)
        return self.write_news_article_table(table, run_id=run_id, batch_id=batch_id)

    def write_news_article_table(
        self,
        table: pa.Table,
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Atomically append a canonical news table."""
        return self._write_partitioned_table(
            table,
            root=self.news_articles_root,
            schema=NEWS_ARTICLE_SCHEMA,
            partition_source_column="published_at_utc",
            dataset_name="news-article",
            run_id=run_id,
            batch_id=batch_id,
        )

    def write_company_events(
        self,
        records: Iterable[CompanyEvent],
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Append raw SEC/company events partitioned by acceptance month."""
        table = company_events_to_table(records)
        return self.write_company_event_table(table, run_id=run_id, batch_id=batch_id)

    def write_company_event_table(
        self,
        table: pa.Table,
        *,
        run_id: UUID,
        batch_id: str = "0000",
    ) -> list[Path]:
        """Atomically append a canonical company-event table."""
        return self._write_partitioned_table(
            table,
            root=self.company_events_root,
            schema=COMPANY_EVENT_SCHEMA,
            partition_source_column="accepted_at_utc",
            dataset_name="company-event",
            run_id=run_id,
            batch_id=batch_id,
        )

    def read_daily_prices(self) -> pa.Table:
        """Read all raw daily-price partitions using the canonical schema."""
        files = list(self.daily_prices_root.rglob("*.parquet"))
        if not files:
            return pa.Table.from_pylist([], schema=DAILY_PRICE_SCHEMA)
        dataset = ds.dataset(
            self.daily_prices_root,
            format="parquet",
            partitioning="hive",
            exclude_invalid_files=True,
        )
        return dataset.to_table(columns=DAILY_PRICE_SCHEMA.names).cast(DAILY_PRICE_SCHEMA)

    def read_news_articles(self) -> pa.Table:
        """Read all raw news partitions using the canonical schema."""
        return self._read_table(self.news_articles_root, NEWS_ARTICLE_SCHEMA)

    def read_company_events(self) -> pa.Table:
        """Read all raw company-event partitions using the canonical schema."""
        return self._read_table(self.company_events_root, COMPANY_EVENT_SCHEMA)

    @staticmethod
    def _canonicalize_table(
        table: pa.Table,
        schema: pa.Schema,
        dataset_name: str,
    ) -> pa.Table:
        missing = set(schema.names) - set(table.column_names)
        if missing:
            raise ValueError(f"{dataset_name} table is missing columns: {sorted(missing)}")
        canonical = table.select(schema.names).cast(schema)
        null_columns = [
            field.name
            for field in schema
            if not field.nullable and canonical[field.name].null_count > 0
        ]
        if null_columns:
            raise ValueError(f"non-null {dataset_name} columns contain nulls: {null_columns}")
        return canonical.replace_schema_metadata(schema.metadata)

    @staticmethod
    def _read_table(root: Path, schema: pa.Schema) -> pa.Table:
        files = list(root.rglob("*.parquet"))
        if not files:
            return pa.Table.from_pylist([], schema=schema)
        dataset = ds.dataset(
            root,
            format="parquet",
            partitioning="hive",
            exclude_invalid_files=True,
        )
        return dataset.to_table(columns=schema.names).cast(schema)

    def _write_partitioned_table(
        self,
        table: pa.Table,
        *,
        root: Path,
        schema: pa.Schema,
        partition_source_column: str,
        dataset_name: str,
        run_id: UUID,
        batch_id: str,
    ) -> list[Path]:
        if not _SAFE_BATCH_ID.fullmatch(batch_id):
            raise ValueError("batch_id may contain only letters, numbers, '_' and '-'")
        if table.num_rows == 0:
            return []

        canonical = self._canonicalize_table(table, schema, dataset_name)
        partitioned = canonical.append_column(
            "year",
            pc.year(canonical[partition_source_column]),
        ).append_column(
            "month",
            pc.month(canonical[partition_source_column]),
        )
        basename = f"part-{run_id}-{batch_id}-{{i}}.parquet"

        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix=f".{dataset_name}s-",
            dir=root,
        ) as temporary_directory:
            staging = Path(temporary_directory)
            ds.write_dataset(
                partitioned,
                base_dir=staging,
                format="parquet",
                partitioning=ds.partitioning(
                    pa.schema([pa.field("year", pa.int64()), pa.field("month", pa.int64())]),
                    flavor="hive",
                ),
                basename_template=basename,
                existing_data_behavior="error",
                max_rows_per_file=250_000,
                max_rows_per_group=64_000,
            )
            staged_files = sorted(staging.rglob("*.parquet"))
            destinations = [root / staged.relative_to(staging) for staged in staged_files]
            collisions = [path for path in destinations if path.exists()]
            if collisions:
                raise FileExistsError(f"immutable Parquet file already exists: {collisions[0]}")

            for staged, destination in zip(staged_files, destinations, strict=True):
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(staged, destination)

        return destinations
