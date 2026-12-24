import sqlite3
from datetime import UTC, datetime

import pytest

from quant_system.storage.sqlite import OperationsRegistry, backup_journal

NOW = datetime(2026, 7, 27, 21, tzinfo=UTC)
TABLES = ("fills_manual", "paper_fills", "manual_decisions")


def rows(path):
    with sqlite3.connect(path) as db:
        return {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in TABLES}


def journal(tmp_path):
    database = tmp_path / "operations.sqlite"
    with OperationsRegistry(database) as store:
        for record in (store.record_manual_fill, store.record_paper_fill):
            record(symbol="NVDA", side="BUY", quantity=1, price=100.0, fill_time_utc=NOW)
        store.record_manual_decision(symbol="NVDA", decision_session="2026-07-27", action="WATCH")
    return database


def test_backup_copies_the_three_tables_and_leaves_the_source_alone(tmp_path):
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
