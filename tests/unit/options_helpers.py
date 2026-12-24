"""Shared builders for options-board tests: raw option rows and run markers into Parquet."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import OptionFetchRun, OptionQuote
from quant_system.storage.parquet import ParquetRepository

CLOCK = NyseSessionClock(availability_delay=timedelta(0))
VERSION = "yfinance-test/options-1"
GOOD = (1.0, 1.2, 0.40)  # bid, ask, iv


def fetch_time(session: date) -> datetime:
    return CLOCK.session_close_utc(session).astimezone(UTC) + timedelta(minutes=5)


def quote(
    symbol="NVDA", *, session, right, strike, bid, ask, iv, underlying=100.0,
    purpose="atm_30d", expiry=None, earnings=None, flags=("quote_time_unverified",),
    run_id: UUID, fetched=None, stale=False,
) -> OptionQuote:  # fmt: skip
    fetched = fetched or fetch_time(session)
    return OptionQuote(
        source="yahoo_options", source_version=VERSION, fetched_at_utc=fetched,
        available_at_utc=fetched, ingestion_run_id=run_id, is_stale=stale,
        quality_flags=tuple(sorted(flags)), contract_symbol=f"{symbol}{right}{strike}{purpose}",
        symbol=symbol, expiry=expiry or session + timedelta(days=31), right=right,
        strike=strike, bid=bid, ask=ask, implied_volatility=iv, underlying_price=underlying,
        underlying_time_utc=fetched - timedelta(minutes=6), quote_session=session,
        purpose=purpose, earnings_date=earnings,
    )  # fmt: skip


def pair(symbol="NVDA", *, session, iv=0.40, strike=100.0, run_id, **kwargs):
    """A usable ATM call and put (mid 1.1 each)."""
    return [
        quote(symbol, session=session, right=right, strike=strike, bid=1.0, ask=1.2, iv=iv,
              run_id=run_id, **kwargs)
        for right in ("C", "P")
    ]  # fmt: skip


def marker(symbol, session, run_id, *, status="ok", count=2, fetched=None) -> OptionFetchRun:
    fetched = fetched or fetch_time(session)
    return OptionFetchRun(
        source="yahoo_options", source_version=VERSION, fetched_at_utc=fetched,
        available_at_utc=fetched, ingestion_run_id=run_id, quality_flags=(),
        symbol=symbol, quote_session=session, row_count=count if status == "ok" else 0,
        status=status,
    )  # fmt: skip


def write(repo: ParquetRepository, quotes, markers) -> None:
    """Per run: rows first, markers last (as the CLI does)."""
    for run_id in dict.fromkeys(m.ingestion_run_id for m in markers):
        repo.write_option_quotes(
            [q for q in quotes if q.ingestion_run_id == run_id], run_id=run_id
        )
        repo.write_option_fetch_runs(
            [m for m in markers if m.ingestion_run_id == run_id], run_id=run_id
        )


def sessions_ending(last: date, count: int) -> list[date]:
    out = [last]
    while len(out) < count:
        out.append(CLOCK.calendar.previous_session(out[-1]).date())
    return out[::-1]
