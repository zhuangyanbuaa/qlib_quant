"""Fetch a full price history once and freeze it as a research snapshot."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pandas as pd

from quant_system.ingestion.prices import PriceUpdateService
from quant_system.quality.prices import critical_symbols
from quant_system.storage.snapshots import write_price_snapshot
from quant_system.universe.lifecycle import LifecycleResolver

REQUIRED_SYMBOLS = ("^VIX",)


class SnapshotBlocked(RuntimeError):
    """Raised when a snapshot would be incomplete; nothing is written."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def create_price_snapshot(
    service: PriceUpdateService,
    symbols: tuple[str, ...],
    *,
    start: date,
    end: date | None = None,
    now_utc: datetime | None = None,
    run_id: UUID | None = None,
    clock: Callable[[], datetime] | None = None,
) -> tuple[Path, dict[str, object]]:
    """Reuse the update service's provider, guard and record rules; write every bar."""
    calls_before = service.guard.attempts_used
    started_at = service._normalize_now(now_utc)
    arrival = service._arrival_clock(now_utc, clock)
    run_id = run_id or uuid4()
    requested = tuple(sorted({s.strip().upper() for s in symbols if s.strip()}))
    if not requested:
        raise ValueError("at least one symbol is required")
    latest = service.clock.latest_completed_session(started_at)
    if end is None:
        end = latest
    elif end > latest:
        raise ValueError("end is later than the latest completed session")
    elif not service.clock.calendar.is_session(pd.Timestamp(end)):
        raise ValueError(f"end is not an NYSE session: {end.isoformat()}")
    if start > end:
        raise ValueError("start is later than end")
    batches = service._build_batches(requested, {}, dict.fromkeys(requested, start))
    results, failed = service._fetch_batches(batches, end)
    fetched_at = arrival()
    warnings: dict[str, str] = {}
    empty: set[str] = set()
    bars = []
    for _number, result in results:
        bars.extend(result.bars)
        empty.update(result.empty_symbols)
        failed.update(result.errors)
        warnings.update(result.warnings)
    rejected: dict[str, int] = {}
    records = service._to_records(
        bars,
        requested=requested,
        expected_session=end,
        resolver=LifecycleResolver.from_repository(service.repository),
        started_at=started_at,
        fetched_at=fetched_at,
        run_id=run_id,
        warnings=warnings,
        rejected=rejected,
    )
    records = [
        r.model_copy(update={"quality_flags": (*r.quality_flags, "research_snapshot")})
        for r in records
    ]
    present = {r.symbol for r in records}
    dates: dict[str, set[date]] = {}
    for r in records:
        dates.setdefault(r.symbol, set()).add(r.session_date_ny)
    first = {k: min(v) for k, v in dates.items()}
    last = {k: max(v) for k, v in dates.items()}
    reasons = [f"failed: {k}: {v}" for k, v in sorted(failed.items())]
    reasons += [f"empty: {k}" for k in sorted(empty)]
    required = {*critical_symbols("QQQ"), *REQUIRED_SYMBOLS}
    reasons += [f"missing critical symbol: {k}" for k in sorted(required - present)]
    reasons += [f"no_rows:{k}" for k in requested if k not in present]
    # Tail gaps block; head gaps (pre-IPO) are only recorded in the manifest.
    reasons += [f"stale:{k}:{v.isoformat()}" for k, v in sorted(last.items()) if v < end]
    if not records:
        reasons.append("no rows")
    if reasons:
        raise SnapshotBlocked(reasons)
    missing = {}
    for symbol, have in sorted(dates.items()):
        span = service.clock.calendar.sessions_in_range(
            pd.Timestamp(min(have)), pd.Timestamp(max(have))
        )
        gaps = [d.date().isoformat() for d in span if d.date() not in have]
        if gaps:
            missing[symbol] = gaps
    manifest = {
        "run_id": str(run_id),
        "symbols": list(requested),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "provider": service.provider.name,
        "provider_version": service.provider.version,
        "fetched_at": fetched_at.astimezone(UTC).isoformat(),
        "warnings": dict(sorted(warnings.items())),
        "failed_symbols": dict(sorted(failed.items())),
        "empty_symbols": sorted(empty),
        "first_session_by_symbol": {k: v.isoformat() for k, v in sorted(first.items())},
        "last_session_by_symbol": {k: v.isoformat() for k, v in sorted(last.items())},
        "missing_sessions_by_symbol": missing,
        "rejected_lifecycle_rows": dict(sorted(rejected.items())),
        "provider_calls": service.guard.attempts_used - calls_before,
    }
    directory = write_price_snapshot(service.repository.data_root, str(run_id), records, manifest)
    return directory, json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
