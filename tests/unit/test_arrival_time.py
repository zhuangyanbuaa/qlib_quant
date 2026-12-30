"""Raw rows carry the time the response arrived, not the time the request started."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from macro_helpers import FakeTransport
from test_options_adapter import FETCH, SESSION, FakeTicker, make_adapter

import quant_system.operations.info_sources as info_sources
from quant_system.ingestion import factory
from quant_system.ingestion.cftc_cot import CftcCotAdapter
from quant_system.ingestion.fred import release_configs
from quant_system.operations.info_refresh import STEPS, run_info_phase
from quant_system.operations.registry import PipelineRegistry
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures"
STEP = timedelta(minutes=2)


class Clock:
    """The real time as the sources see it; every provider response advances it."""

    def __init__(self, monkeypatch, start: datetime) -> None:
        self.time = start
        clock = self

        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.time

        monkeypatch.setattr(info_sources, "datetime", Now)

    def respond(self, value):
        self.time += STEP
        return value


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_FRED_API_KEY", "test-key")
    monkeypatch.setenv("QUANT_ALPHA_VANTAGE_API_KEY", "test-key")
    get_settings.cache_clear()
    yield get_settings()
    get_settings.cache_clear()


def use_transport(monkeypatch, builder: str, transport) -> None:
    real = getattr(factory, builder)
    monkeypatch.setattr(info_sources, builder, lambda s, c: real(s, c, transport=transport))


def paged_fred(monkeypatch, transport) -> None:
    """The configured page limit is large; two rows per page matches the fixtures."""
    monkeypatch.setattr(
        info_sources,
        "build_fred_adapter",
        lambda s, c: factory.build_fred_adapter(
            s, c.model_copy(update={"page_limit": 2}), transport=transport
        ),
    )


def query(settings, method: str, cutoff: datetime, **kwargs):
    repository = ParquetRepository(settings.resolved_data_dir)
    path = settings.resolved_data_dir / "db" / "test.duckdb"
    with DuckDBAnalytics(path, repository.daily_prices_root) as db:
        db.refresh_macro_views()
        return getattr(db, method)(cutoff_utc=cutoff, **kwargs)


def times(table, column="fetched_at_utc") -> set[datetime]:
    return set(table.column(column).to_pylist())


def test_cftc_pages_are_stamped_on_arrival(settings, monkeypatch) -> None:
    rows = json.loads((FIXTURES / "cftc_cot" / "tff_page.json").read_text())
    # 23:59 in New York on 12-14: the 12-15 report is only "released" once it has arrived
    start = datetime(2026, 12, 15, 4, 59, tzinfo=UTC)
    clock = Clock(monkeypatch, start)

    def transport(url, params, timeout):
        offset, limit = int(params["$offset"]), int(params["$limit"])
        return clock.respond(rows[offset : offset + limit])

    monkeypatch.setattr(
        info_sources,
        "build_cftc_cot_adapter",
        lambda s, c: CftcCotAdapter(page_limit=3, transport=transport),
    )
    result = info_sources.cftc_cot(settings)
    assert (result["status"], result["pages"], result["skipped_future"]) == ("SUCCESS", 2, 0)
    stored = ParquetRepository(settings.resolved_data_dir).read_survey_observations()
    assert times(stored) == {start + STEP, start + 2 * STEP}
    assert times(stored, "available_at_utc") == times(stored)
    assert query(settings, "query_survey_observations", start + STEP / 2).empty
    assert not query(settings, "query_survey_observations", start + STEP).empty


def test_earnings_calendar_is_stamped_on_arrival(settings, monkeypatch) -> None:
    text = (FIXTURES / "earnings_calendar" / "horizon_3month.csv").read_text()
    start = datetime(2026, 12, 18, 12, tzinfo=UTC)
    clock = Clock(monkeypatch, start)
    use_transport(monkeypatch, "build_earnings_calendar_adapter", lambda *a: clock.respond(text))
    monkeypatch.setattr(info_sources, "_earnings_calendar_symbols", lambda s: ("NVDA",))
    assert info_sources.earnings_calendar(settings)["status"] == "SUCCESS"
    assert query(settings, "query_earnings_calendar_upcoming", start + STEP / 2).empty
    seen = query(settings, "query_earnings_calendar_upcoming", start + STEP)
    assert set(seen["available_at_utc"]) == {start + STEP}


def test_fred_release_dates_are_stamped_after_the_last_page(settings, monkeypatch) -> None:
    pages = FakeTransport({0: "release_dates_page1.json", 2: "release_dates_page2.json"})
    start = datetime(2026, 12, 1, tzinfo=UTC)
    clock = Clock(monkeypatch, start)
    monkeypatch.setattr(info_sources, "release_configs", lambda s: release_configs(s)[:1])
    paged_fred(monkeypatch, lambda *a: clock.respond(pages(*a)))
    assert info_sources.fred_release_dates(settings)["status"] == "SUCCESS"
    arrived = start + 2 * STEP
    assert query(settings, "query_macro_release_dates", arrived - STEP / 2).empty
    seen = query(settings, "query_macro_release_dates", arrived)
    assert set(seen["available_at_utc"]) == {arrived}


def test_fred_observations_record_the_arrival_time(settings, monkeypatch) -> None:
    pages = FakeTransport()
    # the first vintage is released 2015-02-01 13:30Z, between start and arrival
    start = datetime(2015, 2, 1, 13, 27, tzinfo=UTC)
    clock = Clock(monkeypatch, start)
    paged_fred(monkeypatch, lambda *a: clock.respond(pages(*a)))
    assert info_sources.fred_observations(settings, series="CPIAUCSL")["status"] == "SUCCESS"
    stored = ParquetRepository(settings.resolved_data_dir).read_macro_observations()
    assert times(stored) == {start + 2 * STEP}
    assert times(stored, "available_at_utc") == {datetime(2015, 2, 1, 13, 30, tzinfo=UTC)}


def test_federal_register_pages_record_the_arrival_time(settings, monkeypatch) -> None:
    first, second = (
        json.loads((FIXTURES / "federal_register" / name).read_text())
        for name in ("page1.json", "page2.json")
    )
    # the 12-15 issue is public at 11:00Z, between start and the first arrival
    start = datetime(2026, 12, 15, 10, 59, tzinfo=UTC)
    clock = Clock(monkeypatch, start)
    use_transport(
        monkeypatch,
        "build_federal_register_adapter",
        lambda url, params, timeout: clock.respond(second if "page_cursor" in url else first),
    )
    assert info_sources.federal_register(settings)["status"] == "SUCCESS"
    stored = ParquetRepository(settings.resolved_data_dir).read_federal_register_documents()
    assert stored.num_rows > 0
    assert min(times(stored)) == start + STEP  # first page of the first query
    assert times(stored, "available_at_utc") == {datetime(2026, 12, 15, 11, tzinfo=UTC)}


def options_sources(monkeypatch, clock: Clock, failing=()) -> list[str]:
    fetched: list[str] = []

    class Ticker(FakeTicker):
        def option_chain(self, expiry):
            return clock.respond(super().option_chain(expiry))

    def factory_(symbol, session):
        fetched.append(symbol)
        return Ticker(symbol, session, fail="2027-02-05" if symbol in failing else None)

    monkeypatch.setattr(info_sources, "build_options_adapter", lambda s, c: make_adapter(factory_))
    monkeypatch.setattr(info_sources, "_options_symbols", lambda s: ("NVDA", "MU"))
    return fetched


def test_options_symbols_are_stamped_after_their_last_chain(settings, monkeypatch) -> None:
    clock = Clock(monkeypatch, FETCH)
    options_sources(monkeypatch, clock)
    assert info_sources.options_snapshot(settings)["status"] == "SUCCESS"
    repository = ParquetRepository(settings.resolved_data_dir)
    quotes = repository.read_option_quotes().to_pylist()
    runs = {r["symbol"]: r for r in repository.read_option_fetch_runs().to_pylist()}
    arrived = {"NVDA": FETCH + STEP, "MU": FETCH + 2 * STEP}
    for symbol, at in arrived.items():
        rows = [q for q in quotes if q["symbol"] == symbol]
        assert {q["fetched_at_utc"] for q in rows} == {at}
        assert {q["available_at_utc"] for q in rows} == {at}
        assert runs[symbol]["fetched_at_utc"] == runs[symbol]["available_at_utc"] == at
        assert runs[symbol]["quote_session"] == SESSION
    assert query(settings, "query_option_quotes", FETCH + STEP / 2).empty
    assert set(query(settings, "query_option_quotes", FETCH + STEP)["symbol"]) == {"NVDA"}


def test_failed_option_marker_is_stamped_when_the_failure_is_recorded(
    settings, monkeypatch
) -> None:
    clock = Clock(monkeypatch, FETCH)

    def broken(symbol, session):
        clock.respond(None)
        raise RuntimeError("boom")

    monkeypatch.setattr(info_sources, "build_options_adapter", lambda s, c: make_adapter(broken))
    assert info_sources.options_snapshot(settings, symbols=("NVDA",))["status"] == "FAILED"
    (marker,) = ParquetRepository(settings.resolved_data_dir).read_option_fetch_runs().to_pylist()
    assert marker["fetched_at_utc"] == marker["available_at_utc"] == FETCH + STEP


def test_options_retry_skips_stored_symbol_when_arrival_is_later(settings, monkeypatch) -> None:
    clock = Clock(monkeypatch, FETCH)
    fetched = options_sources(monkeypatch, clock)
    info_sources.options_snapshot(settings, symbols=("NVDA",))
    registry = PipelineRegistry(settings.resolved_data_dir / "db" / "operations.sqlite")
    registry.begin_step(registry.start(f"info|{SESSION}")["run_id"], "options_snapshot")
    registry.close()
    fetched.clear()
    steps = tuple(s for s in STEPS if s.name == "options_snapshot")
    result = run_info_phase(settings, session=SESSION, clock=lambda: clock.time, steps=steps)
    assert (result["status"], fetched) == ("SUCCESS", ["MU"])

def test_squeezemetrics_is_stamped_on_arrival(settings, monkeypatch) -> None:
    body = (FIXTURES / "squeezemetrics" / "dix.csv").read_bytes()
    start = datetime(2027, 1, 4, 23, 30, tzinfo=UTC)
    clock = Clock(monkeypatch, start)
    use_transport(
        monkeypatch,
        "build_squeezemetrics_adapter",
        lambda url, timeout: clock.respond((body, len(body))),
    )
    result = info_sources.squeezemetrics(settings, session=date(2027, 1, 4))
    assert result["status"] == "SUCCESS", result
    stored = ParquetRepository(settings.resolved_data_dir).read_survey_observations()
    assert times(stored) == times(stored, "available_at_utc") == {start + STEP}
    assert query(settings, "query_survey_observations", start + STEP / 2).empty
    assert not query(settings, "query_survey_observations", start + STEP).empty
