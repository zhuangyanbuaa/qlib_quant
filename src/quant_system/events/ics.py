"""RFC 5545 rendering of calendar rows (pure, no I/O)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime

CRLF = "\r\n"
MAX_LINE_OCTETS = 75
PRODID = "-//quant-system//events calendar//EN"


def escape_text(value: str) -> str:
    """Escape a TEXT value: backslash, semicolon, comma, and newlines."""
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    return (
        value.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def fold_line(line: str) -> str:
    """Fold at 75 octets (UTF-8 safe); continuation lines start with one space."""
    if len(line.encode()) <= MAX_LINE_OCTETS:
        return line
    parts: list[str] = []
    current = ""
    limit = MAX_LINE_OCTETS
    for char in line:
        if len((current + char).encode()) > limit:
            parts.append(current)
            current = char
            limit = MAX_LINE_OCTETS - 1  # the leading space counts as an octet
        else:
            current += char
    parts.append(current)
    return (CRLF + " ").join(parts)


def _utc_stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def event_uid(kind: str, key: str) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "-_.:" else "-" for ch in key)
    return f"{kind}-{safe}@quant-system"


def render_ics(rows: Iterable[Mapping[str, object]], *, dtstamp: datetime) -> str:
    """One VEVENT per row. Timed rows use UTC DTSTART; untimed rows are all-day (local date)."""
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN"]
    for row in rows:
        lines.append("BEGIN:VEVENT")
        lines.append(f"UID:{row['uid']}")
        lines.append(f"DTSTAMP:{_utc_stamp(dtstamp)}")
        if row.get("start_utc"):
            start = datetime.fromisoformat(str(row["start_utc"]).replace("Z", "+00:00"))
            lines.append(f"DTSTART:{_utc_stamp(start)}")
        else:
            local = date.fromisoformat(str(row["local_date"]))
            lines.append(f"DTSTART;VALUE=DATE:{local:%Y%m%d}")
        lines.append(f"SUMMARY:{escape_text(str(row['title']))}")
        description = [f"kind: {row['kind']}", f"source: {row['source']}"]
        if row.get("source_version"):
            description.append(f"source_version: {row['source_version']}")
        description.append(f"timezone: {row['timezone']}")
        if row.get("local_time"):
            description.append(f"local_time: {row['local_time']}")
        if row.get("detail"):
            description.append(str(row["detail"]))
        if row.get("stale"):
            description.append("STALE")
        lines.append(f"DESCRIPTION:{escape_text(chr(10).join(description))}")
        if row.get("url"):
            lines.append(f"URL:{escape_text(str(row['url']))}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return CRLF.join(fold_line(line) for line in lines) + CRLF
