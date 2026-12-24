from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from quant_system.events.fomc import load_fomc_calendar


def _meeting(start: str, **overrides: object) -> dict[str, object]:
    day = date.fromisoformat(start)
    item: dict[str, object] = {
        "start_date": day,
        "statement_date": date.fromordinal(day.toordinal() + 1),
        "statement_local_time": "14:00",
        "timezone": "America/New_York",
        "sep": False,
    }
    item.update(overrides)
    return item


def _write(tmp_path: Path, meetings: list[dict[str, object]]) -> Path:
    path = tmp_path / "fomc.yaml"
    payload = {"verified_at": date(2026, 12, 20), "source_url": "https://x", "meetings": meetings}
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    return path


def test_real_file_loads_16_meetings() -> None:
    calendar = load_fomc_calendar()
    assert len(calendar.meetings) == 16
    assert calendar.verified_at == date(2026, 12, 20)
    assert len(calendar.sha256) == 64
    assert sum(m.sep for m in calendar.meetings) == 8


def test_statement_utc_respects_dst() -> None:
    by_date = {m.statement_date: m for m in load_fomc_calendar().meetings}
    assert by_date[date(2026, 12, 9)].statement_at_utc == datetime(2026, 12, 9, 19, tzinfo=UTC)
    assert by_date[date(2026, 6, 17)].statement_at_utc == datetime(2026, 6, 17, 18, tzinfo=UTC)


def test_unsorted_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, [_meeting("2026-03-17"), _meeting("2026-01-27")])
    with pytest.raises(ValueError, match="sorted"):
        load_fomc_calendar(path)


def test_duplicate_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, [_meeting("2026-01-27"), _meeting("2026-01-27")])
    with pytest.raises(ValueError, match="duplicate"):
        load_fomc_calendar(path)


def test_invalid_timezone_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, [_meeting("2026-01-27", timezone="Mars/Base")])
    with pytest.raises(ValueError, match="IANA"):
        load_fomc_calendar(path)


def test_non_consecutive_dates_rejected(tmp_path: Path) -> None:
    path = _write(tmp_path, [_meeting("2026-01-27", statement_date=date(2026, 1, 30))])
    with pytest.raises(ValueError, match="day after"):
        load_fomc_calendar(path)


def test_sha256_changes_with_content(tmp_path: Path) -> None:
    first = load_fomc_calendar(_write(tmp_path, [_meeting("2026-01-27")]))
    second = load_fomc_calendar(_write(tmp_path, [_meeting("2026-01-27", sep=True)]))
    assert first.sha256 != second.sha256


def test_missing_next_year_warns_without_error() -> None:
    calendar = load_fomc_calendar()
    assert calendar.warnings(date(2026, 12, 20)) == []
    warnings = calendar.warnings(date(2027, 12, 20))
    assert len(warnings) == 1
    assert "2028" in warnings[0]
