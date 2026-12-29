"""TWSE open data: TSMC (2330) monthly revenue, thousand TWD.

The file holds only the latest month, with the previous and year-ago month as comparatives.
Response text is untrusted data.
"""

from __future__ import annotations

import calendar
from datetime import date

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point, decode_json
from quant_system.ingestion.industry.registry import SeriesConfig

VERSION = "twse-t187ap05-v1"
URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
COMPANY = "2330"
FIELDS = (
    ("營業收入-當月營收", 0, ()),
    ("營業收入-上月營收", -1, ("from_comparative",)),
    ("營業收入-去年當月營收", -12, ("from_comparative",)),
)


def _roc_year_month(text: str) -> tuple[int, int]:
    """ROC year-month ``11511`` -> (2026, 11)."""
    return int(text[:-2]) + 1911, int(text[-2:])


def _roc_date(text: str) -> date:
    year, month = _roc_year_month(text[:-2])
    return date(year, month, int(text[-2:]))


def parse(payload: object, series: SeriesConfig) -> FetchResult:
    if not isinstance(payload, list):
        raise ProviderError("TWSE response must be a list")
    rows = [r for r in payload if isinstance(r, dict) and r.get("公司代號") == COMPANY]
    if len(rows) != 1:
        raise ProviderError(f"expected one TWSE row for {COMPANY}, found {len(rows)}")
    row = rows[0]
    points = []
    try:
        year, month = _roc_year_month(str(row["資料年月"]))
        published = _roc_date(str(row["出表日期"]))
        for field, offset, flags in FIELDS:
            text = str(row[field]).replace(",", "").strip()
            if flags and text in {"", "-"}:
                continue
            index = year * 12 + month - 1 + offset
            y, m = index // 12, index % 12 + 1
            points.append(
                Point(
                    series_id=series.series_id,
                    period_start=date(y, m, 1),
                    period_end=date(y, m, calendar.monthrange(y, m)[1]),
                    value=float(text),
                    source_url=URL,
                    source_locator=f"company {COMPANY} {field}",
                    published_date=published,
                    flags=flags,
                )
            )
    except (KeyError, ValueError) as error:
        raise ProviderError(f"unexpected TWSE row: {type(error).__name__}") from error
    return FetchResult(tuple(points), rows_seen=len(points))


def fetch(fetcher: Fetcher, series: SeriesConfig) -> FetchResult:
    return parse(decode_json(fetcher.get(URL, allowed_hosts=series.allowed_hosts)), series)
