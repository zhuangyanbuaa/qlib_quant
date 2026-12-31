"""SQLite storage for operational state, journal facts, and model registry summaries."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from types import TracebackType
from typing import Any
from uuid import UUID, uuid4, uuid5

SIGNAL_KINDS = ("entry", "exit", "gate_change", "alert")
_SIGNAL_LOG_NAMESPACE = UUID("6f0c2b5e-3d1a-5b7e-9c44-2a8d1e7f0b13")

_JOURNAL_TABLES = ("fills_manual", "paper_fills", "manual_decisions", "signal_log", "tier_forward")


class OperationsRegistry:
    """SQLite-backed registry for model run summaries only."""

    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path.resolve()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.database_path)
        self.connection.row_factory = sqlite3.Row

    def initialize(self) -> None:
        """Create operational registry tables if needed."""
        self.initialize_model_registry()
        self.initialize_journal()
        self.connection.commit()

    def initialize_model_registry(self) -> None:
        """Create model registry tables if needed."""
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS model_registry (
                run_id TEXT PRIMARY KEY,
                model_name TEXT NOT NULL,
                status TEXT NOT NULL,
                promotion_status TEXT NOT NULL,
                config_hash TEXT NOT NULL,
                report_directory TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL
            )
            """
        )

    def initialize_journal(self) -> None:
        """Create human journal tables for decisions and manual fills."""
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS manual_decisions (
                decision_id TEXT PRIMARY KEY,
                signal_id TEXT,
                symbol TEXT NOT NULL,
                decision_session TEXT NOT NULL,
                action TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                report_run_id TEXT,
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS fills_manual (
                fill_id TEXT PRIMARY KEY,
                signal_id TEXT,
                strategy TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                price REAL NOT NULL CHECK (price > 0),
                commission REAL NOT NULL CHECK (commission >= 0),
                fill_time_utc TEXT NOT NULL,
                stop_price REAL CHECK (stop_price IS NULL OR stop_price > 0),
                target_price REAL CHECK (target_price IS NULL OR target_price > 0),
                notes TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            )
            """
        )
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS paper_fills (
                fill_id TEXT PRIMARY KEY,
                signal_id TEXT,
                strategy TEXT,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                quantity INTEGER NOT NULL CHECK (quantity > 0),
                price REAL NOT NULL CHECK (price > 0),
                commission REAL NOT NULL CHECK (commission >= 0),
                fill_time_utc TEXT NOT NULL,
                stop_price REAL CHECK (stop_price IS NULL OR stop_price > 0),
                target_price REAL CHECK (target_price IS NULL OR target_price > 0),
                notes TEXT NOT NULL DEFAULT '',
                created_at_utc TEXT NOT NULL
            )
            """
        )
        fill_tables = ("fills_manual", "paper_fills")
        if not all(self._has_fill_strategy(table) for table in fill_tables):
            with self.connection:
                if not self.connection.in_transaction:
                    self.connection.execute("BEGIN IMMEDIATE")
                for table in fill_tables:
                    if not self._has_fill_strategy(table):
                        self.connection.execute(f"ALTER TABLE {table} ADD COLUMN strategy TEXT")
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_fills_manual_symbol_time
            ON fills_manual(symbol, fill_time_utc)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_paper_fills_symbol_time
            ON paper_fills(symbol, fill_time_utc)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_manual_decisions_symbol_session
            ON manual_decisions(symbol, decision_session)
            """
        )
        self.connection.commit()
        # a restored backup has these tables but not their triggers
        self.initialize_signal_log()
        self.initialize_tier_forward()

    def initialize_signal_log(self) -> None:
        """Create the append-only forward signal log if needed."""
        kinds = ", ".join(f"'{kind}'" for kind in SIGNAL_KINDS)
        self.connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS signal_log (
                log_id TEXT PRIMARY KEY,
                strategy TEXT NOT NULL,
                symbol TEXT NOT NULL,
                signal_kind TEXT NOT NULL CHECK (signal_kind IN ({kinds})),
                event_code TEXT NOT NULL,
                signal_session TEXT NOT NULL,
                available_at_utc TEXT NOT NULL,
                earliest_order_session TEXT,
                gate_market TEXT,
                gate_semis TEXT,
                snapshot_run_id TEXT,
                data_cutoff_utc TEXT,
                rule_version TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                CHECK (snapshot_run_id IS NOT NULL OR data_cutoff_utc IS NOT NULL)
            )
            """
        )
        for operation in ("UPDATE", "DELETE"):
            self.connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS signal_log_no_{operation.lower()}
                BEFORE {operation} ON signal_log
                BEGIN
                    SELECT RAISE(ABORT, 'signal_log is append-only');
                END
                """
            )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_signal_log_symbol_session
            ON signal_log(symbol, signal_session)
            """
        )
        self.connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_signal_log_strategy_session
            ON signal_log(strategy, signal_session)
            """
        )
        self.connection.commit()

    def append_signal_log(
        self,
        *,
        strategy: str,
        symbol: str,
        signal_kind: str,
        event_code: str,
        signal_session: date,
        available_at_utc: datetime,
        rule_version: str,
        earliest_order_session: date | None = None,
        gate_market: str | None = None,
        gate_semis: str | None = None,
        snapshot_run_id: str | None = None,
        data_cutoff_utc: datetime | None = None,
        payload: dict[str, Any] | None = None,
        created_at_utc: datetime | None = None,
    ) -> tuple[str, bool]:
        """Append one signal; return (log_id, inserted). Duplicate log_id is ignored."""
        if signal_kind not in SIGNAL_KINDS:
            raise ValueError(f"signal_kind must be one of {SIGNAL_KINDS}: {signal_kind!r}")
        if snapshot_run_id is None and data_cutoff_utc is None:
            raise ValueError("snapshot_run_id or data_cutoff_utc is required")
        for name, value in (("strategy", strategy), ("symbol", symbol),
                            ("event_code", event_code), ("rule_version", rule_version)):
            if not value:
                raise ValueError(f"{name} must be non-empty")
        self.initialize_signal_log()
        symbol = symbol.upper()
        log_id = str(
            uuid5(
                _SIGNAL_LOG_NAMESPACE,
                "|".join(
                    [strategy, symbol, signal_kind, event_code,
                     signal_session.isoformat(), rule_version]
                ),
            )
        )
        record = {
            "log_id": log_id,
            "strategy": strategy,
            "symbol": symbol,
            "signal_kind": signal_kind,
            "event_code": event_code,
            "signal_session": signal_session.isoformat(),
            "available_at_utc": _require_aware_utc(available_at_utc).isoformat(),
            "earliest_order_session": (
                earliest_order_session.isoformat() if earliest_order_session else None
            ),
            "gate_market": gate_market,
            "gate_semis": gate_semis,
            "snapshot_run_id": snapshot_run_id,
            "data_cutoff_utc": (
                _require_aware_utc(data_cutoff_utc).isoformat() if data_cutoff_utc else None
            ),
            "rule_version": rule_version,
            "payload_json": json.dumps(payload or {}, sort_keys=True, default=str),
            "created_at_utc": _require_aware_utc(
                created_at_utc or datetime.now(UTC)
            ).isoformat(),
        }
        columns = ", ".join(record)
        placeholders = ", ".join(f":{key}" for key in record)
        cursor = self.connection.execute(
            f"INSERT OR IGNORE INTO signal_log ({columns}) VALUES ({placeholders})", record
        )
        self.connection.commit()
        return log_id, cursor.rowcount == 1

    def signal_log(
        self,
        *,
        symbol: str | None = None,
        strategy: str | None = None,
        start_session: date | None = None,
        end_session: date | None = None,
    ) -> list[dict[str, Any]]:
        """Query signals, optionally by symbol, strategy, and inclusive session range."""
        self.initialize_signal_log()
        clauses: list[str] = []
        params: list[str] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol.upper())
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        if start_session:
            clauses.append("signal_session >= ?")
            params.append(start_session.isoformat())
        if end_session:
            clauses.append("signal_session <= ?")
            params.append(end_session.isoformat())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.connection.execute(
            f"""
            SELECT * FROM signal_log {where}
            ORDER BY signal_session, symbol, signal_kind, event_code, log_id
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def initialize_tier_forward(self) -> None:
        """Create the append-only forward record of the simulated risk-tier accounts."""
        self.connection.execute(
            """
            CREATE TABLE IF NOT EXISTS tier_forward (
                series_id TEXT NOT NULL,
                session TEXT NOT NULL,
                variant TEXT NOT NULL,
                nav REAL NOT NULL,
                invested REAL NOT NULL,
                names INTEGER NOT NULL,
                data_cutoff_utc TEXT NOT NULL,
                created_at_utc TEXT NOT NULL,
                revision TEXT,
                PRIMARY KEY (series_id, session, variant)
            )
            """
        )
        for operation in ("UPDATE", "DELETE"):
            self.connection.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS tier_forward_no_{operation.lower()}
                BEFORE {operation} ON tier_forward
                BEGIN
                    SELECT RAISE(ABORT, 'tier_forward is append-only');
                END
                """
            )
        self.connection.commit()

    def append_tier_forward(self, rows: list[dict[str, Any]]) -> int:
        """Append rows in one transaction; stored (series, session, variant) rows are kept."""
        self.initialize_tier_forward()
        with self.connection:
            cursor = self.connection.executemany(
                """
                INSERT OR IGNORE INTO tier_forward VALUES (
                    :series_id, :session, :variant, :nav, :invested, :names,
                    :data_cutoff_utc, :created_at_utc, :revision
                )
                """,
                rows,
            )
        return cursor.rowcount

    def tier_forward(self, series_id: str) -> list[dict[str, Any]]:
        """One series, oldest session first."""
        self.initialize_tier_forward()
        rows = self.connection.execute(
            "SELECT * FROM tier_forward WHERE series_id = ? ORDER BY session, variant",
            [series_id],
        ).fetchall()
        return [dict(row) for row in rows]

    def _has_fill_strategy(self, table: str) -> bool:
        return any(
            row["name"] == "strategy"
            for row in self.connection.execute(f"PRAGMA table_info({table})")
        )

    def record_model_run(self, summary: dict[str, Any]) -> None:
        """Insert or replace a model registry summary."""
        self.initialize()
        self.connection.execute(
            """
            INSERT OR REPLACE INTO model_registry (
                run_id,
                model_name,
                status,
                promotion_status,
                config_hash,
                report_directory,
                summary_json,
                created_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                str(summary["run_id"]),
                str(summary["model"]),
                str(summary["status"]),
                str(summary.get("promotion_status", "NOT_EVALUATED")),
                str(summary["config_hash"]),
                str(summary["report_directory"]),
                json.dumps(summary, sort_keys=True, separators=(",", ":")),
                datetime.now(UTC).isoformat(),
            ],
        )
        self.connection.commit()

    def record_manual_decision(
        self,
        *,
        symbol: str,
        decision_session: str,
        action: str,
        reason: str = "",
        signal_id: UUID | str | None = None,
        report_run_id: UUID | str | None = None,
        decision_id: UUID | str | None = None,
        created_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a human decision linked to an optional system signal."""
        self.initialize_journal()
        created_at = _ensure_utc(created_at_utc or datetime.now(UTC))
        record = {
            "decision_id": str(decision_id or uuid4()),
            "signal_id": str(signal_id) if signal_id else None,
            "symbol": symbol.upper(),
            "decision_session": decision_session,
            "action": action.upper(),
            "reason": reason,
            "report_run_id": str(report_run_id) if report_run_id else None,
            "created_at_utc": created_at.isoformat(),
        }
        self.connection.execute(
            """
            INSERT INTO manual_decisions (
                decision_id,
                signal_id,
                symbol,
                decision_session,
                action,
                reason,
                report_run_id,
                created_at_utc
            )
            VALUES (
                :decision_id,
                :signal_id,
                :symbol,
                :decision_session,
                :action,
                :reason,
                :report_run_id,
                :created_at_utc
            )
            """,
            record,
        )
        self.connection.commit()
        return record

    def record_paper_fill(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        fill_time_utc: datetime,
        commission: float = 0.0,
        signal_id: UUID | str | None = None,
        strategy: str | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        notes: str = "",
        fill_id: UUID | str | None = None,
        created_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a forward paper-trading fill without touching manual journal facts."""
        record = self._fill_record(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            fill_time_utc=fill_time_utc,
            commission=commission,
            signal_id=signal_id,
            strategy=strategy,
            stop_price=stop_price,
            target_price=target_price,
            notes=notes,
            fill_id=fill_id,
            created_at_utc=created_at_utc,
        )
        self.initialize_journal()
        self.connection.execute(
            """
            INSERT OR IGNORE INTO paper_fills (
                fill_id,
                signal_id,
                strategy,
                symbol,
                side,
                quantity,
                price,
                commission,
                fill_time_utc,
                stop_price,
                target_price,
                notes,
                created_at_utc
            )
            VALUES (
                :fill_id,
                :signal_id,
                :strategy,
                :symbol,
                :side,
                :quantity,
                :price,
                :commission,
                :fill_time_utc,
                :stop_price,
                :target_price,
                :notes,
                :created_at_utc
            )
            """,
            record,
        )
        self.connection.commit()
        return record

    def record_manual_fill(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        fill_time_utc: datetime,
        commission: float = 0.0,
        signal_id: UUID | str | None = None,
        strategy: str | None = None,
        stop_price: float | None = None,
        target_price: float | None = None,
        notes: str = "",
        fill_id: UUID | str | None = None,
        created_at_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Record a manual fill fact in SQLite operations storage."""
        record = self._fill_record(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            fill_time_utc=fill_time_utc,
            commission=commission,
            signal_id=signal_id,
            strategy=strategy,
            stop_price=stop_price,
            target_price=target_price,
            notes=notes,
            fill_id=fill_id,
            created_at_utc=created_at_utc,
        )
        self.initialize_journal()
        self.connection.execute(
            """
            INSERT INTO fills_manual (
                fill_id,
                signal_id,
                strategy,
                symbol,
                side,
                quantity,
                price,
                commission,
                fill_time_utc,
                stop_price,
                target_price,
                notes,
                created_at_utc
            )
            VALUES (
                :fill_id,
                :signal_id,
                :strategy,
                :symbol,
                :side,
                :quantity,
                :price,
                :commission,
                :fill_time_utc,
                :stop_price,
                :target_price,
                :notes,
                :created_at_utc
            )
            """,
            record,
        )
        self.connection.commit()
        return record

    def manual_fills(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return manual fills sorted by fill time."""
        self.initialize_journal()
        if symbol:
            rows = self.connection.execute(
                """
                SELECT *
                FROM fills_manual
                WHERE symbol = ?
                ORDER BY fill_time_utc, created_at_utc, fill_id
                """,
                [symbol.upper()],
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT *
                FROM fills_manual
                ORDER BY fill_time_utc, created_at_utc, fill_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def paper_fills(self, *, symbol: str | None = None) -> list[dict[str, Any]]:
        """Return paper fills sorted by fill time."""
        self.initialize_journal()
        if symbol:
            rows = self.connection.execute(
                """
                SELECT *
                FROM paper_fills
                WHERE symbol = ?
                ORDER BY fill_time_utc, created_at_utc, fill_id
                """,
                [symbol.upper()],
            ).fetchall()
        else:
            rows = self.connection.execute(
                """
                SELECT *
                FROM paper_fills
                ORDER BY fill_time_utc, created_at_utc, fill_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def _fill_record(
        self,
        *,
        symbol: str,
        side: str,
        quantity: int,
        price: float,
        fill_time_utc: datetime,
        commission: float,
        signal_id: UUID | str | None,
        strategy: str | None,
        stop_price: float | None,
        target_price: float | None,
        notes: str,
        fill_id: UUID | str | None,
        created_at_utc: datetime | None,
    ) -> dict[str, Any]:
        if quantity <= 0:
            raise ValueError("quantity must be positive")
        if price <= 0:
            raise ValueError("price must be positive")
        if commission < 0:
            raise ValueError("commission must not be negative")
        normalized_side = side.upper()
        if normalized_side not in {"BUY", "SELL"}:
            raise ValueError("side must be BUY or SELL")
        strategy = normalize_strategy(strategy)
        fill_time = _ensure_utc(fill_time_utc)
        created_at = _ensure_utc(created_at_utc or datetime.now(UTC))
        return {
            "fill_id": str(fill_id or uuid4()),
            "signal_id": str(signal_id) if signal_id else None,
            "strategy": strategy,
            "symbol": symbol.upper(),
            "side": normalized_side,
            "quantity": int(quantity),
            "price": float(price),
            "commission": float(commission),
            "fill_time_utc": fill_time.isoformat(),
            "stop_price": float(stop_price) if stop_price is not None else None,
            "target_price": float(target_price) if target_price is not None else None,
            "notes": notes,
            "created_at_utc": created_at.isoformat(),
        }

    def manual_decisions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """Return recent human decisions."""
        self.initialize_journal()
        rows = self.connection.execute(
            """
            SELECT *
            FROM manual_decisions
            ORDER BY created_at_utc DESC
            LIMIT ?
            """,
            [limit],
        ).fetchall()
        return [dict(row) for row in rows]

    def latest_model_runs(self, *, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent model registry summaries."""
        self.initialize()
        rows = self.connection.execute(
            """
            SELECT summary_json
            FROM model_registry
            ORDER BY created_at_utc DESC
            LIMIT ?
            """,
            [limit],
        ).fetchall()
        return [json.loads(row["summary_json"]) for row in rows]

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> OperationsRegistry:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()


def normalize_strategy(strategy: str | None) -> str | None:
    """Lower-case an explicit fill label; `unknown` and `mixed` are derived, never entered."""
    if strategy is None:
        return None
    strategy = strategy.strip().lower()
    if not strategy or strategy in {"unknown", "mixed"}:
        raise ValueError("strategy must be nonblank and cannot be unknown or mixed")
    return strategy


def backup_journal(database_path: Path, backup_dir: Path, *, now: datetime) -> Path | None:
    """Copy the human and paper trading records to a small same-day backup file.

    Returns None when there is nothing to copy. Raises rather than replacing a
    same-day backup with one that has fewer rows in any table.
    """
    if not database_path.exists():
        return None
    source_uri = f"{database_path.resolve().as_uri()}?mode=ro"
    with closing(sqlite3.connect(source_uri, uri=True, isolation_level=None)) as source:
        source.execute("BEGIN")  # one read transaction across the journal tables
        tables = {}
        for name in _JOURNAL_TABLES:
            schema = source.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", [name]
            ).fetchone()
            if schema:
                tables[name] = (schema[0], source.execute(f"SELECT * FROM {name}").fetchall())
        source.execute("COMMIT")
    if not any(rows for _, rows in tables.values()):
        return None
    target = backup_dir / f"journal-{_ensure_utc(now).date().isoformat()}.sqlite"
    if target.exists():
        with closing(sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)) as old:
            for (name,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                (kept,) = old.execute(f"SELECT COUNT(*) FROM {name}").fetchone()
                if len(tables.get(name, ("", []))[1]) < kept:
                    raise ValueError(f"journal backup kept: {name} now has fewer than {kept} rows")
    backup_dir.mkdir(parents=True, exist_ok=True)
    temp = backup_dir / f".{target.name}.{uuid4().hex}.tmp"
    try:
        with closing(sqlite3.connect(temp)) as copy, copy:
            for name, (schema, rows) in tables.items():
                copy.execute(schema)
                if rows:
                    marks = ",".join("?" * len(rows[0]))
                    copy.executemany(f"INSERT INTO {name} VALUES ({marks})", rows)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return target


def _ensure_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _require_aware_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(UTC)
