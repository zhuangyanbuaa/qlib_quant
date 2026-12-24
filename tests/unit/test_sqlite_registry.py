import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from quant_system.decision.journal import reconstruct_open_positions
from quant_system.storage.sqlite import OperationsRegistry, backup_journal


def test_operations_registry_records_model_summary(tmp_path) -> None:
    summary = {
        "run_id": "run-1",
        "model": "ranking_baseline_v1",
        "status": "COMPLETED",
        "promotion_status": "NOT_ELIGIBLE_BASELINE_NOT_BEATEN",
        "config_hash": "abc",
        "report_directory": str(tmp_path / "reports"),
    }

    with OperationsRegistry(tmp_path / "db" / "operations.sqlite") as registry:
        registry.record_model_run(summary)
        runs = registry.latest_model_runs()

    assert runs == [summary]


def test_fill_strategy_migration_preserves_legacy_facts(tmp_path) -> None:
    path = tmp_path / "operations.sqlite"
    timestamp = datetime(2026, 7, 27, 13, 30, tzinfo=UTC)
    fill = {
        "symbol": "NVDA",
        "side": "BUY",
        "quantity": 1,
        "price": 100,
        "fill_time_utc": timestamp,
        "signal_id": "legacy-signal",
    }
    with OperationsRegistry(path) as registry:
        registry.record_manual_fill(fill_id="manual-old", **fill)
        registry.record_paper_fill(fill_id="paper-old", **fill)
    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE fills_manual DROP COLUMN strategy")
        connection.execute("ALTER TABLE paper_fills DROP COLUMN strategy")

    with OperationsRegistry(path) as registry:
        registry.initialize_journal()
        registry.initialize_journal()
        assert registry.manual_fills()[0]["strategy"] is None
        assert registry.paper_fills()[0]["strategy"] is None
        assert reconstruct_open_positions(registry.manual_fills())[0].strategy == "unknown"

        registry.record_manual_fill(fill_id="manual-new", strategy="rotation", **fill)
        registry.record_paper_fill(fill_id="paper-new", strategy="rotation", **fill)
        assert {row["fill_id"]: row["strategy"] for row in registry.manual_fills()} == {
            "manual-old": None,
            "manual-new": "rotation",
        }
        assert {row["fill_id"]: row["strategy"] for row in registry.paper_fills()} == {
            "paper-old": None,
            "paper-new": "rotation",
        }

    target = backup_journal(path, tmp_path / "backups", now=timestamp)
    with sqlite3.connect(target) as backup:
        for table in ("fills_manual", "paper_fills"):
            assert backup.execute(f"SELECT strategy FROM {table} ORDER BY fill_id").fetchall() == [
                ("rotation",), (None,)
            ]  # fmt: skip


def test_reconstruction_marks_mixed_buys_and_resets_metadata_on_reopen(tmp_path) -> None:
    timestamp = datetime(2026, 7, 27, 13, 30, tzinfo=UTC)
    fill = {"symbol": "NVDA", "quantity": 1, "price": 100}
    with OperationsRegistry(tmp_path / "operations.sqlite") as registry:
        registry.record_manual_fill(
            **fill,
            side="BUY",
            fill_time_utc=timestamp,
            strategy="buy_the_dip",
            signal_id="old-signal",
            stop_price=90,
            target_price=115,
        )
        registry.record_manual_fill(
            **fill, side="BUY", fill_time_utc=timestamp + timedelta(days=1), strategy="rotation"
        )
        registry.record_manual_fill(
            **fill, side="SELL", fill_time_utc=timestamp + timedelta(days=2)
        )
        assert reconstruct_open_positions(registry.manual_fills())[0].strategy == "mixed"

        registry.record_manual_fill(
            **fill, side="SELL", fill_time_utc=timestamp + timedelta(days=3)
        )
        registry.record_manual_fill(**fill, side="BUY", fill_time_utc=timestamp + timedelta(days=4))
        position = reconstruct_open_positions(registry.manual_fills())[0]
        assert position.strategy == "manual"
        assert position.signal_id is position.stop_price is position.target_price is None


def test_sell_with_nothing_open_is_a_value_error_not_a_key_error(tmp_path) -> None:
    with OperationsRegistry(tmp_path / "operations.sqlite") as registry:
        registry.record_manual_fill(
            symbol="NVDA", side="SELL", quantity=1, price=1.0,
            fill_time_utc=datetime(2026, 7, 1, 14, tzinfo=UTC),
        )  # fmt: skip
        with pytest.raises(ValueError, match="exceeds"):
            reconstruct_open_positions(registry.manual_fills())
