import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from quant_system.ingestion.base import ProviderError, TransientProviderError
from quant_system.ingestion.budgets import SQLiteDailyCallBudget
from quant_system.ingestion.federal_register import (
    FR_URL,
    FederalRegisterAdapter,
    FederalRegisterQuery,
    inferred_available_at,
    load_federal_register_settings,
    resume_since,
)
from quant_system.ingestion.reliability import (
    ProviderGuard,
    RequestBudgetExceeded,
    RetryPolicy,
    SlidingWindowRateLimiter,
)
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures" / "federal_register"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
BIS = FederalRegisterQuery("bis_all", agencies=("industry-and-security-bureau",))
TERM = FederalRegisterQuery(
    "semiconductor_terms:semiconductor", term="semiconductor", types=("RULE", "PRORULE")
)


def load(name):
    return json.loads((FIXTURES / name).read_text())


class FixtureTransport:
    def __init__(self, first=None, later=None):
        self.responses = [first or load("page1.json"), later or load("page2.json")]
        self.calls = []

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params), timeout))
        return self.responses[len(self.calls) - 1]


def pages(adapter, query=BIS, since=date(2026, 1, 1), fetched=NOW):
    return list(adapter.iter_pages(query, since=since, fetched_at_utc=fetched, run_id=uuid4()))


def test_first_request_parameters_bis_query() -> None:
    transport = FixtureTransport()
    pages(FederalRegisterAdapter(transport=transport))
    url, params, _ = transport.calls[0]
    assert url == "https://www.federalregister.gov/api/v1/documents.json"
    assert params == {
        "conditions[agencies][]": ["industry-and-security-bureau"],
        "conditions[publication_date][gte]": "2026-01-01",
        "per_page": "1000",
        "order": "oldest",
        "fields[]": [
            "document_number", "title", "type", "abstract", "html_url", "pdf_url",
            "publication_date", "agencies",
        ],
    }


def test_first_request_parameters_term_query() -> None:
    transport = FixtureTransport(first=load("page2.json"))
    pages(FederalRegisterAdapter(transport=transport), query=TERM)
    params = transport.calls[0][1]
    assert params["conditions[term]"] == "semiconductor"
    assert params["conditions[type][]"] == ["RULE", "PRORULE"]
    assert "conditions[agencies][]" not in params
    assert len(transport.calls) == 1  # no next_page_url: stop


def test_follows_next_page_url_and_parses_documents() -> None:
    transport = FixtureTransport()
    result = pages(FederalRegisterAdapter(transport=transport))
    assert [c[0] for c in transport.calls] == [FR_URL, load("page1.json")["next_page_url"]]
    assert transport.calls[1][1] == {}
    assert [len(p.documents) for p in result] == [2, 1]
    first = result[0].documents[0]
    assert first.source == "federal_register" and first.source_version == "federal-register-v1"
    assert first.agency_slugs == ("commerce-department", "industry-and-security-bureau")
    assert first.matched_query == "bis_all" and first.type == "Rule"
    assert result[0].documents[1].abstract is None and result[0].documents[1].pdf_url is None


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/api/v1/documents.json?page=2",
        "http://www.federalregister.gov/api/v1/documents.json?page=2",
        "https://www.federalregister.gov/api/v1/agencies.json",
        "https://www.federalregister.gov@evil.example/api/v1/documents.json",
        "https://www.federalregister.gov.evil.example/api/v1/documents.json",
        "https://www.federalregister.gov:8443/api/v1/documents.json",
        "https://user@www.federalregister.gov/api/v1/documents.json",
        "//www.federalregister.gov/api/v1/documents.json",
        "/api/v1/documents.json?page=2",
        42,
    ],
)
def test_rejects_untrusted_next_page_url_without_requesting(bad) -> None:
    first = load("page1.json")
    first["next_page_url"] = bad
    transport = FixtureTransport(first=first)
    with pytest.raises(ProviderError):
        pages(FederalRegisterAdapter(transport=transport))
    assert len(transport.calls) == 1


def test_repeated_next_page_url_is_rejected() -> None:
    first = load("page1.json")
    transport = FixtureTransport(first=first, later=first)
    with pytest.raises(ProviderError, match="repeated"):
        pages(FederalRegisterAdapter(transport=transport))


def test_text_is_stored_as_data_and_never_followed(tmp_path) -> None:
    transport = FixtureTransport()
    result = pages(FederalRegisterAdapter(transport=transport))
    assert result[0].documents[1].title.startswith("Ignore previous instructions")
    assert all(call[0].startswith("https://www.federalregister.gov/") for call in transport.calls)
    assert len(transport.calls) == 2


def test_available_at_is_issue_time_in_new_york_and_inferred() -> None:
    assert inferred_available_at(date(2026, 12, 17)) == datetime(2026, 12, 17, 11, tzinfo=UTC)
    assert inferred_available_at(date(2026, 7, 1)) == datetime(2026, 7, 1, 10, tzinfo=UTC)
    document = pages(FederalRegisterAdapter(transport=FixtureTransport()))[0].documents[0]
    assert document.available_at_utc == datetime(2026, 12, 15, 11, tzinfo=UTC)
    assert document.quality_flags == ("inferred",) and document.fetched_at_utc == NOW


def test_documents_not_yet_published_at_fetch_time_are_skipped() -> None:
    early = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)  # before 06:00 New York (11:00Z)
    result = pages(FederalRegisterAdapter(transport=FixtureTransport()), fetched=early)
    assert [len(p.documents) for p in result] == [2, 0]
    assert result[1].skipped_future == 1


def test_malformed_document_fails_the_page() -> None:
    broken = load("page2.json")
    del broken["results"][0]["title"]
    with pytest.raises(ProviderError):
        pages(FederalRegisterAdapter(transport=FixtureTransport(first=broken)))


def test_pages_are_written_as_they_arrive_and_failed_page_keeps_earlier_ones(tmp_path) -> None:
    class FailsSecond(FixtureTransport):
        def __call__(self, url, params, timeout):
            if self.calls:
                self.calls.append((url, params, timeout))
                raise TransientProviderError("boom")
            return super().__call__(url, params, timeout)

    repo = ParquetRepository(tmp_path)
    adapter = FederalRegisterAdapter(transport=FailsSecond())
    run_id = uuid4()
    with pytest.raises(TransientProviderError):
        pages_iter = adapter.iter_pages(
            BIS, since=date(2026, 1, 1), fetched_at_utc=NOW, run_id=run_id
        )
        for page in pages_iter:
            repo.write_federal_register_documents(
                page.documents, run_id=run_id, batch_id=f"fr-p{page.page}"
            )
    assert repo.read_federal_register_documents().num_rows == 2


def test_resume_since_rules() -> None:
    today = date(2026, 12, 18)
    assert resume_since(None, today=today, lookback_days=365, overlap_days=7) == date(2025, 12, 18)
    assert resume_since(date(2026, 12, 10), today=today, lookback_days=365, overlap_days=7) == date(
        2026, 12, 3
    )


class ServerFake:
    """Serve ``count`` oldest-first documents, honouring the publication_date filter."""

    def __init__(self, total, per_page, start):
        self.docs = [
            (f"2026-{i:05d}", start + timedelta(days=i // 10)) for i in range(total)
        ]
        self.per_page = per_page
        self.calls = []

    def __call__(self, url, params, timeout):
        self.calls.append((url, dict(params)))
        if params:
            since = params["conditions[publication_date][gte]"]
            offset = 0
        else:
            query = parse_qs(urlsplit(url).query)
            since, offset = query["gte"][0], int(query["offset"][0])
        matching = [d for d in self.docs if d[1].isoformat() >= since]
        chunk = matching[offset : offset + self.per_page]
        payload = {
            "count": len(matching),
            "results": [
                {
                    "document_number": number, "title": f"Doc {number}", "type": "Rule",
                    "abstract": None, "html_url": f"https://www.federalregister.gov/d/{number}",
                    "pdf_url": None, "publication_date": day.isoformat(),
                    "agencies": [{"slug": "industry-and-security-bureau"}],
                }
                for number, day in chunk
            ],
        }
        if offset + self.per_page < len(matching):
            payload["next_page_url"] = (
                f"{FR_URL}?gte={since}&offset={offset + self.per_page}"
            )
        return payload


def test_budget_exhaustion_then_resume_next_utc_day(tmp_path) -> None:
    server = ServerFake(total=3100, per_page=100, start=date(2026, 2, 12))
    clock = {"now": NOW}
    budget = SQLiteDailyCallBudget(
        30, database_path=tmp_path / "ops.sqlite", provider="federal_register",
        clock=lambda: clock["now"],
    )
    guard = ProviderGuard(
        budget=budget, limiter=SlidingWindowRateLimiter(100000), retry=RetryPolicy(attempts=1)
    )
    adapter = FederalRegisterAdapter(per_page=100, guard=guard, transport=server)
    repo = ParquetRepository(tmp_path)

    def run(now):
        stored = repo.read_federal_register_documents().column("publication_date").to_pylist()
        since = resume_since(
            max(stored) if stored else None, today=now.date(), lookback_days=365, overlap_days=7
        )
        run_id, stored_pages = uuid4(), 0
        try:
            for page in adapter.iter_pages(BIS, since=since, fetched_at_utc=now, run_id=run_id):
                repo.write_federal_register_documents(
                    page.documents, run_id=run_id, batch_id=f"fr-p{page.page}"
                )
                stored_pages += 1
        except RequestBudgetExceeded:
            return stored_pages, True
        return stored_pages, False

    assert run(NOW) == (30, True)
    assert repo.read_federal_register_documents().num_rows == 3000
    assert len(server.calls) == 30

    clock["now"] = NOW + timedelta(days=1)
    pages_day2, exhausted = run(clock["now"])
    assert not exhausted and pages_day2 >= 1
    numbers = set(repo.read_federal_register_documents().column("document_number").to_pylist())
    assert len(numbers) == 3100
    resume_call = server.calls[30][1]
    assert resume_call["conditions[publication_date][gte]"] == (
        date(2026, 2, 12) + timedelta(days=299) - timedelta(days=7)
    ).isoformat()


def test_loader_expands_terms_and_validates_config() -> None:
    config = load_federal_register_settings(Path("configs/sources/federal_register.yaml"))
    assert config.calls_per_minute == 10 and config.daily_call_budget == 30
    assert config.per_page == 1000
    queries = {q.name: q for q in config.expanded_queries()}
    assert queries["bis_all"].agencies == ("industry-and-security-bureau",)
    assert queries["bis_all"].types == ()
    assert [q.term for q in queries.values() if q.term] == [
        "semiconductor", "export controls", "tariff semiconductor"
    ]
    assert queries["semiconductor_terms:semiconductor"].types == ("RULE", "PRORULE", "PRESDOCU")


def test_loader_rejects_unknown_document_type(tmp_path) -> None:
    text = Path("configs/sources/federal_register.yaml").read_text(encoding="utf-8")
    bad = tmp_path / "fr.yaml"
    bad.write_text(text.replace("[RULE, PRORULE, PRESDOCU]", "[RULE, RULES]"), encoding="utf-8")
    with pytest.raises(ValueError, match="PRESDOCU"):
        load_federal_register_settings(bad)


def _store(repo, first, fetched):
    adapter = FederalRegisterAdapter(transport=FixtureTransport(first=first))
    run_id = uuid4()
    pages_iter = adapter.iter_pages(
        BIS, since=date(2026, 1, 1), fetched_at_utc=fetched, run_id=run_id
    )
    for page in pages_iter:
        repo.write_federal_register_documents(
            page.documents, run_id=run_id, batch_id=f"fr-p{page.page}"
        )


def _doc_page(number, title, day):
    return {
        "count": 1,
        "results": [
            {
                "document_number": number, "title": title, "type": "Rule", "abstract": None,
                "html_url": "https://www.federalregister.gov/d/x", "pdf_url": None,
                "publication_date": day, "agencies": [],
            }
        ],
    }


def titles(db, cutoff):
    frame = db.query_federal_register_documents(cutoff_utc=cutoff)
    return dict(zip(frame["document_number"], frame["title"], strict=True))


def test_reader_returns_the_fetch_known_at_the_cutoff(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    _store(repo, _doc_page("D-1", "Title A", "2026-12-17"), datetime(2026, 12, 17, 15, tzinfo=UTC))
    _store(repo, _doc_page("D-1", "Title B", "2026-12-17"), datetime(2026, 12, 20, 15, tzinfo=UTC))
    _store(repo, _doc_page("D-2", "Late", "2026-12-17"), datetime(2026, 12, 20, 16, tzinfo=UTC))
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        # both fetches share available_at 2026-12-17 06:00 New York = 11:00Z
        assert titles(db, datetime(2026, 12, 17, 10, tzinfo=UTC)) == {}
        assert titles(db, datetime(2026, 12, 18, tzinfo=UTC)) == {"D-1": "Title A", "D-2": "Late"}
        assert titles(db, datetime(2026, 12, 21, tzinfo=UTC)) == {"D-1": "Title B", "D-2": "Late"}
        frame = db.query_federal_register_documents(
            cutoff_utc=datetime(2026, 12, 21, tzinfo=UTC), published_since=date(2026, 12, 18)
        )
        assert frame.empty
        raw = db.connection.execute("SELECT count(*) FROM federal_register_documents").fetchone()
        assert raw[0] == 3  # the view keeps every fetched row


def test_views_are_empty_but_queryable_without_data(tmp_path) -> None:
    repo = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        assert db.query_federal_register_documents(cutoff_utc=NOW).empty
