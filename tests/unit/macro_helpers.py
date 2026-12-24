"""Shared helpers for FRED/macro tests (fake transport over hand-written fixtures)."""

from __future__ import annotations

import json
from datetime import time
from pathlib import Path
from uuid import uuid4

from quant_system.ingestion.fred import FredAdapter, MacroSeriesConfig

FIXTURES = Path(__file__).parents[1] / "fixtures" / "fred"

CPI = MacroSeriesConfig(
    series_id="CPIAUCSL",
    release_id=10,
    release_name="Consumer Price Index",
    local_time=time(8, 30),
    timezone="America/New_York",
    units="Index 1982-1984=100",
    stale_after_days=45,
)


class FakeTransport:
    """Serve fixture pages by offset and record every request."""

    def __init__(self, pages: dict[int, str] | None = None) -> None:
        self.pages = pages or {0: "cpiaucsl_page1.json", 2: "cpiaucsl_page2.json"}
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params), timeout))
        name = self.pages[int(params["offset"])]
        return json.loads((FIXTURES / name).read_text())


def make_adapter(transport=None, **kwargs) -> FredAdapter:
    return FredAdapter(
        api_key="test-key", page_limit=2, transport=transport or FakeTransport(), **kwargs
    )


def fetch(fetched_at, transport=None, series=CPI):
    run_id = uuid4()
    result = make_adapter(transport).fetch_series(series, fetched_at_utc=fetched_at, run_id=run_id)
    return run_id, result
