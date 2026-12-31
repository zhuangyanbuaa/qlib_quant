import sqlite3
from datetime import UTC, datetime

import pytest

from quant_system.storage.sqlite import OperationsRegistry, backup_journal

NOW = datetime(2026, 7, 27, 21, tzinfo=UTC)
TABLES = ("fills_manual", "paper_fills", "manual_decisions", "signal_log", "tier_forward")


def rows(path):
    with sqlite3.connect(path) as db:
        return {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES}


def journal(tmp_path):
    database = tmp_path / "operations.sqlite"
    with OperationsRegistry(database) as store:
        for record in (store.record_manual_fill, store.record_paper_fill):
            record(symbol="NVDA", side="BUY", quantity=1, price=100.0, fill_time_utc=NOW)
        store.record_manual_decision(symbol="NVDA", decision_session="2026-07-27", action="WATCH")
        store.append_signal_log(
            strategy="rotation", symbol="SOXX", signal_kind="entry", event_code="E1",
            signal_session=NOW.date(), available_at_utc=NOW, rule_version="t",
            data_cutoff_utc=NOW,
        )  # fmt: skip
        store.append_tier_forward([{
            "series_id": "s", "session": "2026-07-27", "variant": "high", "nav": 1.0,
            "invested": 0.0, "names": 0, "data_cutoff_utc": "c", "created_at_utc": "t",
            "revision": None,
        }])  # fmt: skip
    return database


def test_backup_copies_the_journal_tables_and_leaves_the_source_alone(tmp_path):
    database = journal(tmp_path)
    before = database.stat()

    target = backup_journal(database, tmp_path / "backups", now=NOW)

    assert target == tmp_path / "backups/journal-2026-07-27.sqlite"
    assert rows(target) == rows(database)
    after = database.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert list(target.parent.iterdir()) == [target]


def test_empty_or_missing_journal_writes_nothing(tmp_path):
    database = tmp_path / "operations.sqlite"
    assert backup_journal(database, tmp_path / "backups", now=NOW) is None
    with OperationsRegistry(database) as store:
        store.initialize_journal()
    assert backup_journal(database, tmp_path / "backups", now=NOW) is None
    assert not list(tmp_path.glob("backups/*"))


@pytest.mark.parametrize("damage", ["DELETE FROM paper_fills", "DROP TABLE paper_fills"])
def test_same_day_backup_is_not_overwritten_by_fewer_rows(tmp_path, damage):
    database = journal(tmp_path)
    target = backup_journal(database, tmp_path / "backups", now=NOW)
    kept = rows(target)
    with sqlite3.connect(database) as db:
        db.execute(damage)

    with pytest.raises(ValueError, match="paper_fills"):
        backup_journal(database, tmp_path / "backups", now=NOW)

    assert rows(target) == kept
    assert list(target.parent.iterdir()) == [target]


def schema(path):
    with sqlite3.connect(path) as db:
        query = "SELECT name FROM sqlite_master WHERE type IN ('table', 'trigger')"
        return {name for (name,) in db.execute(query)}


APPEND_ONLY = ("signal_log", "tier_forward")
TRIGGERS = {f"{table}_no_{op}" for table in APPEND_ONLY for op in ("update", "delete")}
SIGNAL_OBJECTS = {*APPEND_ONLY, *TRIGGERS}


def test_opening_the_journal_creates_signal_log_and_its_triggers(tmp_path):
    database = tmp_path / "operations.sqlite"
    with OperationsRegistry(database) as store:
        store.initialize_journal()
    assert schema(database) >= SIGNAL_OBJECTS

    target = backup_journal(journal(tmp_path / "source"), tmp_path / "backups", now=NOW)
    assert not TRIGGERS & schema(target)
    with OperationsRegistry(target) as store:  # a backup copied into place
        store.initialize_journal()
    assert schema(target) >= SIGNAL_OBJECTS


def test_documented_restore_brings_back_signal_log_rows(tmp_path):
    backup = backup_journal(journal(tmp_path / "source"), tmp_path / "backups", now=NOW)
    database = tmp_path / "new.sqlite"
    with OperationsRegistry(database) as store:
        store.initialize_journal()
    with sqlite3.connect(database) as db:
        db.execute("ATTACH ? AS b", [str(backup)])
        for table in TABLES:  # the statements in docs/daily-runbook.md
            (columns,) = db.execute(
                "SELECT group_concat(name, ', ') FROM pragma_table_info(?, 'b')", [table]
            ).fetchone()
            db.execute(
                f"INSERT OR IGNORE INTO main.{table} ({columns}) SELECT {columns} FROM b.{table}"
            )
    assert rows(database) == rows(backup)
    assert all(len(rows(database)[table]) == 1 for table in APPEND_ONLY)
    with sqlite3.connect(database) as db:
        for table in APPEND_ONLY:
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(f"DELETE FROM {table}")


def test_a_database_without_tier_forward_still_backs_up(tmp_path):
    database = journal(tmp_path)
    with sqlite3.connect(database) as db:
        db.execute("DROP TABLE tier_forward")
    target = backup_journal(database, tmp_path / "backups", now=NOW)
    assert "signal_log" in schema(target) and "tier_forward" not in schema(target)
