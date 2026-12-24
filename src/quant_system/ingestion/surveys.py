"""Manual NAAIM / AAII CSV import: whole-file validation, exact import-time availability."""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from quant_system.domain.models import SurveyObservation

SURVEY_SOURCE = "manual"
SURVEY_SOURCE_VERSION = "survey-manual-v1"
MAX_BYTES = 100_000
NAAIM_RANGE = (-200.0, 200.0)
AAII_SUM_TOLERANCE = 0.02
COLUMNS = {
    "naaim": ["date", "exposure"],
    "aaii": ["date", "bullish", "neutral", "bearish"],
}
AAII_SERIES = {
    "bullish": "AAII_BULLISH",
    "neutral": "AAII_NEUTRAL",
    "bearish": "AAII_BEARISH",
}


def _finite(text: str, line: int, column: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"line {line}: {column} is not a number") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"line {line}: {column} is not finite")
    return value


def parse_survey_csv(
    text: str, kind: str, *, fetched_at_utc: datetime, run_id: UUID
) -> list[SurveyObservation]:
    """Parse and validate the whole file; any bad row raises and nothing is returned."""
    if kind not in COLUMNS:
        raise ValueError("kind must be naaim or aaii")
    if len(text.encode("utf-8")) > MAX_BYTES:
        raise ValueError("survey file exceeds 100 KB")
    fetched = fetched_at_utc.astimezone(UTC)
    today_ny = fetched.astimezone(ZoneInfo("America/New_York")).date()
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if header is None or [name.strip().lower() for name in header] != COLUMNS[kind]:
        raise ValueError(f"header must be {','.join(COLUMNS[kind])}")
    seen: set[date] = set()
    records: list[SurveyObservation] = []
    for line, row in enumerate(reader, start=2):
        if not row or not any(cell.strip() for cell in row):
            continue
        if len(row) != len(COLUMNS[kind]):
            raise ValueError(f"line {line}: expected {len(COLUMNS[kind])} columns")
        cells = [cell.strip() for cell in row]
        try:
            observed = date.fromisoformat(cells[0])
        except ValueError:
            raise ValueError(f"line {line}: date must be YYYY-MM-DD") from None
        if observed > today_ny:
            raise ValueError(f"line {line}: observation date {observed} is after the import date")
        if observed in seen:
            raise ValueError(f"line {line}: duplicate date {observed}")
        seen.add(observed)
        if kind == "naaim":
            exposure = _finite(cells[1], line, "exposure")
            if not NAAIM_RANGE[0] <= exposure <= NAAIM_RANGE[1]:
                raise ValueError(f"line {line}: exposure outside [-200, 200]")
            values = [("NAAIM_EXPOSURE", exposure, "percent_exposure")]
        else:
            percent = any(cell.endswith("%") for cell in cells[1:])
            parts = [_finite(cell.rstrip("%"), line, name) for cell, name in
                     zip(cells[1:], AAII_SERIES, strict=True)]  # fmt: skip
            if percent or sum(parts) > 1.5:
                parts = [part / 100 for part in parts]
            if any(not 0.0 <= part <= 1.0 for part in parts):
                raise ValueError(f"line {line}: each component must lie in [0, 1]")
            if abs(sum(parts) - 1.0) > AAII_SUM_TOLERANCE:
                raise ValueError(f"line {line}: components must sum to 1 +/- 0.02")
            values = [(AAII_SERIES[name], part, "fraction") for name, part in
                      zip(AAII_SERIES, parts, strict=True)]  # fmt: skip
        records += [
            SurveyObservation(
                source=SURVEY_SOURCE,
                source_version=SURVEY_SOURCE_VERSION,
                fetched_at_utc=fetched,
                available_at_utc=fetched,
                ingestion_run_id=run_id,
                is_stale=False,
                quality_flags=("manual_transcription",),
                series_id=series_id,
                observation_date=observed,
                value=value,
                units=units,
            )
            for series_id, value, units in values
        ]
    if not records:
        raise ValueError("survey file has no data rows")
    return records
