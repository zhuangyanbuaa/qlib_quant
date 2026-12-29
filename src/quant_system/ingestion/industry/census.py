"""Census C30: private data-center construction, seasonally adjusted annual rate.

The column is located by header text. Workbook content is untrusted data.
"""

from __future__ import annotations

import calendar
import io
import re
from datetime import date, datetime

import openpyxl

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point
from quant_system.ingestion.industry.registry import SeriesConfig

VERSION = "census-privsatime-v1"
URL = "https://www.census.gov/construction/c30/xlsx/privsatime.xlsx"
COLUMN = "data center"
HEADER_ROWS = 20
MARKERS = {"p": "preliminary", "r": "revised"}
_DATE = re.compile(r"^([A-Z][a-z]{2}-\d{2})([pr]?)$")


def _header(value: object) -> str:
    return " ".join(str(value or "").replace("_x000D_", " ").split()).casefold()


def _month(value: object) -> tuple[date, tuple[str, ...]] | None:
    if isinstance(value, datetime):
        return value.date().replace(day=1), ()
    match = _DATE.match(str(value or "").strip())
    if not match:
        return None  # titles and footnotes
    first = datetime.strptime(match[1], "%b-%y").date()
    return first, ((MARKERS[match[2]],) if match[2] else ())


def _rows(payload: bytes) -> list[tuple[object, ...]]:
    try:
        book = openpyxl.load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
        try:
            return list(book.worksheets[0].iter_rows(values_only=True))
        finally:
            book.close()
    except Exception as error:  # openpyxl raises many unrelated types on a bad file
        raise ProviderError(f"unreadable workbook: {type(error).__name__}") from error


def parse(payload: bytes, series: SeriesConfig) -> FetchResult:
    rows = _rows(payload)
    header_index = date_column = value_column = None
    for index, row in enumerate(rows[:HEADER_ROWS]):
        names = [_header(cell) for cell in row]
        if names.count("date") == 1 and names.count(COLUMN) == 1:
            header_index, date_column = index, names.index("date")
            value_column = names.index(COLUMN)
            break
    if header_index is None:
        raise ProviderError("header row with 'Date' and 'Data center' not found")
    points = []
    for row in rows[header_index + 1 :]:
        parsed = _month(row[date_column]) if len(row) > date_column else None
        if parsed is None:
            continue
        first, flags = parsed
        cell = row[value_column] if len(row) > value_column else None
        if cell is None or str(cell).strip() == "":
            continue  # the series starts later than the file
        if not isinstance(cell, int | float):
            raise ProviderError(f"non-numeric Data center value for {first:%Y-%m}")
        points.append(
            Point(
                series_id=series.series_id,
                period_start=first,
                period_end=first.replace(day=calendar.monthrange(first.year, first.month)[1]),
                value=float(cell),
                source_url=URL,
                source_locator=f"column 'Data center', row {first:%b-%y}",
                flags=flags,
            )
        )
    if not points:
        raise ProviderError("no Data center values found")
    return FetchResult(tuple(points), rows_seen=len(points))


def fetch(fetcher: Fetcher, series: SeriesConfig) -> FetchResult:
    return parse(fetcher.get(URL, allowed_hosts=series.allowed_hosts), series)
