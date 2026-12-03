import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.cik_map import fetch_cik_map
from quant_system.ingestion.news import NewsUpdateConfig, NewsUpdateService
from quant_system.ingestion.reliability import (
    DailyCallBudget,
    ProviderGuard,
    RetryPolicy,
)
from quant_system.ingestion.sec import SecCompanyEventAdapter
from quant_system.sentiment.classifier import RuleBasedSentimentScorer
from quant_system.sentiment.mapping import AliasResolver
from quant_system.storage.events import (
    EarningsEvent,
    EarningsStatus,
    _anchors,
    _sessions,
    cik_for,
    earnings_blackout,
    earnings_blackout_series,
    load_earnings_events,
    reaction_day,
)
from quant_system.storage.parquet import ParquetRepository

FIX = Path(__file__).parents[1] / "fixtures" / "sec"
START = datetime(2010, 1, 1, tzinfo=UTC)
END = datetime(2025, 1, 1, tzinfo=UTC)


class NoLimit:
    def acquire(self):
        pass


def guard(budget=50):
    return ProviderGuard(
        budget=DailyCallBudget(budget), limiter=NoLimit(), retry=RetryPolicy(attempts=1)
    )


def transport(urls):
    def get(url, headers, timeout):
        urls.append(url)
        assert headers["User-Agent"] == "test-agent real@contact.org"
        name = url.rsplit("/", 1)[1]
        if name == "CIK0000723125.json":
            return json.loads((FIX / "mu_submissions.json").read_text())
        return json.loads((FIX / name).read_text())

    return get


def adapter(urls, forms=("8-K",)):
    return SecCompanyEventAdapter(
        cik_by_symbol={"MU": "723125"},
        user_agent="test-agent real@contact.org",
        timeout_seconds=1,
        forms=forms,
        transport=transport(urls),
    )


def test_items_parsed_and_acceptance_time_is_utc():
    urls = []
    result = adapter(urls).fetch_events(("MU",), start_utc=START, end_utc=END)
    by_acc = {e.accession_number: e for e in result.events}
    mu = by_acc["0000723125-24-000099"]
    assert mu.items == ("2.02", "7.01", "9.01")
    # "21:06Z" is 16:06 EST (after the close), so the reaction session is the next day.
    assert mu.accepted_at_utc == datetime(2024, 12, 18, 21, 6, 12, tzinfo=UTC)
    assert reaction_day(mu.accepted_at_utc) == date(2024, 12, 19)
    assert by_acc["0000723125-24-000060"].items == ("5.02",)
    assert not any(e.form_type == "10-Q" for e in result.events)
    assert result.older_pages == ("CIK0000723125-submissions-001.json",)  # 002 ends in 2009


def test_page_window_filter_and_bad_page_name():
    a = adapter([])
    with pytest.raises(ProviderError):
        a.fetch_page("MU", "../x.json", start_utc=START, end_utc=END)
    page = a.fetch_page("MU", "CIK0000723125-submissions-001.json", start_utc=START, end_utc=END)
    assert [e.accession_number for e in page.events] == ["0000723125-11-000010"]


def service(tmp_path, urls, event_budget=50):
    repo = ParquetRepository(tmp_path)
    return repo, NewsUpdateService(
        repository=repo,
        report_directory=tmp_path / "reports",
        resolver=AliasResolver(()),
        scorer=RuleBasedSentimentScorer(),
        config=NewsUpdateConfig(),
        event_provider=adapter(urls),
        event_guard=guard(event_budget),
    )


def test_history_counts_one_call_per_page_and_maps_earnings(tmp_path):
    urls = []
    repo, svc = service(tmp_path, urls)
    report, _ = svc.run(("MU",), start_utc=START, end_utc=END, include_history=True)
    assert report.sec_calls == 2 and len(urls) == 2
    rows = {r["accession_number"]: r for r in repo.read_company_events().to_pylist()}
    assert len(rows) == 4
    earnings = {a for a, r in rows.items() if r["event_type"] == "EARNINGS"}
    assert earnings == {"0000723125-24-000099", "0000723125-24-000050", "0000723125-11-000010"}
    assert rows["0000723125-24-000099"]["quality_flags"] == ["sec_item_2.02"]
    assert rows["0000723125-24-000060"]["event_type"] == "SEC_FILING"
    assert rows["0000723125-24-000060"]["quality_flags"] == []
    assert rows["0000723125-24-000099"]["source_version"] == "data.sec.gov-submissions-v2"


def test_without_history_only_recent_page_is_requested(tmp_path):
    urls = []
    _, svc = service(tmp_path, urls)
    svc.run(("MU",), start_utc=START, end_utc=END)
    assert len(urls) == 1


def test_budget_exhausted_mid_history_writes_nothing_for_symbol(tmp_path):
    urls = []
    repo, svc = service(tmp_path, urls, event_budget=1)
    report, _ = svc.run(("MU",), start_utc=START, end_utc=END, include_history=True)
    assert report.coverage_results["sec:MU"] == "FAILED"
    assert repo.read_company_events().num_rows == 0
    assert len(urls) == 1


def test_cik_map_written_with_metadata_and_brk_b_maps(tmp_path):
    repo = ParquetRepository(tmp_path)
    payload = json.loads((FIX / "company_tickers.json").read_text())
    calls = []
    count = fetch_cik_map(
        guard=guard(1),
        user_agent="test-agent real@contact.org",
        timeout_seconds=1,
        repository=repo,
        transport=lambda *a: calls.append(a) or payload,
    )
    assert count == 3 and len(calls) == 1
    assert calls[0][0] == "https://www.sec.gov/files/company_tickers.json"
    row = repo.read_reference_cik().to_pylist()[0]
    assert row["quality_flags"] == ["current_snapshot"] and row["source_version"]
    assert cik_for(repo, "BRK-B") == "0001067983"
    assert cik_for(repo, "BRK.B") == "0001067983"
    assert cik_for(repo, "ZZZZ") is None
    assert cik_for(repo, "MU", cutoff_utc=datetime(2000, 1, 1, tzinfo=UTC)) is None


# ---- reaction day and blackout -------------------------------------------------------------


def utc(*a):
    return datetime(*a, tzinfo=UTC)


@pytest.mark.parametrize(
    ("accepted", "expected"),
    [
        (utc(2024, 12, 18, 12, 0), date(2024, 12, 18)),  # 07:00 EST pre-market
        (utc(2024, 12, 18, 20, 59), date(2024, 12, 18)),  # 15:59 intraday
        (utc(2024, 12, 18, 21, 0), date(2024, 12, 19)),  # exactly 16:00 -> next session
        (utc(2024, 12, 18, 21, 6), date(2024, 12, 19)),  # after close
        (utc(2024, 12, 21, 15, 0), date(2024, 12, 23)),  # Saturday -> Monday
        (utc(2024, 7, 3, 21, 0), date(2024, 7, 5)),  # 17:00 EDT before the July 4 holiday
    ],
)
def test_reaction_day(accepted, expected):
    assert reaction_day(accepted) == expected


def at(offset_from, n):
    days, index = _sessions()
    return days[index[offset_from] + n]


E0 = date(2024, 1, 31)


def ev(day=E0, available=datetime(2024, 1, 31, 22, tzinfo=UTC)):
    return EarningsEvent(day, available)


def status(fill, events, cutoff=utc(2030, 1, 1), **kw):  # noqa: B008
    return earnings_blackout("MU", fill, cutoff, events=events, **kw).status


def test_estimated_window_boundaries():
    events = [ev()]
    start = at(E0, 63 - 3 - 5)
    assert status(at(E0, 1), events) == EarningsStatus.CLEAR
    assert status(at(start, -1), events) == EarningsStatus.CLEAR
    assert status(start, events) == EarningsStatus.BLOCKED
    assert status(at(E0, 63 + 20), events) == EarningsStatus.BLOCKED
    assert status(at(E0, 63 + 21), events) == EarningsStatus.CLEAR  # until the next cycle opens
    assert status(E0, events) == EarningsStatus.BLOCKED  # window closes on the E day itself


def test_late_report_ten_sessions_after_estimate_is_still_blocked():
    events = [ev()]
    assert status(at(E0, 63 + 10), events) == EarningsStatus.BLOCKED


def test_new_report_closes_window():
    new = at(E0, 66)
    events = [ev(), EarningsEvent(new, utc(2024, 5, 1))]
    assert status(at(new, 1), events) == EarningsStatus.CLEAR  # E_last = new
    assert status(new, events) == EarningsStatus.BLOCKED


def test_rolling_after_cap_is_still_protected():
    events = [ev()]
    start2 = at(E0, 126 - 3 - 5)
    assert status(at(start2, -1), events) == EarningsStatus.CLEAR
    assert status(start2, events) == EarningsStatus.BLOCKED
    assert status(at(E0, 126 + 20), events) == EarningsStatus.BLOCKED
    assert status(at(E0, 189 - 8), events) == EarningsStatus.BLOCKED


def test_unknown_etf_and_availability_filter():
    assert status(date(2024, 5, 1), []) == EarningsStatus.UNKNOWN
    assert status(date(2024, 5, 1), [], etf_symbols=["mu"]) == EarningsStatus.ETF_EXEMPT
    # record becomes available after the cutoff -> invisible -> unknown
    assert status(E0, [ev()], cutoff=utc(2024, 1, 31, 21)) == EarningsStatus.UNKNOWN
    assert status(E0, [ev()], cutoff=utc(2024, 1, 31, 22)) == EarningsStatus.BLOCKED
    with pytest.raises(ValueError):
        status(date(2024, 2, 3), [ev()])  # Saturday
    with pytest.raises(NotImplementedError):
        status(E0, [ev()], manual_next_earnings=date(2024, 5, 1))


def naive_status(events, session_pos, cutoff, tol=5):
    """Independent reference: walk sessions one by one, rolling the estimate forward."""
    _, index = _sessions()
    visible = sorted(index[e.reaction_day] for e in events if e.available_at_utc <= cutoff)
    anchor = None
    for p in visible:
        if p <= session_pos and (anchor is None or p - anchor > 20):
            anchor = p
    if anchor is None:
        return EarningsStatus.UNKNOWN
    est = anchor + 63
    for d in range(anchor, session_pos + 1):
        if d == anchor:
            blocked = True
        elif d > est + 20:
            est += 63
            blocked = est - 8 <= d <= est + 20
        else:
            blocked = est - 8 <= d <= est + 20
        if d == session_pos:
            return EarningsStatus.BLOCKED if blocked else EarningsStatus.CLEAR
    raise AssertionError


def test_series_matches_per_day_calls_and_naive_reference():
    days, index = _sessions()
    events = [
        EarningsEvent(at(E0, 0), utc(2024, 1, 31, 22)),
        EarningsEvent(at(E0, 10), utc(2024, 2, 14, 22)),  # extra 2.02 inside the same cycle
        EarningsEvent(at(E0, 70), utc(2024, 5, 10, 22)),
        EarningsEvent(at(E0, 200), utc(2024, 11, 20, 22)),
    ]
    sessions = days[index[E0] - 10 : index[E0] + 330]
    # cutoff: the previous session's close, as a backtest ordering on `session` would use
    closes = [days[index[d] - 1] for d in sessions]
    cutoffs = [datetime(d.year, d.month, d.day, 21, tzinfo=UTC) for d in closes]
    series = earnings_blackout_series("MU", sessions, cutoffs, events=events)
    single = [
        earnings_blackout("MU", s, c, events=events) for s, c in zip(sessions, cutoffs, strict=True)
    ]
    assert series.status == [g.status for g in single]
    assert series.executable == [g.executable for g in single]
    naive = [
        naive_status(events, index[s], c) for s, c in zip(sessions, cutoffs, strict=True)
    ]
    assert series.status == naive
    assert {EarningsStatus.UNKNOWN, EarningsStatus.BLOCKED, EarningsStatus.CLEAR} <= set(
        series.status
    )
    etf = earnings_blackout_series(
        "SPY", sessions[:2], cutoffs[:2], events=[], etf_symbols=["SPY"]
    )
    assert etf.status == [EarningsStatus.ETF_EXEMPT] * 2 and etf.executable == [True] * 2
    with pytest.raises(ValueError):
        earnings_blackout_series("MU", sessions[:2][::-1], cutoffs[:2][::-1], events=events)


def test_gate_executable_whitelist_and_tags():
    gate = lambda **kw: earnings_blackout("MU", E0, utc(2030, 1, 1), **kw)  # noqa: E731
    g = gate(events=[])
    assert (g.status, g.executable, g.tags) == (
        EarningsStatus.UNKNOWN,
        False,
        ("needs_earnings_date",),
    )
    assert gate(events=[ev()]).executable is False  # BLOCKED
    assert gate(events=[], etf_symbols=["MU"]).executable is True
    assert earnings_blackout("MU", at(E0, 1), utc(2030, 1, 1), events=[ev()]).executable is True


def test_extra_midcycle_report_does_not_shorten_coverage():
    mid = at(E0, 10)
    assert _anchors([0, 10, 25, 46]) == [0, 25, 46]
    events = [ev(), EarningsEvent(mid, utc(2024, 2, 14, 22))]
    assert status(at(E0, 63 - 3 - 5), events) == EarningsStatus.BLOCKED
    assert status(at(E0, 63 + 20), events) == EarningsStatus.BLOCKED
    assert status(at(E0, 63 + 21), events) == EarningsStatus.CLEAR


def test_early_close_afternoon_filing_is_after_hours_and_range_errors():
    # 2024-11-29 (day after Thanksgiving) closes 13:00 EST = 18:00Z
    assert reaction_day(utc(2024, 11, 29, 17, 59)) == date(2024, 11, 29)
    assert reaction_day(utc(2024, 11, 29, 18, 0)) == date(2024, 12, 2)
    assert reaction_day(utc(2024, 11, 29, 20, 0)) == date(2024, 12, 2)  # 15:00 local
    with pytest.raises(ValueError):
        reaction_day(utc(2005, 6, 1))
    with pytest.raises(ValueError):
        reaction_day(utc(2031, 6, 1))
    with pytest.raises(ValueError, match="NYSE session"):
        status(date(2031, 1, 2), [ev()])


def test_cik_map_duplicate_ticker_rejected_and_read_order_deterministic(tmp_path):
    repo = ParquetRepository(tmp_path)
    dup = {
        "0": {"cik_str": 1, "ticker": "AA", "title": "a"},
        "1": {"cik_str": 2, "ticker": "AA", "title": "b"},
    }
    with pytest.raises(ProviderError, match="duplicate"):
        fetch_cik_map(
            guard=guard(1),
            user_agent="test-agent real@contact.org",
            timeout_seconds=1,
            repository=repo,
            transport=lambda *a: dup,
        )
    assert repo.read_reference_cik().num_rows == 0


def test_fetch_page_missing_columns_and_missing_cik_raise_provider_error():
    a = SecCompanyEventAdapter(
        cik_by_symbol={"MU": "723125"},
        user_agent="test-agent real@contact.org",
        timeout_seconds=1,
        forms=("8-K",),
        transport=lambda *x: {"form": []},
    )
    with pytest.raises(ProviderError, match="lacks columns"):
        a.fetch_page("MU", "CIK0000723125-submissions-001.json", start_utc=START, end_utc=END)
    with pytest.raises(ProviderError, match="missing CIK"):
        a.fetch_page("ZZZ", "CIK0000723125-submissions-001.json", start_utc=START, end_utc=END)


def test_history_backfill_writes_only_sec_coverage_with_flags(tmp_path):
    repo, svc = service(tmp_path, [])
    svc.run(("MU",), start_utc=START, end_utc=END, include_history=True)
    rows = repo.read_news_coverage().to_pylist()
    assert [r["channel"] for r in rows] == ["sec"]
    assert {"history_backfill", "forms_8k_only"} <= set(rows[0]["quality_flags"])


def test_load_earnings_events_from_repository(tmp_path):
    urls = []
    repo, svc = service(tmp_path, urls)
    svc.run(("MU",), start_utc=START, end_utc=END, include_history=True)
    events = load_earnings_events(repo, "mu")
    assert [e.reaction_day for e in events] == [
        date(2011, 3, 30),
        date(2024, 9, 26),
        date(2024, 12, 19),
    ]
