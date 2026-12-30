"""Incremental daily-price update orchestration."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.ingestion.base import DailyPriceProvider, ProviderBatchResult, ProviderError
from quant_system.ingestion.reliability import ProviderGuard, RequestBudgetExceeded
from quant_system.logging import get_logger
from quant_system.quality.prices import split_basis_mismatches
from quant_system.quality.reports import PipelineStatus, PriceUpdateReport
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.lifecycle import LifecycleResolver

logger = get_logger(__name__)

# A re-fetched bar is a revision only when OHLC moves more than this; it is above routine
# quarterly dividend adjustments and far below any split.
# shortcut: dividend-adjustment seams are not repaired; store unadjusted prices if exact
# total return is ever needed.
REVISION_TOLERANCE = 0.02


@dataclass(frozen=True)
class PriceUpdateConfig:
    """Operational limits and safety gates for daily updates."""

    bootstrap_start: date
    core_symbols: tuple[str, ...] = ("SPY", "QQQ")
    overlap_sessions: int = 2
    stale_after_sessions: int = 1
    max_failure_fraction: float = 0.10
    batch_size: int = 25
    max_workers: int = 2

    def __post_init__(self) -> None:
        if self.overlap_sessions < 0 or self.stale_after_sessions < 0:
            raise ValueError("session counts must be non-negative")
        if self.batch_size < 1 or self.max_workers < 1:
            raise ValueError("batch_size and max_workers must be positive")
        if not 0 <= self.max_failure_fraction <= 1:
            raise ValueError("max_failure_fraction must be between 0 and 1")


class PriceUpdateService:
    """Update lagging symbols while preserving last-known-good facts on failure."""

    def __init__(
        self,
        *,
        provider: DailyPriceProvider,
        guard: ProviderGuard,
        repository: ParquetRepository,
        database_path: Path,
        report_directory: Path,
        config: PriceUpdateConfig,
        clock: NyseSessionClock | None = None,
    ) -> None:
        self.provider = provider
        self.guard = guard
        self.repository = repository
        self.database_path = database_path
        self.report_directory = report_directory
        self.config = config
        self.clock = clock or NyseSessionClock()

    def run(
        self,
        symbols: tuple[str, ...],
        *,
        now_utc: datetime | None = None,
        run_id: UUID | None = None,
        full_refresh: bool = False,
        backfill_start: date | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> tuple[PriceUpdateReport, Path]:
        """Execute one bounded update and return its persisted quality report.

        `now_utc` is the run start; `clock` gives the arrival time of fetched data.
        """
        started_at = self._normalize_now(now_utc)
        arrival = self._arrival_clock(now_utc, clock)
        run_id = run_id or uuid4()
        provider_calls_before = self.guard.attempts_used
        requested = tuple(
            sorted(
                set(symbol.upper() for symbol in symbols)
                | set(symbol.upper() for symbol in self.config.core_symbols)
            )
        )
        if not requested:
            raise ValueError("at least one symbol is required")
        expected_session = self.clock.latest_completed_session(started_at)
        original_requested = requested
        resolver = LifecycleResolver.from_repository(self.repository)
        lifecycle_as_of = started_at.astimezone(ZoneInfo("America/New_York")).date()
        mappings = {}
        inactive = {}
        event_ids = {}
        targets = set()
        for symbol in requested:
            resolved = resolver.resolve(symbol, as_of=lifecycle_as_of, cutoff_utc=started_at)
            if resolved.event_ids:
                event_ids[symbol] = resolved.event_ids
            if symbol in self.config.core_symbols and (
                not resolved.active or resolved.symbol != symbol
            ):
                inactive[symbol] = resolved.reason or "core_symbol_changed"
                targets.add(symbol)  # Keep critical failures in the gate and denominator.
            elif not resolved.active:
                inactive[symbol] = resolved.reason
            else:
                targets.add(resolved.symbol)
                if resolved.symbol != symbol:
                    mappings[symbol] = resolved.symbol
        requested = tuple(sorted(targets))
        logger.info(
            "price_update_started",
            extra={
                "run_id": str(run_id),
                "provider": self.provider.name,
                "expected_session": expected_session.isoformat(),
                "requested_symbol_count": len(requested),
            },
        )

        with DuckDBAnalytics(
            self.database_path,
            self.repository.daily_prices_root,
        ) as analytics:
            analytics.refresh_views()
            latest_before = analytics.latest_sessions(requested)

        up_to_date = tuple(
            symbol
            for symbol in requested
            if latest_before.get(symbol, date.min) >= expected_session and symbol not in inactive
        )
        # Backfill applies only to caller-listed symbols; core symbols are added as usual.
        backfill = (
            {mappings.get(s.upper(), s.upper()) for s in symbols} - set(inactive)
            if backfill_start
            else set()
        )

        def start_dates(names: tuple[str, ...], everyone: bool = True) -> dict[str, date]:
            earliest = self._earliest_sessions(names)
            return {
                **(earliest if everyone else {}),
                **{
                    s: min(earliest.get(s, backfill_start), backfill_start)
                    for s in names
                    if s in backfill
                },
            }

        lagging = tuple(
            symbol
            for symbol in requested
            if symbol not in inactive
            and (full_refresh or symbol in backfill or symbol not in up_to_date)
        )
        starts = start_dates(lagging, everyone=full_refresh) if full_refresh or backfill else None
        # No stored bars -> date.max, so every new bar of that symbol counts as backfill.
        stored = self._earliest_sessions(tuple(backfill)) if backfill else {}
        stored_earliest = {s: stored.get(s, date.max) for s in backfill}
        batches = self._build_batches(lagging, latest_before, starts)
        logger.info(
            "price_update_batches_planned",
            extra={
                "run_id": str(run_id),
                "up_to_date_symbol_count": len(up_to_date),
                "lagging_symbol_count": len(lagging),
                "batch_count": len(batches),
            },
        )
        batch_results, failed = self._fetch_batches(batches, expected_session)
        arrived_at = arrival()

        warnings: dict[str, str] = {}
        empty: set[str] = set()
        provider_bars = []
        for _batch_number, result in batch_results:
            provider_bars.extend(result.bars)
            empty.update(result.empty_symbols)
            failed.update(result.errors)
            warnings.update(result.warnings)

        rejected_lifecycle_rows: dict[str, int] = {}

        def build(bars, batch_id: str, fetched_at: datetime) -> int:
            records = self._to_records(
                bars,
                requested=requested,
                expected_session=expected_session,
                resolver=resolver,
                started_at=started_at,
                fetched_at=fetched_at,
                run_id=run_id,
                warnings=warnings,
                rejected=rejected_lifecycle_rows,
                stored_earliest=stored_earliest,
            )
            records = self._apply_write_rules(records, fetched_at)
            if records:
                written_files.extend(
                    self.repository.write_daily_prices(records, run_id=run_id, batch_id=batch_id)
                )
            return len(records)

        written_files: list[Path] = []
        rows_written = build(provider_bars, "provider", arrived_at)

        pending = self._split_mismatches(requested, expected_session)
        if pending:
            starts = start_dates(tuple(pending))
            refresh_results, _failed = self._fetch_batches(
                self._build_batches(tuple(sorted(pending)), {}, starts), expected_session
            )
            refreshed_at = arrival()
            refresh_bars = [bar for _n, result in refresh_results for bar in result.bars]
            rows_written += build(refresh_bars, "refresh", refreshed_at)
            # Failures stay out of `failed`: the next run's check re-detects and retries.
            for symbol in self._split_mismatches(tuple(pending), expected_session):
                warnings[symbol] = ";".join(
                    filter(None, (warnings.get(symbol), "split_refresh_pending"))
                )

        with DuckDBAnalytics(
            self.database_path,
            self.repository.daily_prices_root,
        ) as analytics:
            analytics.refresh_views()
            latest_after = analytics.latest_sessions(requested)

        updated = tuple(
            symbol
            for symbol in lagging
            if latest_after.get(symbol, date.min) > latest_before.get(symbol, date.min)
        )
        unchanged = tuple(
            symbol
            for symbol in lagging
            if symbol not in updated and symbol not in failed and symbol not in empty
        )
        missing_sessions = {
            symbol: lag
            for symbol in requested
            if (lag := self._session_lag(latest_after.get(symbol), expected_session)) > 0
        }
        stale = tuple(
            symbol
            for symbol, lag in missing_sessions.items()
            if lag > self.config.stale_after_sessions
        )
        blocked_reasons = self._blocked_reasons(
            requested=requested,
            latest_after=latest_after,
            expected_session=expected_session,
            failed=failed,
            empty=empty,
        ) + tuple(
            f"core_symbol_inactive:{symbol}"
            for symbol in self.config.core_symbols
            if symbol in inactive
        )
        if blocked_reasons:
            status = PipelineStatus.BLOCKED
        elif failed or empty or stale or warnings:
            status = PipelineStatus.DEGRADED
        else:
            status = PipelineStatus.SUCCESS

        report = PriceUpdateReport(
            run_id=run_id,
            started_at_utc=started_at,
            completed_at_utc=datetime.now(UTC),
            provider=self.provider.name,
            provider_version=self.provider.version,
            expected_session=expected_session,
            status=status,
            requested_symbols=requested,
            up_to_date_symbols=up_to_date,
            updated_symbols=updated,
            unchanged_symbols=unchanged,
            empty_symbols=tuple(sorted(empty)),
            stale_symbols=stale,
            missing_sessions=missing_sessions,
            failed_symbols=dict(sorted(failed.items())),
            warnings=dict(sorted(warnings.items())),
            rows_written=rows_written,
            parquet_files_written=len(written_files),
            provider_calls=self.guard.attempts_used - provider_calls_before,
            blocked_reasons=blocked_reasons,
            original_requested_symbols=original_requested,
            resolved_symbols=mappings,
            skipped_inactive_symbols=inactive,
            lifecycle_event_ids=event_ids,
            rejected_lifecycle_rows=rejected_lifecycle_rows,
        )
        report_path = report.write(self.report_directory)
        logger.info(
            "price_update_completed",
            extra={
                "run_id": str(run_id),
                "status": status.value,
                "updated_symbol_count": len(updated),
                "failed_symbol_count": len(failed),
                "stale_symbol_count": len(stale),
                "rows_written": rows_written,
                "report_path": str(report_path),
            },
        )
        return report, report_path

    def _earliest_sessions(self, symbols: tuple[str, ...]) -> dict[str, date]:
        with DuckDBAnalytics(self.database_path, self.repository.daily_prices_root) as analytics:
            analytics.refresh_views()
            rows = analytics.connection.execute(
                "SELECT symbol, min(session_date_ny) FROM daily_prices "
                "WHERE symbol IN (SELECT unnest(?)) GROUP BY symbol",
                [list(symbols)],
            ).fetchall()
        return dict(rows)

    def _split_mismatches(
        self, symbols: tuple[str, ...], expected_session: date
    ) -> dict[str, date]:
        with DuckDBAnalytics(self.database_path, self.repository.daily_prices_root) as analytics:
            analytics.refresh_views()
            frame = analytics.connection.execute(
                """
                SELECT symbol, session_date_ny, close, split_factor FROM daily_prices
                WHERE symbol IN (
                    SELECT symbol FROM daily_prices
                    WHERE split_factor <> 1 AND symbol IN (SELECT unnest(?))
                )
                """,
                [list(symbols)],
            ).fetchdf()
        return split_basis_mismatches(frame, as_of=expected_session, clock=self.clock)

    def _apply_write_rules(
        self, records: list[DailyPrice], fetched_at: datetime
    ) -> list[DailyPrice]:
        """Skip unchanged bars; write material changes as revisions available when fetched."""
        if not records:
            return records
        symbols = sorted({record.symbol for record in records})
        with DuckDBAnalytics(self.database_path, self.repository.daily_prices_root) as analytics:
            analytics.refresh_views()
            rows = analytics.connection.execute(
                "SELECT symbol, session_date_ny, open, high, low, close FROM daily_prices "
                "WHERE symbol IN (SELECT unnest(?))",
                [symbols],
            ).fetchall()
        stored = {(symbol, session): values for symbol, session, *values in rows}
        kept: list[DailyPrice] = []
        for record in records:
            old = stored.get((record.symbol, record.session_date_ny))
            if old is None:
                kept.append(record)
                continue
            new = (record.open, record.high, record.low, record.close)
            if max(abs(n - o) / o for n, o in zip(new, old, strict=True)) <= REVISION_TOLERANCE:
                continue
            kept.append(
                record.model_copy(
                    update={
                        "available_at_utc": fetched_at,
                        "quality_flags": (
                            *(f for f in record.quality_flags if f != "historical_backfill"),
                            "provider_revision",
                        ),
                    }
                )
            )
        return kept

    def _to_records(
        self,
        provider_bars,
        *,
        requested: tuple[str, ...],
        expected_session: date,
        resolver: LifecycleResolver,
        started_at: datetime,
        fetched_at: datetime,
        run_id: UUID,
        warnings: dict[str, str],
        rejected: dict[str, int],
        stored_earliest: dict[str, date] | None = None,
    ) -> list[DailyPrice]:
        records: list[DailyPrice] = []
        stored_earliest = stored_earliest or {}
        for bar in provider_bars:
            if bar.symbol not in requested or bar.session_date > expected_session:
                continue
            if not resolver.is_tradable(bar.symbol, as_of=bar.session_date, cutoff_utc=started_at):
                rejected[bar.symbol] = rejected.get(bar.symbol, 0) + 1
                warnings[bar.symbol] = "dropped_nontradable_lifecycle_rows"
                continue
            available_at = self.clock.available_at_utc(bar.session_date)
            if available_at > started_at:
                warnings[bar.symbol] = "dropped_incomplete_session"
                continue
            records.append(
                DailyPrice(
                    symbol=bar.symbol,
                    timestamp_utc=self.clock.session_close_utc(bar.session_date),
                    session_date_ny=bar.session_date,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                    adjusted=bar.adjusted,
                    split_factor=bar.split_factor,
                    dividend=bar.dividend,
                    source=self.provider.name,
                    source_version=self.provider.version,
                    fetched_at_utc=fetched_at,
                    available_at_utc=available_at,
                    ingestion_run_id=run_id,
                    is_stale=False,
                    quality_flags=(
                        (*bar.quality_flags, "historical_backfill")
                        if bar.session_date < stored_earliest.get(bar.symbol, date.min)
                        else bar.quality_flags
                    ),
                )
            )
        return records

    def _build_batches(
        self,
        lagging: tuple[str, ...],
        latest_sessions: dict[str, date],
        starts: dict[str, date] | None = None,
    ) -> list[tuple[int, tuple[str, ...], date]]:
        by_start: dict[date, list[str]] = defaultdict(list)
        for symbol in lagging:
            latest = latest_sessions.get(symbol)
            if starts is not None and symbol in starts:
                start = starts[symbol]
            elif latest:
                start = self.clock.overlap_start(latest, self.config.overlap_sessions)
            else:
                start = self.config.bootstrap_start
            by_start[start].append(symbol)

        batches: list[tuple[int, tuple[str, ...], date]] = []
        batch_number = 0
        for start, grouped_symbols in sorted(by_start.items()):
            for offset in range(0, len(grouped_symbols), self.config.batch_size):
                batch = tuple(grouped_symbols[offset : offset + self.config.batch_size])
                batches.append((batch_number, batch, start))
                batch_number += 1
        return batches

    def _fetch_batches(
        self,
        batches: list[tuple[int, tuple[str, ...], date]],
        expected_session: date,
    ) -> tuple[list[tuple[int, ProviderBatchResult]], dict[str, str]]:
        results: list[tuple[int, ProviderBatchResult]] = []
        failed: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=self.config.max_workers) as executor:
            future_batches = {
                executor.submit(
                    self.guard.call,
                    lambda symbols=symbols, start=start: self.provider.fetch_daily(
                        symbols,
                        start=start,
                        end_exclusive=self.clock.exclusive_end(expected_session),
                    ),
                ): (batch_number, symbols)
                for batch_number, symbols, start in batches
            }
            for future in as_completed(future_batches):
                batch_number, symbols = future_batches[future]
                try:
                    results.append((batch_number, future.result()))
                except (ProviderError, RequestBudgetExceeded) as error:
                    reason = f"{type(error).__name__}: {error}"
                    failed.update(dict.fromkeys(symbols, reason))
        return sorted(results), failed

    def _session_lag(self, latest: date | None, expected: date) -> int:
        if latest is None:
            return len(
                self.clock.calendar.sessions_in_range(
                    self.config.bootstrap_start,
                    expected,
                )
            )
        if latest >= expected:
            return 0
        return len(self.clock.calendar.sessions_in_range(latest, expected)) - 1

    def _blocked_reasons(
        self,
        *,
        requested: tuple[str, ...],
        latest_after: dict[str, date],
        expected_session: date,
        failed: dict[str, str],
        empty: set[str],
    ) -> tuple[str, ...]:
        reasons: list[str] = []
        for symbol in self.config.core_symbols:
            if symbol in failed:
                reasons.append(f"core_symbol_failed:{symbol}")
            elif symbol in empty:
                reasons.append(f"core_symbol_empty:{symbol}")
            elif latest_after.get(symbol) != expected_session:
                reasons.append(f"core_symbol_not_current:{symbol}")
        failed_or_empty = set(failed) | empty
        failure_fraction = len(failed_or_empty) / len(requested) if requested else 0.0
        if failure_fraction > self.config.max_failure_fraction:
            reasons.append(f"failure_fraction_exceeded:{len(failed_or_empty)}/{len(requested)}")
        return tuple(reasons)

    def _arrival_clock(
        self, now_utc: datetime | None, clock: Callable[[], datetime] | None
    ) -> Callable[[], datetime]:
        """An injected `now_utc` is a fixed clock; otherwise use the real time."""
        if clock is None:
            fixed = None if now_utc is None else self._normalize_now(now_utc)
            return lambda: fixed or datetime.now(UTC)
        return lambda: self._normalize_now(clock())

    @staticmethod
    def _normalize_now(now_utc: datetime | None) -> datetime:
        value = now_utc or datetime.now(UTC)
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("now_utc must be timezone-aware")
        return value.astimezone(UTC)
