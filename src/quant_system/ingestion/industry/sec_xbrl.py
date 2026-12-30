"""SEC XBRL companyconcept: quarterly capex and remaining performance obligation (USD).

Cash-flow facts are year-to-date. A fact lasting one quarter is the quarter value; a longer
cumulative one minus the previous cumulative fact with the same start gives the quarter.
Nothing is estimated: without the previous fact there is no value. The previous fact is taken
as known when the cumulative one was filed, so a later restatement of only one side (also a
same-day amendment) is never mixed in. Between a reported and a derived quarter the newer filing
wins. On one day an amendment (form ``.../A``) wins; accession numbers only make the order
deterministic, since those of different filer agents do not follow time. Text is untrusted data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.industry.base import Fetcher, FetchResult, Point, decode_json
from quant_system.ingestion.industry.registry import SeriesConfig

VERSION = "sec-companyconcept-v3"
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
    amended: bool = False


def _within(days: int, band: tuple[int, int]) -> bool:
    return band[0] <= days <= band[1]


def parse_facts(payload: object) -> list[Fact]:
    """All USD facts, every filed version of each (start, end)."""
    try:
        return [
            Fact(
                start=date.fromisoformat(entry["start"]) if "start" in entry else None,
                end=date.fromisoformat(entry["end"]),
                value=float(entry["val"]),
                filed=date.fromisoformat(entry["filed"]),
                accession=str(entry["accn"]),
                amended=str(entry.get("form", "")).endswith("/A"),
            )
            for entry in payload["units"]["USD"]
        ]
    except (KeyError, TypeError, ValueError) as error:
        raise ProviderError(f"unexpected companyconcept payload: {type(error).__name__}") from error


def _latest(facts: list[Fact]) -> list[Fact]:
    """One fact per (start, end): the latest ``filed`` wins, then the amendment."""
    latest: dict[tuple[date | None, date], Fact] = {}
    for fact in sorted(facts, key=lambda f: (f.filed, f.amended, f.accession)):
        latest[(fact.start, fact.end)] = fact
    return list(latest.values())


def quarterly_points(facts: list[Fact], series_id: str, url: str, tag: str) -> list[Point]:
    """One value per quarter end: newer filing, then amendment, then a reported quarter."""
    durations = [f for f in facts if f.start is not None]
    best: dict[date, tuple[tuple[date, bool, bool], Point]] = {}

    def offer(rank: tuple[date, bool, bool], point: Point) -> None:
        if point.period_end not in best or rank > best[point.period_end][0]:
            best[point.period_end] = (rank, point)

    for fact in _latest(durations):
        days = (fact.end - fact.start).days
        if _within(days, QUARTER_DAYS):
            offer(
                (fact.filed, fact.amended, True),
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
            if f.start == fact.start
            and (f.filed, f.amended) <= (fact.filed, fact.amended)
            and _within((fact.end - f.end).days, QUARTER_DAYS)
        ]
        if not previous:
            continue
        prior = max(previous, key=lambda f: (f.filed, f.amended, f.end, f.accession))
        offer(
            (fact.filed, fact.amended, False),
            Point(series_id, fact.end, fact.value - prior.value, url,
                  f"{tag} {fact.accession} {fact.start}: YTD {fact.end} - YTD {prior.end}",
                  period_start=prior.end + timedelta(days=1), published_date=fact.filed,
                  flags=("derived_from_ytd",)),
        )  # fmt: skip
    return [best[end][1] for end in sorted(best)]


def instant_points(facts: list[Fact], series_id: str, url: str, tag: str) -> list[Point]:
    return [
        Point(series_id, f.end, f.value, url, f"{tag} {f.accession} at {f.end}",
              published_date=f.filed)
        for f in sorted(_latest(facts), key=lambda f: f.end)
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
