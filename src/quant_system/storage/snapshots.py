"""Immutable research price snapshots: one fetch, one consistent adjustment basis."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Iterable
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID

import duckdb
import pandas as pd
import pyarrow.parquet as pq

from quant_system.domain.models import DailyPrice
from quant_system.storage.parquet import daily_prices_to_table
from quant_system.storage.schemas import DAILY_PRICE_SCHEMA


def _validated_run_id(run_id: str) -> str:
    try:
        ok = str(UUID(run_id)) == run_id
    except (ValueError, AttributeError, TypeError):
        ok = False
    if not ok:
        raise ValueError(f"run_id must be a canonical UUID string: {run_id!r}")
    return run_id


def snapshot_directory(data_root: Path, run_id: str) -> Path:
    return data_root / "research" / "price_snapshots" / _validated_run_id(run_id)


def _fsync(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_price_snapshot(
    data_root: Path, run_id: str, records: Iterable[DailyPrice], manifest: dict[str, object]
) -> Path:
    """Atomically publish prices + manifest; an existing snapshot is never touched.

    Concurrent-writer safety relies on the caller holding pipeline_lock.
    """
    directory = snapshot_directory(data_root, run_id)
    if directory.exists():
        raise FileExistsError(f"price snapshot already exists: {run_id}")
    temporary = directory.parent / f".{run_id}.tmp"
    temporary.mkdir(parents=True, exist_ok=False)
    try:
        table = daily_prices_to_table(records).cast(DAILY_PRICE_SCHEMA)
        prices = temporary / "prices.parquet"
        pq.write_table(table, prices)
        _fsync(prices)
        counts = pd.Series(table.column("symbol").to_pylist()).value_counts()
        full = {
            **manifest,
            "rows": table.num_rows,
            "rows_by_symbol": {k: int(v) for k, v in sorted(counts.items())},
            "prices_sha256": _sha256(prices),
        }
        manifest_path = temporary / "manifest.json"
        manifest_path.write_text(
            json.dumps(full, indent=2, sort_keys=True, default=str), encoding="utf-8"
        )
        _fsync(manifest_path)
        for path in (prices, manifest_path):
            path.chmod(0o444)
        os.rename(temporary, directory)
        try:
            fd = os.open(directory.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return directory


def read_price_snapshot(
    data_root: Path,
    run_id: str,
    symbols: tuple[str, ...],
    *,
    start_date: date,
    end_date: date,
    cutoff_utc: datetime,
) -> pd.DataFrame:
    """Rows of one snapshot visible at the cutoff, shaped like raw price versions."""
    directory = snapshot_directory(data_root, run_id)
    path = directory / "prices.parquet"
    manifest_path = directory / "manifest.json"
    if not path.is_file():
        raise FileNotFoundError(f"price snapshot not found: {run_id}")
    if not manifest_path.is_file():
        raise ValueError(f"price snapshot has no manifest: {run_id}")
    expected = json.loads(manifest_path.read_text(encoding="utf-8")).get("prices_sha256")
    if expected != _sha256(path):
        raise ValueError(f"price snapshot sha256 mismatch: {run_id}")
    if cutoff_utc.tzinfo is None or cutoff_utc.utcoffset() is None:
        raise ValueError("cutoff_utc must be timezone-aware")
    with duckdb.connect(":memory:") as connection:
        return connection.execute(
            """
            SELECT * FROM read_parquet(?, filename = true)
            WHERE symbol IN (SELECT unnest(?))
              AND session_date_ny BETWEEN ? AND ?
              AND available_at_utc <= ?
            ORDER BY session_date_ny, symbol, fetched_at_utc, filename
            """,
            [str(path), list(symbols), start_date, end_date, cutoff_utc.astimezone(UTC)],
        ).fetchdf()
