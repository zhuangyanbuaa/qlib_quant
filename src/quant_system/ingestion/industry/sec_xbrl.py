"""SEC XBRL companyconcept: quarterly capex and remaining performance obligation (USD).

Cash-flow facts are year-to-date. A fact lasting one quarter is the quarter value; a longer
cumulative one minus the previous cumulative fact with the same start gives the quarter.
Nothing is estimated: without the previous fact there is no value. Text is untrusted data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point, decode_json
from quant_system.ingestion.industry.registry import SeriesConfig

VERSION = "sec-companyconcept-v1"
URL = "https://data.sec.gov/api/xbrl/companyconcept/CIK{cik:010d}/us-gaap/{tag}.json"
QUARTER_DAYS = (80, 100)
# Half year, nine months, fiscal year (52 / 53 weeks). Other durations are not cumulative facts.
CUMULATIVE_DAYS = ((170, 196), (260, 290), (350, 380))


@dataclass(frozen=True)
class Fact:
    start: date | None
    end: date
    value: float
    filed: date
    accession: str


def _within(days: int, band: tuple[int, int]) -> bool:
    return band[0] <= days <= band[1]


def parse_facts(payload: object) -> list[Fact]:
    """USD facts, one per (start, end): the latest ``filed`` wins."""
    try:
        entries = payload["units"]["USD"]
        latest: dict[tuple[date | None, date], Fact] = {}
        for entry in entries:
            fact = Fact(
                start=date.fromisoformat(entry["start"]) if "start" in entry else None,
                end=date.fromisoformat(entry["end"]),
                value=float(entry["val"]),
                filed=date.fromisoformat(entry["filed"]),
                accession=str(entry["accn"]),
            )
            key = (fact.start, fact.end)
            if key not in latest or (fact.filed, fact.accession) > (
                latest[key].filed,
                latest[key].accession,
            ):
                latest[key] = fact
    except (KeyError, TypeError, ValueError) as error:
        raise ProviderError(f"unexpected companyconcept payload: {type(error).__name__}") from error
    return list(latest.values())


def quarterly_points(facts: list[Fact], series_id: str, url: str, tag: str) -> list[Point]:
    """One value per quarter end; a reported quarter is preferred over a derived one."""
    durations = [f for f in facts if f.start is not None]
    best: dict[date, tuple[tuple[bool, date], Point]] = {}

    def offer(rank: tuple[bool, date], point: Point) -> None:
        if point.period_end not in best or rank > best[point.period_end][0]:
            best[point.period_end] = (rank, point)

    for fact in durations:
        days = (fact.end - fact.start).days
        if _within(days, QUARTER_DAYS):
            offer(
                (True, fact.filed),
                Point(series_id, fact.end, fact.value, url,
                      f"{tag} {fact.accession} {fact.start}..{fact.end}",
                      period_start=fact.start, published_date=fact.filed),
            )  # fmt: skip
            continue
        if not any(_within(days, band) for band in CUMULATIVE_DAYS):
            continue
        previous = [
            f
            for f in durations
            if f.start == fact.start and _within((fact.end - f.end).days, QUARTER_DAYS)
        ]
        if not previous:
            continue
        prior = max(previous, key=lambda f: (f.filed, f.end))
        filed = max(fact.filed, prior.filed)
        offer(
            (False, filed),
            Point(series_id, fact.end, fact.value - prior.value, url,
                  f"{tag} {fact.accession} {fact.start}: YTD {fact.end} - YTD {prior.end}",
                  period_start=prior.end + timedelta(days=1), published_date=filed,
                  flags=("derived_from_ytd",)),
        )  # fmt: skip
    return [best[end][1] for end in sorted(best)]


def instant_points(facts: list[Fact], series_id: str, url: str, tag: str) -> list[Point]:
    return [
        Point(series_id, f.end, f.value, url, f"{tag} {f.accession} at {f.end}",
              published_date=f.filed)
        for f in sorted(facts, key=lambda f: f.end)
        if f.start is None
    ]  # fmt: skip


def fetch(fetcher: Fetcher, series: tuple[SeriesConfig, ...], *, user_agent: str) -> FetchResult:
    """All configured series; the first tag of a series that yields values is used."""
    points: list[Point] = []
    for item in series:
        found: list[Point] = []
        for tag in item.tags:
            url = URL.format(cik=item.cik, tag=tag)
            payload = fetcher.get(url, allowed_hosts=item.allowed_hosts, user_agent=user_agent)
            build = quarterly_points if item.period_type == "quarter" else instant_points
            found = build(parse_facts(decode_json(payload)), item.series_id, url, tag)
            if found:
                break
        if not found:
            raise ProviderError(f"no values for {item.series_id}")
        points += found
    return FetchResult(tuple(points), rows_seen=len(points))
