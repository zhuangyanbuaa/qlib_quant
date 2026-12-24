"""Merge the B1 event sources into one display-only calendar (D-C4). No rule reads this."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

from quant_system.board.options import earnings_implied_moves
from quant_system.domain.clocks import NyseSessionClock
from quant_system.events.expirations import monthly_expirations
from quant_system.events.fomc import FomcCalendar
from quant_system.events.ics import event_uid, render_ics
from quant_system.storage.duckdb import DuckDBAnalytics

NEXT_SESSIONS = 3
RECENT_FR_SESSIONS = 7
WEEK_DAYS = 7
MONTH_DAYS = 30
NY = "America/New_York"


@dataclass(frozen=True)
class StaleConfig:
    """``stale_after_days`` per source; FRED is keyed by release_id (min over its series)."""

    fred_release_days: dict[int, int]
    federal_register_days: int
    earnings_days: int


def report_session(cutoff: datetime) -> date:
    """Latest XNYS session whose close is at or before the cutoff."""
    return NyseSessionClock(availability_delay=timedelta(0)).latest_completed_session(cutoff)


def _null(value: object) -> bool:
    return value is None or bool(pd.isna(value))


def _dt(value: object) -> datetime | None:
    if _null(value):
        return None
    return pd.Timestamp(value).to_pydatetime().astimezone(UTC)


def _day(value: object) -> date:
    return pd.Timestamp(value).date()


def _time(value: object) -> time | None:
    if _null(value):
        return None
    return value if isinstance(value, time) else time.fromisoformat(str(value))


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _hhmm(value: time | None) -> str | None:
    return None if value is None else value.strftime("%H:%M")


def _row(
    *, kind: str, key: str, title: str, local_date: date, local_time: time | None,
    timezone: str, start_utc: datetime | None, source: str, source_version: str | None,
    fetched_at_utc: datetime | None, stale: bool, url: str | None = None,
    detail: str | None = None, **extra: Any,
) -> dict[str, Any]:  # fmt: skip
    return {
        "kind": kind, "uid": event_uid(kind, key), "title": title,
        "local_date": local_date.isoformat(), "local_time": _hhmm(local_time),
        "timezone": timezone, "start_utc": _iso(start_utc), "source": source,
        "source_version": source_version, "fetched_at_utc": _iso(fetched_at_utc),
        "stale": stale, "url": url or None, "detail": detail, **extra,
    }  # fmt: skip


def _is_stale(fetched: datetime | None, cutoff: datetime, days: int, flagged: object) -> bool:
    if fetched is None:
        return True
    return bool(flagged) or (cutoff - fetched) > timedelta(days=days)


def _fred_rows(db, cutoff, stale: StaleConfig, missing: list[str]) -> list[dict[str, Any]]:
    frame = db.query_macro_release_dates(cutoff_utc=cutoff)
    if frame.empty:
        missing.append("fred_release_dates")
        return []
    seen = {int(i) for i in frame["release_id"].unique()}
    missing.extend(f"fred_release:{i}" for i in sorted(set(stale.fred_release_days) - seen))
    rows = []
    for rec in frame.to_dict("records"):
        fetched = _dt(rec["fetched_at_utc"])
        release_id = int(rec["release_id"])
        days = stale.fred_release_days.get(release_id, 45)
        rows.append(_row(
            kind="macro_release", key=f"{release_id}-{_day(rec['release_date'])}",
            title=str(rec["release_name"]), local_date=_day(rec["release_date"]),
            local_time=_time(rec["local_time"]), timezone=str(rec["timezone"]),
            start_utc=_dt(rec["scheduled_at_utc"]), source=str(rec["source"]),
            source_version=str(rec["source_version"]), fetched_at_utc=fetched,
            stale=_is_stale(fetched, cutoff, days, rec["is_stale"]),
            detail="release time inferred",
        ))  # fmt: skip
    return rows


def _fomc_rows(fomc: FomcCalendar, cutoff, warnings: list[str]) -> list[dict[str, Any]]:
    known_after = datetime.combine(fomc.verified_at, time(0), tzinfo=UTC) > cutoff
    if known_after:
        warnings.append(
            f"fomc calendar verified_at={fomc.verified_at} is after cutoff "
            f"{cutoff.isoformat()}; rows reflect later knowledge"
        )
    warnings.extend(fomc.warnings(cutoff.date()))
    return [
        _row(
            kind="fomc", key=str(m.statement_date),
            title="FOMC statement" + (" + SEP" if m.sep else ""),
            local_date=m.statement_date, local_time=m.statement_local_time, timezone=m.timezone,
            start_utc=m.statement_at_utc, source="fomc_yaml", source_version="fomc-yaml-v1",
            fetched_at_utc=None, stale=False, url=fomc.source_url,
            detail=f"meeting starts {m.start_date}",
            config_sha256=fomc.sha256, verified_at=fomc.verified_at.isoformat(),
            known_after_cutoff=known_after,
        )
        for m in fomc.meetings
    ]  # fmt: skip


def _manual_rows(db, cutoff, missing: list[str]) -> list[dict[str, Any]]:
    frame = db.query_manual_events(cutoff_utc=cutoff)
    if frame.empty:
        missing.append("manual_events")
        return []
    rows = []
    for rec in frame.to_dict("records"):
        local_time = _time(rec["local_time"])
        day = _day(rec["event_date"])
        start = (
            datetime.combine(day, local_time, tzinfo=ZoneInfo(str(rec["timezone"]))).astimezone(UTC)
            if local_time
            else None
        )
        note = "" if _null(rec["note"]) else str(rec["note"])
        rows.append(_row(
            kind="manual", key=str(rec["event_id"]), title=str(rec["title"]), local_date=day,
            local_time=local_time, timezone=str(rec["timezone"]), start_utc=start,
            source=str(rec["source"]), source_version=str(rec["source_version"]),
            fetched_at_utc=_dt(rec["fetched_at_utc"]), stale=False,
            url=None if _null(rec["source_url"]) else str(rec["source_url"]),
            detail=f"{rec['event_type']}; {note}" if note else str(rec["event_type"]),
        ))  # fmt: skip
    return rows


def _earnings_rows(db, cutoff, stale: StaleConfig, missing: list[str]) -> list[dict[str, Any]]:
    frame = db.query_earnings_calendar_upcoming(cutoff_utc=cutoff)
    if frame.empty:
        missing.append("earnings_calendar")
        return []
    moves = earnings_implied_moves(
        db.query_option_quotes(
            cutoff_utc=cutoff, symbols=tuple(sorted({str(s) for s in frame["symbol"]}))
        ),
        [(str(rec["symbol"]), _day(rec["report_date"])) for rec in frame.to_dict("records")],
    )
    rows = []
    for rec in frame.to_dict("records"):
        fetched = _dt(rec["fetched_at_utc"])
        day = _day(rec["report_date"])
        move = moves.get((str(rec["symbol"]), day), {})
        tod = None if _null(rec["time_of_day"]) else str(rec["time_of_day"])
        rows.append(_row(
            kind="earnings", key=f"{rec['symbol']}-{day}",
            title=f"{rec['symbol']} earnings", local_date=day, local_time=None, timezone=NY,
            start_utc=None, source=str(rec["source"]), source_version=str(rec["source_version"]),
            fetched_at_utc=fetched,
            stale=_is_stale(fetched, cutoff, stale.earnings_days, rec["is_stale"]),
            detail=f"{rec['name']}; {tod}" if tod else str(rec["name"]),
            implied_move_pct=move.get("implied_move_pct"), atm_iv=move.get("atm_iv"),
            options_quote_session=move.get("options_quote_session"),
        ))  # fmt: skip
    return rows


def _federal_register_rows(
    db, cutoff, stale: StaleConfig, since: date, missing: list[str]
) -> list[dict[str, Any]]:
    everything = db.query_federal_register_documents(cutoff_utc=cutoff)
    if everything.empty:
        missing.append("federal_register")
        return []
    rows = []
    for rec in everything.to_dict("records"):
        day = _day(rec["publication_date"])
        if day < since:
            continue
        fetched = _dt(rec["fetched_at_utc"])
        rows.append(_row(
            kind="federal_register", key=str(rec["document_number"]), title=str(rec["title"]),
            local_date=day, local_time=None, timezone=NY, start_utc=None,
            source=str(rec["source"]), source_version=str(rec["source_version"]),
            fetched_at_utc=fetched,
            stale=_is_stale(fetched, cutoff, stale.federal_register_days, rec["is_stale"]),
            url=None if _null(rec["html_url"]) else str(rec["html_url"]),
            detail=f"{rec['type']}; matched {rec['matched_query']}",
        ))  # fmt: skip
    return rows


def _expiration_rows(start: date, end: date) -> list[dict[str, Any]]:
    return [
        _row(
            kind="option_expiration", key=e.month, title="Monthly option expiration",
            local_date=e.expiration_date, local_time=None, timezone=NY, start_utc=None,
            source="computed", source_version="expirations-v1", fetched_at_utc=None,
            stale=False, detail=f"rule {e.rule}; unverified",
            computed=True, rule_verified=e.rule_verified,
        )
        for e in monthly_expirations(start, end)
    ]  # fmt: skip


def _sort_key(row: dict[str, Any]) -> tuple[str, str, str, str]:
    return (row["local_date"], row["local_time"] or "", row["kind"], row["uid"])


def _in_range(rows: Iterable[dict[str, Any]], start: date, end: date) -> list[dict[str, Any]]:
    lo, hi = start.isoformat(), end.isoformat()
    return sorted((r for r in rows if lo <= r["local_date"] <= hi), key=_sort_key)


def build_calendar(
    db: DuckDBAnalytics,
    *,
    cutoff: datetime,
    fomc: FomcCalendar,
    stale: StaleConfig,
) -> dict[str, Any]:
    """Return the calendar payload; ``db`` must have had ``refresh_macro_views()`` called."""
    if cutoff.utcoffset() is None:
        raise ValueError("cutoff must be timezone-aware")
    cutoff = cutoff.astimezone(UTC)
    clock = NyseSessionClock(availability_delay=timedelta(0))
    session = clock.latest_completed_session(cutoff)
    third = session
    for _ in range(NEXT_SESSIONS):
        third = clock.next_session(third)
    recent_since = clock.overlap_start(session, RECENT_FR_SESSIONS - 1)
    month_end = session + timedelta(days=MONTH_DAYS)

    missing: list[str] = []
    warnings: list[str] = []
    fr_rows = _federal_register_rows(db, cutoff, stale, recent_since, missing)
    upcoming = [
        *_fred_rows(db, cutoff, stale, missing),
        *_fomc_rows(fomc, cutoff, warnings),
        *_manual_rows(db, cutoff, missing),
        *_earnings_rows(db, cutoff, stale, missing),
        *_expiration_rows(session, month_end),
    ]
    windows = {
        "next_3_sessions": (session, third),
        "1_week": (session, session + timedelta(days=WEEK_DAYS)),
        "1_month": (session, month_end),
    }
    return {
        "cutoff_utc": cutoff.isoformat(),
        "session": session.isoformat(),
        "windows": {
            name: {"start": a.isoformat(), "end": b.isoformat(), "rows": _in_range(upcoming, a, b)}
            for name, (a, b) in windows.items()
        },
        "recent_federal_register": {
            "since": recent_since.isoformat(),
            "rows": _in_range(fr_rows, recent_since, session),
        },
        "missing_sources": sorted(set(missing)),
        "warnings": warnings,
    }


def ics_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Union of all window rows, deduplicated by UID."""
    seen: dict[str, dict[str, Any]] = {}
    for window in payload["windows"].values():
        for row in window["rows"]:
            seen.setdefault(row["uid"], row)
    return sorted(seen.values(), key=_sort_key)


def write_calendar(payload: dict[str, Any], reports_dir: Path) -> tuple[Path, Path]:
    """Write calendar.json and calendar.ics under ``<reports_dir>/events/<session>/``."""
    out = reports_dir / "events" / payload["session"]
    out.mkdir(parents=True, exist_ok=True)
    json_path, ics_path = out / "calendar.json", out / "calendar.ics"
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    cutoff = datetime.fromisoformat(payload["cutoff_utc"])
    with ics_path.open("w", newline="", encoding="utf-8") as handle:
        handle.write(render_ics(ics_rows(payload), dtstamp=cutoff))
    return json_path, ics_path
