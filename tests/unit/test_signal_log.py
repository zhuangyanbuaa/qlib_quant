import sqlite3
from datetime import UTC, date, datetime

import pytest

from quant_system.storage.sqlite import OperationsRegistry

SESSION = date(2026, 7, 27)
AVAILABLE = datetime(2026, 7, 27, 21, 5, tzinfo=UTC)


def _append(registry: OperationsRegistry, **overrides):
    kwargs = {
        "strategy": "rotation",
        "symbol": "SOXX",
        "signal_kind": "exit",
        "event_code": "chandelier_3",
        "signal_session": SESSION,
        "available_at_utc": AVAILABLE,
        "rule_version": "v1",
        "snapshot_run_id": "snap-1",
    }
    kwargs.update(overrides)
    return registry.append_signal_log(**kwargs)


def test_duplicate_insert_keeps_one_row(tmp_path) -> None:
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        first_id, first_inserted = _append(registry)
        second_id, second_inserted = _append(registry)
        assert (first_id, first_inserted, second_inserted) == (second_id, True, False)
        assert len(registry.signal_log()) == 1


def test_exit_and_alert_same_symbol_session_both_kept(tmp_path) -> None:
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        _append(registry)
        _append(registry, signal_kind="alert", event_code="gap_down")
        rows = registry.signal_log(symbol="soxx", start_session=SESSION, end_session=SESSION)
        assert {row["signal_kind"] for row in rows} == {"exit", "alert"}


def test_round_trip_and_filters(tmp_path) -> None:
    cutoff = datetime(2026, 7, 27, 20, 0, tzinfo=UTC)
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        log_id, _ = _append(
            registry,
            signal_kind="gate_change",
            event_code="gate_semis:OFF",
            earliest_order_session=date(2026, 7, 28),
            gate_market="ON",
            gate_semis="OFF",
            data_cutoff_utc=cutoff,
            payload={"close": 1.5},
            created_at_utc=AVAILABLE,
        )
        _append(registry, strategy="other", symbol="XLK", signal_session=date(2026, 8, 1))
        (row,) = registry.signal_log(strategy="rotation")
        assert row == {
            "log_id": log_id,
            "strategy": "rotation",
            "symbol": "SOXX",
            "signal_kind": "gate_change",
            "event_code": "gate_semis:OFF",
            "signal_session": "2026-07-27",
            "available_at_utc": AVAILABLE.isoformat(),
            "earliest_order_session": "2026-07-28",
            "gate_market": "ON",
            "gate_semis": "OFF",
            "snapshot_run_id": "snap-1",
            "data_cutoff_utc": cutoff.isoformat(),
            "rule_version": "v1",
            "payload_json": '{"close": 1.5}',
            "created_at_utc": AVAILABLE.isoformat(),
        }
        assert len(registry.signal_log(start_session=date(2026, 7, 30))) == 1


def test_requires_snapshot_or_cutoff(tmp_path) -> None:
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        with pytest.raises(ValueError, match="snapshot_run_id or data_cutoff_utc"):
            _append(registry, snapshot_run_id=None)
        assert registry.signal_log() == []


def test_invalid_kind_and_naive_time_rejected(tmp_path) -> None:
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        with pytest.raises(ValueError, match="signal_kind"):
            _append(registry, signal_kind="buy")
        with pytest.raises(ValueError, match="timezone-aware"):
            _append(registry, available_at_utc=datetime(2026, 7, 27, 21, 5))


def test_legacy_database_gets_table_on_open(tmp_path) -> None:
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as legacy:
        legacy.execute("CREATE TABLE model_registry (run_id TEXT PRIMARY KEY)")
    with OperationsRegistry(path) as registry:
        assert registry.signal_log() == []
        assert _append(registry)[1] is True


def test_append_only_api_and_triggers(tmp_path) -> None:
    public = [name for name in dir(OperationsRegistry) if not name.startswith("_")]
    assert not [n for n in public if "signal" in n and ("update" in n or "delete" in n)]
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        _append(registry)
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            registry.connection.execute("UPDATE signal_log SET symbol = 'X'")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            registry.connection.execute("DELETE FROM signal_log")
