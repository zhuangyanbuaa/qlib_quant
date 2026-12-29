"""Epoch AI data centers (CC-BY): total current power and site count; no text is stored."""

from __future__ import annotations

import csv
import io
import math
from datetime import date

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point
from quant_system.ingestion.industry.registry import SeriesConfig

VERSION = "epoch-data-centers-v1"
URL = "https://epoch.ai/data/data_centers/data_centers.csv"
NAME = "Name"
POWER = "Current power (MW)"
POWER_SERIES = "epoch_data_center_power_mw"
SITES_SERIES = "epoch_data_center_sites"
MIN_ROW_RATIO = 0.5


def parse(payload: bytes, *, on: date, previous_rows: int | None = None) -> FetchResult:
    try:
        reader = csv.DictReader(io.StringIO(payload.decode("utf-8-sig")))
        missing = {NAME, POWER} - set(reader.fieldnames or ())
        if missing:
            raise ProviderError(f"Epoch CSV lacks columns: {sorted(missing)}")
        rows = list(reader)
        powers = [float(row[POWER]) for row in rows if (row[POWER] or "").strip()]
    except (UnicodeDecodeError, csv.Error, ValueError) as error:
        raise ProviderError(f"unreadable Epoch CSV: {type(error).__name__}") from error
    if not rows or not powers:
        raise ProviderError("Epoch CSV has no rows")
    if previous_rows and len(rows) < previous_rows * MIN_ROW_RATIO:
        raise ProviderError(f"row count fell from {previous_rows} to {len(rows)}")
    flags = ("missing_power_values",) if len(powers) < len(rows) else ()
    points = (
        Point(POWER_SERIES, on, round(math.fsum(powers), 6), URL, f"sum of '{POWER}'",
              flags=flags),
        Point(SITES_SERIES, on, float(len(rows)), URL, "row count"),
    )  # fmt: skip
    return FetchResult(points, rows_seen=len(rows))


def fetch(
    fetcher: Fetcher, series: tuple[SeriesConfig, ...], *, on: date, previous_rows: int | None
) -> FetchResult:
    payload = fetcher.get(URL, allowed_hosts=series[0].allowed_hosts)
    return parse(payload, on=on, previous_rows=previous_rows)
