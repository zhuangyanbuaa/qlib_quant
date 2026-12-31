"""SqueezeMetrics DIX / GEX: validation, point-in-time storage and the step's status rules."""

from datetime import UTC, date, datetime, timedelta
from email.message import Message
from urllib.error import HTTPError, URLError
from uuid import uuid4

import pytest

import quant_system.ingestion.squeezemetrics as squeezemetrics
import quant_system.operations.info_sources as info_sources
from quant_system.ingestion import factory
from quant_system.ingestion.base import TransientProviderError
from quant_system.operations.info_refresh import STEPS, run_info_phase
from quant_system.settings import Settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

SESSION = date(2026, 10, 13)
EVENING = datetime(2026, 10, 13, 22, 30, tzinfo=UTC)  # 18:30 New York
OLD = [("2026-10-09", 0.40, 1.0e9), ("2026-10-12", 0.42, -2.0e9)]
NEW = [*OLD, ("2026-10-13", 0.44, 3.0e9)]


def csv(rows) -> bytes:
    lines = [f"{day},100.0,{dix},{gex}" for day, dix, gex in rows]
    return ("\n".join(["date,price,dix,gex", *lines]) + "\n").encode()


class Source:
    """Fake transport; ``body`` is bytes or an exception to raise."""

    def __init__(self, monkeypatch, body) -> None:
        self.body, self.length, self.calls = body, None, 0
        real = factory.build_squeezemetrics_adapter
        monkeypatch.setattr(
            info_sources,
            "build_squeezemetrics_adapter",
            lambda s, c: real(s, c, transport=self),
        )

    def __call__(self, url, timeout):
        self.calls += 1
        if isinstance(self.body, Exception):
            raise self.body
        return self.body, len(self.body) if self.length is None else self.length


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, data_dir=tmp_path)


def fetch(settings, now=EVENING, session=SESSION, **kwargs):
    return info_sources.squeezemetrics(settings, session=session, clock=lambda: now, **kwargs)


def stored(settings):
    return ParquetRepository(settings.resolved_data_dir).read_survey_observations().to_pylist()


def visible(settings, cutoff, series="SQZME_DIX"):
    repo = ParquetRepository(settings.resolved_data_dir)
    path = settings.resolved_data_dir / "db" / "check.duckdb"
    with DuckDBAnalytics(path, repo.daily_prices_root) as db:
        db.refresh_macro_views()
        frame = db.query_survey_observations(cutoff_utc=cutoff, series_ids=(series,))
    return dict(
        zip([str(d)[:10] for d in frame["observation_date"]], frame["value"], strict=True)
    )


def test_normal_file_is_stored_without_price(settings, monkeypatch) -> None:
    Source(monkeypatch, csv([*NEW, ("2026-10-14", 0.45, 1.0)]))
    result = fetch(settings)
    assert (result["status"], result["rows"], result["revised"]) == ("SUCCESS", 6, 0)
    assert (result["skipped_future"], result["latest_observation"]) == (1, "2026-10-13")
    rows = stored(settings)
    assert {(r["series_id"], r["units"]) for r in rows} == {
        ("SQZME_DIX", "fraction"), ("SQZME_GEX", "usd_estimate")
    }  # fmt: skip
    assert {r["source_version"] for r in rows} == {"squeezemetrics-dix-csv-v1"}
    assert 100.0 not in {r["value"] for r in rows}
    assert visible(settings, EVENING, "SQZME_GEX")["2026-10-12"] == -2.0e9


GOOD = csv(NEW)


@pytest.mark.parametrize("body,length", [
    (GOOD.replace(b"date,price,dix,gex", b"date,dix,gex,price"), None),
    (b"<html><body>error</body></html>\n", None),
    (csv([OLD[0], OLD[0]]), None),
    (csv([OLD[1], OLD[0]]), None),
    (csv([("20261009", 0.4, 1.0)]), None),
    (csv([("2026-10-09", 1.0, 1.0)]), None),
    (csv([("2026-10-09", 0.4, "nan")]), None),
    (GOOD + b"x" * squeezemetrics.MAX_BYTES + b"\n", None),
    (GOOD, len(GOOD) + 1),
    (GOOD[:-1], None),
    (csv([]), None),
])  # fmt: skip
def test_a_defective_file_is_rejected_whole(settings, monkeypatch, body, length) -> None:
    source = Source(monkeypatch, body)
    source.length = length
    result = fetch(settings)
    assert (result["status"], result["error_type"]) == ("FAILED", "ProviderError")
    assert result["requested_at_utc"] == EVENING.isoformat()
    assert stored(settings) == []


def test_latest_date_may_not_go_back(settings, monkeypatch) -> None:
    source = Source(monkeypatch, csv(NEW))
    fetch(settings)
    source.body = csv([("2026-10-09", 0.99, 1.0), OLD[1]])
    assert fetch(settings, EVENING + timedelta(hours=1))["status"] == "FAILED"
    assert len(stored(settings)) == 6


def test_only_new_and_changed_rows_are_appended(settings, monkeypatch) -> None:
    source = Source(monkeypatch, csv(NEW))
    assert fetch(settings)["rows"] == 6
    assert visible(settings, EVENING - timedelta(seconds=1)) == {}
    assert fetch(settings, EVENING + timedelta(hours=1))["rows"] == 0

    changed = EVENING + timedelta(hours=2)
    source.body = csv([("2026-10-09", 0.50, 1.0e9), *NEW[1:]])
    result = fetch(settings, changed)
    assert (result["rows"], result["revised"], len(stored(settings))) == (1, 1, 7)
    assert visible(settings, changed - timedelta(seconds=1))["2026-10-09"] == 0.40
    assert visible(settings, changed)["2026-10-09"] == 0.50

    source.body = csv(NEW)  # back to the first value: written again
    back = EVENING + timedelta(hours=3)
    assert fetch(settings, back)["rows"] == 1
    assert visible(settings, back)["2026-10-09"] == 0.40


def test_overdue_session_fails_and_the_retry_picks_it_up(settings, monkeypatch) -> None:
    source = Source(monkeypatch, csv(OLD))
    first = fetch(settings)
    assert (first["status"], first["reason"], first["rows"]) == ("FAILED", "not_published", 4)
    assert len(stored(settings)) == 4
    source.body = csv(NEW)
    second = fetch(
        settings,
        EVENING + timedelta(minutes=15),
        requested_at_utc=first["requested_at_utc"],
    )
    assert (second["status"], second["rows"], source.calls) == ("SUCCESS", 2, 2)


@pytest.mark.parametrize("now,expected", [
    (datetime(2026, 11, 27, 20, 30, tzinfo=UTC), "SUCCESS"),  # 15:30 New York
    (datetime(2026, 11, 27, 23, 30, tzinfo=UTC), "FAILED"),  # 18:30 New York
])  # fmt: skip
def test_early_close_may_miss_the_row_only_before_publication(
    settings, monkeypatch, now, expected
) -> None:
    Source(monkeypatch, csv(OLD))
    assert fetch(settings, now, session=date(2026, 11, 27))["status"] == expected


def test_normal_session_before_publication_fails(settings, monkeypatch) -> None:
    Source(monkeypatch, csv(OLD))
    result = fetch(settings, datetime(2026, 10, 13, 21, tzinfo=UTC))  # 17:00 New York
    assert (result["status"], result["reason"]) == ("FAILED", "not_published")


def test_manual_run_before_publication_leaves_the_step_to_rerun(settings, monkeypatch) -> None:
    source = Source(monkeypatch, csv(OLD))
    manual = datetime(2026, 10, 13, 20, 45, tzinfo=UTC)  # 16:45 New York
    assert phase(settings, manual)["squeezemetrics"] == "FAILED"
    source.body = csv(NEW)
    assert phase(settings, EVENING)["squeezemetrics"] == "SUCCESS"
    assert source.calls == 2 and visible(settings, EVENING)["2026-10-13"] == 0.44


@pytest.mark.parametrize("seconds,sleeps,calls", [(899, [1.0], 1), (900, [], 1), (600, [], 0)])
def test_requests_stay_fifteen_minutes_apart(settings, monkeypatch, seconds, sleeps, calls):
    source = Source(monkeypatch, csv(NEW))
    previous = (EVENING - timedelta(seconds=seconds)).isoformat()
    waited = []
    result = fetch(settings, requested_at_utc=previous, sleep=waited.append)
    assert (waited, source.calls) == (sleeps, calls)
    if not calls:
        assert (result["status"], result["reason"]) == ("FAILED", "too_soon")
        assert result["requested_at_utc"] == previous


def test_network_error_keeps_the_request_time(settings, monkeypatch) -> None:
    Source(monkeypatch, TransientProviderError("SqueezeMetrics request failed"))
    result = fetch(settings)
    assert (result["status"], result["requested_at_utc"]) == ("FAILED", EVENING.isoformat())


SQUEEZE_STEPS = tuple(s for s in STEPS if s.name in {"squeezemetrics", "sentiment_board"})


def phase(settings, now):
    return run_info_phase(
        settings, session=SESSION, clock=lambda: now, steps=SQUEEZE_STEPS
    )["steps"]


def test_rate_limit_is_skipped_and_not_asked_again(settings, monkeypatch) -> None:
    assert STEPS[0].name == "squeezemetrics"
    source = Source(monkeypatch, squeezemetrics.RateLimitedError("SqueezeMetrics HTTP 429"))
    assert phase(settings, EVENING) == {"squeezemetrics": "SKIPPED", "sentiment_board": "SUCCESS"}
    phase(settings, EVENING + timedelta(minutes=16))
    assert source.calls == 1


def test_step_retry_reads_the_stored_request_time(settings, monkeypatch) -> None:
    source = Source(monkeypatch, URLError("down"))
    assert phase(settings, EVENING) == {"squeezemetrics": "FAILED", "sentiment_board": "SUCCESS"}
    phase(settings, EVENING + timedelta(minutes=10))
    assert source.calls == 1
    source.body = csv(NEW)
    assert phase(settings, EVENING + timedelta(minutes=15))["squeezemetrics"] == "SUCCESS"


@pytest.mark.parametrize("code,error", [
    (429, squeezemetrics.RateLimitedError), (503, squeezemetrics.RateLimitedError),
    (500, TransientProviderError),
])  # fmt: skip
def test_http_errors_and_user_agent(monkeypatch, code, error) -> None:
    def urlopen(request, timeout):
        assert request.get_header("User-agent") == "market-data-client/1.0"
        raise HTTPError(request.full_url, code, "no", Message(), None)

    monkeypatch.setattr(squeezemetrics, "urlopen", urlopen)
    adapter = squeezemetrics.SqueezeMetricsAdapter()
    with pytest.raises(error):
        adapter.fetch(clock=lambda: EVENING, run_id=uuid4(), stored_latest=None)
