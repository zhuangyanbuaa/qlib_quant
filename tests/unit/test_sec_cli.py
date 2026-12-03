import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.domain.coverage import NewsCoverageObservation
from quant_system.domain.models import ReferenceCik
from quant_system.settings import get_settings
from quant_system.storage.events import EarningsEvent
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("QUANT_SEC_USER_AGENT", "test-agent real@contact.org")
    get_settings.cache_clear()
    yield ParquetRepository(tmp_path)
    get_settings.cache_clear()


def put_cik(repo, symbols):
    meta = dict(
        source="t", source_version="v", fetched_at_utc=NOW, available_at_utc=NOW,
        ingestion_run_id="00000000-0000-0000-0000-000000000001", is_stale=False,
    )
    repo.write_reference_cik(
        [ReferenceCik(symbol=s, cik=str(i + 1).zfill(10), company_name=s, **meta)
         for i, s in enumerate(symbols)],
        run_id=meta["ingestion_run_id"],
    )


def put_coverage(repo, symbol, flags, n):
    run = f"00000000-0000-0000-0000-00000000010{n}"
    repo.write_news_coverage(
        [NewsCoverageObservation(
            coverage_id=f"c:{symbol}", symbol=symbol, channel="sec",
            window_start_utc=datetime(2010, 1, 1, tzinfo=UTC), window_end_utc=NOW,
            result="SUCCESS", rows_returned=1, source="s", source_version="v",
            fetched_at_utc=NOW, available_at_utc=NOW,
            ingestion_run_id=run, is_stale=False,
            quality_flags=flags,
        )],
        run_id=run, batch_id="coverage",
    )


class FakeService:
    def __init__(self, results, used=0):
        self.results, self.calls = results, []
        self.event_guard = SimpleNamespace(budget=SimpleNamespace(used=used))

    def run(self, symbols, **kw):
        self.calls.append(symbols[0])
        ok = self.results.get(symbols[0], "SUCCESS")
        return SimpleNamespace(
            coverage_results={f"sec:{symbols[0]}": ok},
            failed_sources={} if ok == "SUCCESS" else {"sec": "RequestBudgetExceeded"},
            warnings={},
        ), None


def backfill(monkeypatch, svc, *args):
    monkeypatch.setattr("quant_system.cli.build_sec_backfill_service", lambda *a, **k: svc)
    monkeypatch.setattr("quant_system.cli.load_earnings_events", lambda *a: ())
    out = runner.invoke(app, ["data", "sec-earnings-backfill", *args])
    i = out.output.rfind('{\n  "finished"')
    return out, out.output[i:] if i >= 0 else ""


def test_cik_map_lists_unmapped_core_symbols(env, monkeypatch):
    monkeypatch.setattr(
        "quant_system.cli.fetch_cik_map",
        lambda **kw: put_cik(kw["repository"], ["AAPL"]) or 1,
    )
    out = runner.invoke(app, ["data", "sec-cik-map"])
    assert out.exit_code == 0, out.output
    data = json.loads(out.output)
    assert data["rows_written"] == 1
    assert "AAPL" not in data["unmapped_core_symbols"] and data["unmapped_core_symbols"]


def test_backfill_requires_contact(env, monkeypatch):
    monkeypatch.setenv("QUANT_SEC_USER_AGENT", "qlib_quant/0.1 contact@example.com")
    get_settings.cache_clear()
    out = runner.invoke(app, ["data", "sec-earnings-backfill"])
    assert out.exit_code == 2 and "QUANT_SEC_USER_AGENT" in out.output


def test_backfill_stops_on_budget_exhaustion(env, monkeypatch):
    put_cik(env, ["AAPL", "MSFT", "NVDA"])
    svc = FakeService({"MSFT": "FAILED"})
    out, tail = backfill(monkeypatch, svc, "--symbols", "AAPL,MSFT,NVDA")
    assert out.exit_code == 0, out.output
    result = json.loads(tail)
    assert svc.calls == ["AAPL", "MSFT"]
    assert result["finished"] == ["AAPL"] and result["remaining"] == ["MSFT", "NVDA"]
    assert result["stopped_reason"]


def test_backfill_stops_at_80_percent_cap(env, monkeypatch):
    put_cik(env, ["AAPL"])
    svc = FakeService({}, used=10_000)
    _, tail = backfill(monkeypatch, svc, "--symbols", "AAPL")
    assert svc.calls == [] and json.loads(tail)["stopped_reason"] == "backfill_call_cap_reached"


def test_backfill_resume_skips_only_flagged_history_records(env, monkeypatch):
    put_cik(env, ["AAPL", "MSFT", "NVDA"])
    put_coverage(env, "AAPL", ("history_backfill", "forms_8k_only"), 1)
    put_coverage(env, "MSFT", ("bounded_query_observation",), 2)  # daily record
    svc = FakeService({})
    backfill(monkeypatch, svc, "--symbols", "AAPL,MSFT,NVDA")
    assert svc.calls == ["MSFT", "NVDA"]


def test_backfill_reports_late_first_earnings(env, monkeypatch):
    put_cik(env, ["AAPL", "GOOGL"])
    svc = FakeService({})
    monkeypatch.setattr("quant_system.cli.build_sec_backfill_service", lambda *a, **k: svc)
    monkeypatch.setattr(
        "quant_system.cli.load_earnings_events",
        lambda repo, s: (
            EarningsEvent(date(2010, 2, 1) if s == "AAPL" else date(2015, 7, 1), NOW),
        ),
    )
    out = runner.invoke(app, ["data", "sec-earnings-backfill", "--symbols", "AAPL,GOOGL"])
    result = json.loads(out.output[out.output.rindex('{\n  "finished"'):])
    assert result["late_first_earnings_check_cik_change"] == {"GOOGL": "2015-07-01"}
