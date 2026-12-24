from datetime import UTC, datetime

from quant_system.events.ics import escape_text, event_uid, fold_line, render_ics

STAMP = datetime(2026, 12, 18, 22, 0, tzinfo=UTC)


def row(**kw):
    base = {
        "kind": "manual", "uid": "manual-abc@quant-system", "title": "T",
        "local_date": "2026-12-21", "local_time": None, "timezone": "Asia/Taipei",
        "start_utc": None, "source": "manual", "source_version": "v1", "stale": False,
    }  # fmt: skip
    return {**base, **kw}


def test_all_day_event_uses_value_date_with_local_date() -> None:
    text = render_ics([row()], dtstamp=STAMP)
    assert "DTSTART;VALUE=DATE:20261221\r\n" in text


def test_timed_event_uses_utc() -> None:
    timed = row(start_utc="2026-12-18T13:30:00+00:00", local_time="08:30")
    text = render_ics([timed], dtstamp=STAMP)
    assert "DTSTART:20261218T133000Z\r\n" in text


def test_crlf_only_one_vevent_per_row_and_envelope() -> None:
    text = render_ics([row(), row(uid="manual-def@quant-system")], dtstamp=STAMP)
    assert text.startswith("BEGIN:VCALENDAR\r\n") and text.endswith("END:VCALENDAR\r\n")
    assert "\n" not in text.replace("\r\n", "")
    assert text.count("BEGIN:VEVENT") == 2 == text.count("END:VEVENT")
    assert "VERSION:2.0\r\n" in text and "DTSTAMP:20261218T220000Z\r\n" in text


def test_text_escaping_and_no_raw_newline_in_summary() -> None:
    assert escape_text("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    text = render_ics([row(title="Rule, part 1; see\nnote")], dtstamp=STAMP)
    assert "SUMMARY:Rule\\, part 1\\; see\\nnote\r\n" in text


def test_long_lines_folded_at_75_octets() -> None:
    text = render_ics([row(title="x" * 200 + "é" * 50)], dtstamp=STAMP)
    for line in text.split("\r\n"):
        assert len(line.encode()) <= 75
    unfolded = text.replace("\r\n ", "")
    assert "SUMMARY:" + "x" * 200 + "é" * 50 in unfolded
    assert fold_line("short") == "short"


def test_uid_format() -> None:
    assert event_uid("earnings", "MU-2026-12-21") == "earnings-MU-2026-12-21@quant-system"
    assert " " not in event_uid("manual", "a b\nc")
