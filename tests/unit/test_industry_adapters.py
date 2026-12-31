"""B6 industry registry and adapters (fixtures trimmed from public files; no network)."""

import io
import json
from datetime import date
from pathlib import Path

import openpyxl
import pytest
import yaml

from quant_system.ingestion.base import ProviderError, TransientProviderError
from quant_system.ingestion.industry import census, epoch, sec_xbrl, twse
from quant_system.ingestion.industry.base import Fetcher
from quant_system.ingestion.industry.registry import load_industry_registry
from quant_system.ingestion.reliability import (
    DailyCallBudget,
    ProviderGuard,
    RetryPolicy,
    SlidingWindowRateLimiter,
)
from quant_system.settings import PROJECT_ROOT

CONFIG = PROJECT_ROOT / "configs" / "sources" / "industry.yaml"
FIXTURES = Path(__file__).parents[1] / "fixtures" / "industry"
REGISTRY = load_industry_registry(CONFIG)


def test_registry_rejects_unknown_series_and_sources():
    assert REGISTRY.get("semi_sales_3mma").entry_method == "agent"
    with pytest.raises(ValueError, match="unknown industry series"):
        REGISTRY.get("made_up")
    with pytest.raises(ValueError, match="unknown industry source"):
        REGISTRY.for_source("wsts")
    ids = {item.series_id for item in REGISTRY.series}
    assert {"rpo_msft", "rpo_googl", "rpo_orcl"} <= ids
    assert not {"rpo_amzn", "rpo_meta"} & ids


def test_registry_validation(tmp_path):
    payload = yaml.safe_load(CONFIG.read_text())
    payload["series"].append(payload["series"][0])
    path = tmp_path / "industry.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ValueError, match="duplicate"):
        load_industry_registry(path)


def test_response_size_limit_and_host_allowlist():
    limits = REGISTRY.providers["twse"].model_copy(update={"max_response_bytes": 10})
    fetcher = Fetcher(limits, transport=lambda *args: b"x" * 11)
    with pytest.raises(ProviderError, match="maximum size"):
        fetcher.get(twse.URL, allowed_hosts=("openapi.twse.com.tw",))
    with pytest.raises(ProviderError, match="host not allowed"):
        fetcher.get("https://evil.test/x", allowed_hosts=("openapi.twse.com.tw",))


def test_retries_are_bounded_and_spaced():
    calls, sleeps = [], []

    def transport(*args):
        calls.append(args)
        raise TransientProviderError("HTTP 503")

    guard = ProviderGuard(
        budget=DailyCallBudget(10),
        limiter=SlidingWindowRateLimiter(60),
        retry=RetryPolicy(attempts=2, initial_backoff_seconds=0, jitter_seconds=0),
        sleeper=lambda _: None,
    )
    limits = REGISTRY.providers["sec_xbrl"]
    fetcher = Fetcher(
        limits, guard=guard, transport=transport, clock=lambda: 0.0, sleeper=sleeps.append
    )
    with pytest.raises(TransientProviderError):
        fetcher.get("https://data.sec.gov/x", allowed_hosts=("data.sec.gov",))
    assert len(calls) == 2
    assert sleeps == [0.5]  # at most two requests per second


def test_twse_converts_roc_dates_and_flags_comparatives():
    payload = json.loads((FIXTURES / "twse_t187ap05.json").read_text())
    result = twse.parse(payload, REGISTRY.get("tsmc_monthly_revenue"))
    assert [(p.period_end, p.value, p.flags) for p in result.points] == [
        (date(2026, 11, 30), 561906541.0, ()),
        (date(2026, 10, 31), 586890319.0, ("from_comparative",)),
        (date(2025, 11, 30), 343613802.0, ("from_comparative",)),
    ]
    assert result.points[0].published_date == date(2026, 12, 17)
    with pytest.raises(ProviderError):
        twse.parse(payload[:0], REGISTRY.get("tsmc_monthly_revenue"))


def workbook(rows):
    book = openpyxl.Workbook()
    for row in rows:
        book.active.append(row)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_census_locates_column_by_header_and_strips_markers():
    series = REGISTRY.get("census_data_center_construction")
    result = census.parse((FIXTURES / "census_privsatime.xlsx").read_bytes(), series)
    by_end = {p.period_end: p for p in result.points}
    assert by_end[date(2026, 10, 31)].value == 105186
    assert by_end[date(2026, 10, 31)].flags == ("preliminary",)
    assert by_end[date(2026, 9, 30)].flags == ("revised",)
    assert date(1993, 11, 30) not in by_end  # blank before the series starts

    moved = workbook([["title"], ["Data\ncenter", "Other", "Date"], [5, 1, "Jan-26p"]])
    (point,) = census.parse(moved, series).points
    assert (point.value, point.period_end) == (5.0, date(2026, 1, 31))
    with pytest.raises(ProviderError, match="not found"):
        census.parse(workbook([["Date", "Office"], ["Jan-26", 1]]), series)
    with pytest.raises(ProviderError, match="unreadable"):
        census.parse(b"not a workbook", series)


def test_epoch_totals_and_rejections():
    payload = (FIXTURES / "epoch_data_centers.csv").read_bytes()
    result = epoch.parse(payload, on=date(2026, 12, 29), previous_rows=8)
    assert [(p.series_id, p.value) for p in result.points] == [
        ("epoch_data_center_power_mw", 1246 + 824 + 833 + 1037),
        ("epoch_data_center_sites", 4),
    ]
    assert result.rows_seen == 4
    with pytest.raises(ProviderError, match="row count fell"):
        epoch.parse(payload, on=date(2026, 12, 29), previous_rows=9)
    with pytest.raises(ProviderError, match="lacks columns"):
        epoch.parse(b"Name,Owner\na,b\n", on=date(2026, 12, 29))


def fact(start, end, value, filed="2026-12-01"):
    entry = {"end": end, "val": value, "filed": filed, "accn": f"a-{filed}"}
    return entry | ({"start": start} if start else {})


def quarters(*entries):
    facts = sec_xbrl.parse_facts({"units": {"USD": list(entries)}})
    return sec_xbrl.quarterly_points(facts, "capex_msft", "https://data.sec.gov/x", "Tag")


def test_capex_quarters_from_year_to_date():
    q1 = fact("2026-01-01", "2026-03-31", 100)
    h1 = fact("2026-01-01", "2026-06-30", 250)
    nine = fact("2026-01-01", "2026-09-30", 450)
    assert [p.value for p in quarters(q1, h1)] == [100, 150]
    assert [p.period_end for p in quarters(q1, nine)] == [date(2026, 3, 31)]  # no Q2, no Q3
    odd = [fact("2026-01-01", "2026-02-09", 7), fact("2026-01-01", "2026-05-10", 90)]
    assert not quarters(*odd)
    assert [p.value for p in quarters(q1, *odd[1:])] == [100]
    restated = fact("2026-01-01", "2026-03-31", 110, filed="2026-12-02")
    # filed after the half year: restates Q1 itself, not the basis of the derived Q2
    assert [p.value for p in quarters(q1, restated, h1)] == [110, 150]


def test_newest_filing_wins_between_direct_and_derived_quarter():
    q1 = fact("2026-01-01", "2026-03-31", 100, filed="2026-05-01")
    q2 = fact("2026-04-01", "2026-06-30", 150, filed="2026-08-01")
    h1 = fact("2026-01-01", "2026-06-30", 270, filed="2026-09-01")
    revised = quarters(q1, q2, h1)[-1]
    assert (revised.value, revised.published_date) == (170, date(2026, 9, 1))
    assert revised.flags == ("derived_from_ytd",)
    same_day = fact("2026-01-01", "2026-06-30", 270, filed="2026-08-01")
    assert quarters(q1, q2, same_day)[-1].value == 150


def test_derived_quarter_uses_prior_cumulative_known_when_cumulative_was_filed():
    nine = fact("2025-01-01", "2025-09-30", 450, filed="2025-11-01")
    year = fact("2025-01-01", "2025-12-31", 700, filed="2026-02-01")
    restated = fact("2025-01-01", "2025-09-30", 500, filed="2026-11-01")
    q4 = quarters(nine, year, restated)[-1]
    assert (q4.value, q4.published_date) == (250, date(2026, 2, 1))
    assert not quarters(year, restated)  # no version of the nine months was known then
    assert sec_xbrl.VERSION == "sec-companyconcept-v3"


def filing(start, end, value, accn, form="10-Q", filed="2026-08-01"):
    return fact(start, end, value, filed) | {"accn": accn, "form": form}


def test_same_day_amendment_beats_the_original_whatever_the_accession_numbers():
    q1 = fact("2026-01-01", "2026-03-31", 100, filed="2026-05-01")
    # the amendment comes from another filer agent, so its accession number sorts first
    original = filing("2026-01-01", "2026-06-30", 250, "b-original")
    amended = filing("2026-01-01", "2026-06-30", 270, "a-amended", form="10-Q/A")
    for entries in ((q1, original, amended), (q1, amended, original)):
        assert quarters(*entries)[-1].value == 170
    # an amended cumulative fact also beats the quarter reported that day
    direct = filing("2026-04-01", "2026-06-30", 150, "c-direct")
    assert quarters(q1, direct, amended)[-1].value == 170
    # and the amended previous cumulative is the one subtracted
    first = filing("2026-01-01", "2026-03-31", 100, "b-q1", filed="2026-05-01")
    fixed = filing("2026-01-01", "2026-03-31", 80, "a-q1", form="10-Q/A", filed="2026-05-01")
    assert quarters(first, fixed, original)[-1].value == 170


def test_original_cumulative_ignores_a_same_day_amendment_of_the_previous_one():
    q1 = filing("2026-01-01", "2026-03-31", 100, "b-original")
    h1 = filing("2026-01-01", "2026-06-30", 250, "b-original")
    revised_q1 = filing("2026-01-01", "2026-03-31", 80, "a-amended", form="10-Q/A")
    assert quarters(q1, h1, revised_q1)[-1].value == 150
    # an amendment restating both sides is derived from the amended pair
    revised_h1 = filing("2026-01-01", "2026-06-30", 270, "a-amended", form="10-Q/A")
    assert quarters(q1, h1, revised_q1, revised_h1)[-1].value == 190


def fixture_points(name):
    payload = json.loads((FIXTURES / name).read_text())
    facts = sec_xbrl.parse_facts(payload)
    return {p.period_end: p.value for p in sec_xbrl.quarterly_points(facts, "s", "https://x", "t")}


def test_capex_real_facts_with_quarter_cumulative_and_trailing_twelve_months():
    msft = fixture_points("sec_msft_capex.json")
    assert msft[date(2025, 9, 30)] == 19_394_000_000  # fiscal Q1
    assert msft[date(2025, 12, 31)] == 29_876_000_000
    assert msft[date(2026, 6, 30)] == 115_948_000_000 - 80_146_000_000
    amzn = fixture_points("sec_amzn_capex.json")
    assert amzn[date(2026, 3, 31)] == 44_203_000_000  # not the twelve months to that date
    assert amzn[date(2026, 6, 30)] == 54_208_000_000
    assert amzn[date(2026, 9, 30)] == 77_259_000_000
    assert amzn[date(2025, 12, 31)] == 131_819_000_000 - 92_297_000_000


def test_rpo_instants():
    facts = sec_xbrl.parse_facts(json.loads((FIXTURES / "sec_msft_rpo.json").read_text()))
    points = sec_xbrl.instant_points(facts, "rpo_msft", "https://x", "t")
    assert points[-1].value == 683_000_000_000
    assert points[-1].period_start is None
