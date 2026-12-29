"""Shared builders for events-calendar tests (fixtures -> adapters -> raw Parquet)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

from quant_system.domain.models import ManualEvent
from quant_system.events.calendar import StaleConfig
from quant_system.ingestion.earnings_calendar import EarningsCalendarAdapter
from quant_system.ingestion.fred import FredAdapter, load_macro_source_settings, release_configs
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures"
FROZEN_NOW = datetime(2026, 12, 18, 22, 0, tzinfo=UTC)
WRITTEN = datetime(2026, 12, 18, 21, 30, tzinfo=UTC)
STALE = StaleConfig(fred_release_days={10: 45}, federal_register_days=7, earnings_days=7)


def fred_transport(url, params, timeout):
    page = {"0": "release_dates_page1.json", "2": "release_dates_page2.json"}
    return json.loads((FIXTURES / "fred" / page[params["offset"]]).read_text())


def write_fred(repo: ParquetRepository, fetched: datetime = WRITTEN) -> None:
    config = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
    release = next(r for r in release_configs(config.series) if r.release_id == 10)
    run_id = uuid4()
    adapter = FredAdapter(api_key="k", page_limit=2, transport=fred_transport)
    snapshot = adapter.fetch_release_dates(release, fetched_at_utc=fetched, run_id=run_id)
    repo.write_macro_release_dates(snapshot.dates, run_id=run_id)
    repo.write_macro_release_fetches([snapshot.fetch], run_id=run_id)


def write_earnings(repo: ParquetRepository, fetched: datetime = WRITTEN) -> None:
    text = (FIXTURES / "earnings_calendar" / "horizon_3month.csv").read_text()
    adapter = EarningsCalendarAdapter(api_key="k", transport=lambda url, params, timeout: text)
    run_id = uuid4()
    snapshot = adapter.fetch_upcoming(("NVDA", "MU"), fetched_at_utc=fetched, run_id=run_id)
    repo.write_upcoming_earnings(snapshot.rows, run_id=run_id)
    repo.write_earnings_calendar_fetches([snapshot.fetch], run_id=run_id)


def write_manual(
    repo: ParquetRepository,
    *,
    title: str = "TSMC Dec revenue",
    event_date: date = date(2027, 1, 8),
    local_time: time | None = None,
    available: datetime = WRITTEN,
) -> None:
    run_id = uuid4()
    event = ManualEvent(
        event_id=uuid4(), event_type="tsmc_monthly_revenue", event_date=event_date,
        local_time=local_time, timezone="Asia/Taipei", title=title, source="manual",
        source_version="manual-events-v1", fetched_at_utc=available, available_at_utc=available,
        ingestion_run_id=run_id,
    )  # fmt: skip
    repo.write_manual_events([event], run_id=run_id)


def days_before(moment: datetime, days: int) -> datetime:
    return moment - timedelta(days=days)
