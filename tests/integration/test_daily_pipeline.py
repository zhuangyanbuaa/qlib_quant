import json
import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml
from test_price_decision_cutoff import seed_smoke_prices
from test_price_update_service import FakeProvider
from test_price_update_service import service as price_update_service

from quant_system.domain.models import DailyPrice
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.operations.pipeline import run_daily_pipeline
from quant_system.operations.registry import PipelineBusy, pipeline_lock
from quant_system.settings import Settings
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry


def context(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    seed_smoke_prices(ParquetRepository(settings.resolved_data_dir))
    payload = yaml.safe_load(Path("configs/universe/ai_watchlist.yaml").read_text())
    payload["selection_policy"].update(minimum_size=1, maximum_size=1)
    payload["symbols"] = [
        payload["symbols"][0]
        | {"symbol": "AAPL", "start_date": "2025-03-03", "benchmark_etf": "QQQ"}
    ]
    path = tmp_path / "universe.yaml"
    path.write_text(yaml.safe_dump(payload))
    return settings, dict(
        signal_session=date(2026, 6, 30),
        universe_paths=(path,),
        now_utc=datetime(2026, 7, 1, 12, tzinfo=UTC),
        context_price_service=Service(),
    )


class Service:
    def __init__(self, status="SUCCESS", crash=False):
        self.calls = []
        self.status = status
        self.crash = crash

    def run(self, *args, **kwargs):
        self.calls.append(kwargs.get("run_id"))
        if self.crash:
            raise SystemExit("simulated process crash")
        return SimpleNamespace(
            to_dict=lambda: {"status": self.status, "blocked_reasons": ["fixture_block"]}
        ), Path("fixture-report.json")


def test_live_pipeline_caches_run_and_records_stages(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service("DEGRADED")
    first = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert first["status"] == "DEGRADED"
    assert set(first["stages"]) == {
        "readiness",
        "prices",
        "context_prices",
        "watchlist_prices",
        "holding_prices",
        "market_context_acquisition",
        "market_context",
        "news",
        "quality",
        "portfolio_risk",
        "report",
    }
    assert Path(first["report_path"]).exists()
    assert (
        json.loads(Path(first["report_path"]).read_text())["metadata"]["news_cutoff_utc"]
        == "2026-07-01T12:00:00+00:00"
    )
    second = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert second["reused"] is True
    assert first["run_id"] == second["run_id"]
    assert len(prices.calls) == len(news.calls) == 1


def test_crash_resume_skips_successful_price_stage_and_uses_new_attempt_id(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service(crash=True)
    with pytest.raises(SystemExit):
        run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    news.crash = False
    recovered = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert recovered["status"] == "DEGRADED"
    assert len(prices.calls) == 1
    assert len(news.calls) == 2 and news.calls[0] != news.calls[1]
    assert recovered["stages"]["news"]["attempts"] == 2


def test_price_failure_stops_news_and_report(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service("BLOCKED"), Service()
    result = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert result["status"] == "BLOCKED"
    assert not news.calls
    assert "report" not in result["stages"]
    root = settings.resolved_data_dir / "reports/daily"
    assert not list(root.glob("*/*/premarket.json"))
    assert "暂停入场建议" in (root / "latest.md").read_text()


def test_replay_skips_providers_and_process_lock_excludes_second_runner(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service()
    with pipeline_lock(settings.resolved_data_dir):
        with pytest.raises(PipelineBusy), pipeline_lock(settings.resolved_data_dir):
            pass
        assert run_daily_pipeline(settings, mode="replay", **kwargs)["blocked_reasons"] == [
            "pipeline_already_running"
        ]
    replay = run_daily_pipeline(
        settings, mode="replay", price_service=prices, news_service=news, **kwargs
    )
    assert replay["status"] == "DEGRADED"
    assert not prices.calls and not news.calls
    assert replay["stages"]["prices"]["result"]["status"] == "SKIPPED"


def test_missing_component_artifact_rebuilds_report_without_repeating_acquisition(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service("DEGRADED")
    first = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    report = json.loads(Path(first["report_path"]).read_text())
    Path(report["components"]["premarket"]["artifacts"]["json"]).unlink()
    recovered = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert recovered["reused"] is False
    assert recovered["report_path"] != first["report_path"]
    assert len(prices.calls) == len(news.calls) == 1
    assert recovered["stages"]["report"]["attempts"] == 2


def test_live_request_rejects_old_refresh_window_before_provider_calls(tmp_path):
    settings, kwargs = context(tmp_path)
    prices = Service()
    with pytest.raises(ValueError, match="current UTC half-hour"):
        run_daily_pipeline(
            settings,
            price_service=prices,
            refresh_window=kwargs["now_utc"] - timedelta(hours=1),
            **kwargs,
        )
    assert not prices.calls


def test_new_raw_fact_invalidates_report_cache_without_repeating_acquisition(tmp_path):
    from uuid import uuid4

    from quant_system.domain.coverage import NewsCoverageObservation

    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service("DEGRADED")
    first = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    now = kwargs["now_utc"]
    fact = NewsCoverageObservation(
        coverage_id=str(uuid4()),
        symbol="AAPL",
        channel="news",
        result="EMPTY",
        rows_returned=0,
        window_start_utc=now - timedelta(hours=72),
        window_end_utc=now,
        source="fixture",
        source_version="1",
        fetched_at_utc=now,
        available_at_utc=now,
        ingestion_run_id=uuid4(),
    )
    ParquetRepository(settings.resolved_data_dir).write_news_coverage(
        (fact,), run_id=fact.ingestion_run_id
    )
    refreshed = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert refreshed["reused"] is False
    assert refreshed["report_path"] != first["report_path"]
    assert len(prices.calls) == len(news.calls) == 1


def test_daily_model_policy_changes_cache_and_is_visible_in_report(tmp_path):
    from quant_system.models.activation import DailyRankingPolicy

    settings, kwargs = context(tmp_path)
    first = run_daily_pipeline(settings, mode="replay", **kwargs)
    second = run_daily_pipeline(
        settings, mode="replay", ranking_policy=DailyRankingPolicy(mode="validated"), **kwargs
    )
    assert first["run_id"] != second["run_id"] and not second["reused"]
    assert second["model_activation"]["status"] == "AWAITING_VALIDATION_REVIEW"
    report = json.loads(Path(second["report_path"]).read_text())
    assert report["model_activation"] == second["model_activation"]
    assert report["summary"]["execution_eligible_candidate_count"] == 0


def test_digest_config_is_in_cache_identity_and_json_accounts_for_every_symbol(tmp_path):
    settings, kwargs = context(tmp_path)
    payload = yaml.safe_load(Path("configs/reports/daily_digest.yaml").read_text())
    config_path = tmp_path / "digest.yaml"
    config_path.write_text(yaml.safe_dump(payload))
    first = run_daily_pipeline(settings, mode="replay", digest_config_path=config_path, **kwargs)
    assert first["status"] == "DEGRADED"
    report = json.loads(Path(first["report_path"]).read_text())
    assert [row["symbol"] for row in report["digest"]["coverage"]] == ["AAPL"]
    assert report["digest"]["schema_version"] == "2"
    assert Path(report["artifacts"]["digest_markdown"]).exists()
    assert report["digest"]["entry_candidates"] == []
    payload["score_version"] = "technical-repair-v2-fixture"
    config_path.write_text(yaml.safe_dump(payload))
    second = run_daily_pipeline(settings, mode="replay", digest_config_path=config_path, **kwargs)
    assert second["run_id"] != first["run_id"]


def test_context_proxy_failure_does_not_block_canonical_price_scan(tmp_path):
    settings, kwargs = context(tmp_path)
    kwargs["context_price_service"] = Service("BLOCKED")
    result = run_daily_pipeline(
        settings,
        price_service=Service(),
        news_service=Service(),
        **kwargs,
    )
    assert result["status"] == "DEGRADED" and Path(result["report_path"]).exists()
    assert result["stages"]["context_prices"]["result"]["status"] == "DEGRADED"


def test_market_context_fixture_to_pipeline_json_and_replay_is_causal(tmp_path):
    settings, kwargs = context(tmp_path)
    source_path = tmp_path / "market.yaml"
    source_path.write_text("provider: cnn\n")
    fixture = json.loads(Path("tests/fixtures/market_context/cnn_contract.json").read_text())
    calls = []

    def transport(timeout):
        calls.append(timeout)
        return fixture

    live = run_daily_pipeline(
        settings,
        price_service=Service(),
        manual_news=True,
        market_context_config_path=source_path,
        market_context_transport=transport,
        **kwargs,
    )
    assert live["status"] == "DEGRADED"
    assert live["digest"]["market"]["cnn_fear_greed"]["value"] == 42.5
    report = json.loads(Path(live["report_path"]).read_text())
    assert report["digest"] == live["digest"]
    assert (
        report["digest"]["metadata"]["market_context_cutoff_utc"] == kwargs["now_utc"].isoformat()
    )
    replay = run_daily_pipeline(
        settings,
        mode="replay",
        manual_news=True,
        market_context_config_path=source_path,
        market_context_transport=transport,
        **kwargs,
    )
    assert replay["digest"]["market"]["cnn_fear_greed"]["value"] is None
    assert len(calls) == 1
    # Source policy changes cannot reuse the previous request/report identity.
    source_path.write_text("provider: none\n")
    changed = run_daily_pipeline(
        settings,
        mode="replay",
        manual_news=True,
        market_context_config_path=source_path,
        **kwargs,
    )
    assert changed["run_id"] != replay["run_id"]


def test_more_than_twenty_watchlist_members_reach_canonical_scan_and_digest(tmp_path):
    from uuid import uuid4

    import pyarrow as pa
    import pyarrow.compute as pc

    settings, kwargs = context(tmp_path)
    repo = ParquetRepository(settings.resolved_data_dir)
    path = kwargs["universe_paths"][0]
    payload = yaml.safe_load(path.read_text())
    member = payload["symbols"][0]
    symbols = [f"TEST{i:02}" for i in range(25)]
    payload["selection_policy"].update(minimum_size=25, maximum_size=25)
    payload["symbols"] = [member | {"symbol": symbol} for symbol in symbols]
    path.write_text(yaml.safe_dump(payload))
    history = repo.read_daily_prices()
    history = history.filter(pc.equal(history["symbol"], "AAPL"))
    run_id = uuid4()
    for symbol in symbols:
        rows = history.set_column(
            history.schema.get_field_index("symbol"),
            "symbol",
            pa.array([symbol] * history.num_rows),
        )
        rows = rows.set_column(
            rows.schema.get_field_index("ingestion_run_id"),
            "ingestion_run_id",
            pa.array([str(run_id)] * history.num_rows),
        )
        repo.write_daily_price_table(rows, run_id=run_id, batch_id=symbol)
    result = run_daily_pipeline(settings, mode="replay", manual_news=True, **kwargs)
    assert result["status"] == "DEGRADED", result
    assert {row["symbol"] for row in result["digest"]["stocks"]} == set(symbols)
    assert all(row["status"] == "IN_SCOPE" for row in result["digest"]["coverage"])
    report = json.loads(Path(result["report_path"]).read_text())
    premarket = json.loads(Path(report["components"]["premarket"]["artifacts"]["json"]).read_text())
    assert premarket["metadata"]["symbol_count"] >= 25


def test_production_price_batches_share_rate_guard_but_not_failure_denominator(
    tmp_path, monkeypatch
):
    settings, kwargs = context(tmp_path)
    kwargs.pop("context_price_service")
    instances = []
    observed_guards = []

    class GuardedService(Service):
        def __init__(self, config):
            super().__init__()
            self.config = config
            self.guard = object()

        def run(self, symbols, **options):
            observed_guards.append(self.guard)
            self.requested = symbols
            return super().run(symbols, **options)

    def factory(settings, config, repo):
        service = GuardedService(config)
        instances.append(service)
        return service

    monkeypatch.setattr("quant_system.operations.pipeline.build_price_service", factory)
    result = run_daily_pipeline(settings, manual_news=True, **kwargs)
    assert result["status"] == "DEGRADED"
    assert len(instances) == 4  # prices, context proxies, watchlist, holdings
    assert instances[0].config.core_symbols == ("SPY", "QQQ")
    assert instances[1].config.core_symbols == ()
    assert observed_guards[0] is observed_guards[1]
    assert "^VIX" not in instances[0].requested and "^VIX" in instances[1].requested


def test_context_stage_requests_proxies_and_watchlist_symbols_without_core(tmp_path, monkeypatch):
    settings, kwargs = context(tmp_path)
    kwargs.pop("context_price_service")
    instances = []

    class Recording(Service):
        def __init__(self, config):
            super().__init__()
            self.config = config
            self.guard = object()

        def run(self, symbols, **options):
            self.requested = symbols
            return super().run(symbols, **options)

    def factory(settings, config, repo):
        instances.append(Recording(config))
        return instances[-1]

    monkeypatch.setattr("quant_system.operations.pipeline.build_price_service", factory)
    run_daily_pipeline(settings, manual_news=True, **kwargs)
    assert instances[1].config.core_symbols == ()
    assert {"SOXL", "SOXS", "^VIX3M", "HYG"} <= set(instances[1].requested)
    assert not {"0700.HK", "BRK-B", "^TNX"} & set(instances[1].requested)
    requested = set(instances[2].requested)  # the separate watchlist stage
    assert instances[2].config.core_symbols == ()
    assert {"0700.HK", "BRK-B", "^TNX"} <= requested
    assert not {"SOXL", "SOXS", "^VIX3M", "HYG"} & requested
    assert not {"USDJPY", "BTC", "XAUUSD", "CLMAIN", "USDINDEX", "AAPL"} & requested
    assert not any(s.startswith("LIST") for s in requested)


class Raising(Service):
    def run(self, *args, **kwargs):
        raise RuntimeError("yahoo down")


class SplitServices(Service):
    """Context stage and watchlist stage share one injected service; tell them apart."""

    def __init__(self, context_status="SUCCESS", watchlist_status="SUCCESS", crash_watchlist=False):
        super().__init__()
        self.statuses = (context_status, watchlist_status)
        self.crash_watchlist = crash_watchlist

    def run(self, symbols, **kwargs):
        watchlist = "0700.HK" in symbols
        if watchlist and self.crash_watchlist:
            raise RuntimeError("yahoo down")
        self.status = self.statuses[watchlist]
        return super().run(symbols, **kwargs)


def completed_builder(**kwargs):
    from quant_system.decision.workbench import run_daily_workbench_workflow

    report, artifacts = run_daily_workbench_workflow(**kwargs)
    return report | {"status": "COMPLETED"}, artifacts


@pytest.fixture
def healthy_context(monkeypatch):
    """Make every non-price stage healthy so the run status isolates the price stages."""
    from quant_system.operations import pipeline

    monkeypatch.setattr(pipeline, "collect_market_context", lambda *a, **k: {"status": "SUCCESS"})
    monkeypatch.setattr(pipeline, "select_market_context", lambda *a, **k: {})


def live_status(tmp_path, service):
    settings, kwargs = context(tmp_path)
    kwargs["context_price_service"] = service
    manual = dict(price_service=Service(), news_service=Service(), manual_news=True)
    return run_daily_pipeline(settings, report_builder=completed_builder, **manual, **kwargs)


def watchlist_fetch_status(result):
    path = Path(result["report_path"]).parent / "watchlist.json"
    return json.loads(path.read_text())["metadata"]["watchlist_prices_status"]


@pytest.mark.parametrize("crash", [False, True])
def test_watchlist_stage_failure_leaves_run_status_unchanged(tmp_path, crash, healthy_context):
    baseline = live_status(tmp_path / "base", SplitServices())
    assert baseline["status"] != "DEGRADED"
    for status in ("DEGRADED", "BLOCKED", "UNAVAILABLE"):
        result = live_status(
            tmp_path / f"{status}{crash}",
            SplitServices(watchlist_status=status, crash_watchlist=crash),
        )
        assert result["status"] == baseline["status"]
        assert Path(result["report_path"]).exists()
        assert result["watchlist_report"] == "ok"
        assert watchlist_fetch_status(result) == (
            result["stages"]["watchlist_prices"]["result"]["status"]
        )
    assert watchlist_fetch_status(baseline) == "SUCCESS"
    assert result["stages"]["watchlist_prices"]["result"]["status"] in {
        "BLOCKED",
        "DEGRADED",
        "SUCCESS",
        "UNAVAILABLE",
    }
    if crash:
        assert result["stages"]["watchlist_prices"]["result"]["status"] == "UNAVAILABLE"


def test_context_stage_failure_still_degrades_run(tmp_path, healthy_context):
    assert live_status(tmp_path / "base", SplitServices())["status"] != "DEGRADED"
    for index, service in enumerate((SplitServices(context_status="BLOCKED"), Raising())):
        result = live_status(tmp_path / f"c{index}", service)
        assert result["status"] == "DEGRADED"
    assert result["stages"]["context_prices"]["result"]["status"] == "UNAVAILABLE"


def test_unreadable_watchlist_config_does_not_crash_pipeline(tmp_path):
    settings, kwargs = context(tmp_path)
    bad = tmp_path / "bad.yaml"
    bad.write_text("not: [a valid watchlist")
    result = run_daily_pipeline(settings, mode="replay", futu_watchlist_path=bad, **kwargs)
    assert Path(result["report_path"]).exists()
    assert result["watchlist_report"] == "skipped"
    assert not (Path(result["report_path"]).parent / "watchlist.json").exists()


def test_watchlist_and_digest_files_are_in_cache_identity(tmp_path):
    settings, kwargs = context(tmp_path)
    futu = tmp_path / "futu.yaml"
    futu.write_text(Path("configs/universe/futu_watchlist.yaml").read_text(encoding="utf-8"))
    digest = tmp_path / "digest.yaml"
    digest.write_text(Path("configs/reports/daily_digest.yaml").read_text(encoding="utf-8"))
    options = dict(mode="replay", futu_watchlist_path=futu, digest_config_path=digest, **kwargs)
    first = run_daily_pipeline(settings, **options)
    assert run_daily_pipeline(settings, **options)["run_id"] == first["run_id"]
    for path in (futu, digest):
        path.write_text(path.read_text(encoding="utf-8") + "# edited\n")  # bytes only, same model
        changed = run_daily_pipeline(settings, **options)
        assert changed["run_id"] != first["run_id"]
        first = changed


def test_pipeline_writes_watchlist_json_and_survives_its_failure(tmp_path, monkeypatch):
    settings, kwargs = context(tmp_path)
    result = run_daily_pipeline(settings, mode="replay", **kwargs)
    written = Path(result["report_path"]).parent / "watchlist.json"
    assert written.exists()
    report = json.loads(written.read_text())
    assert report["metadata"]["as_of_session"] == "2026-06-30"
    assert result["watchlist_report"] == "ok"
    ok_rows = [r for r in report["rows"] if r["data_status"] == "ok"]
    assert {"AAPL", "SPY", "QQQ"} <= {r["futu_code"] for r in ok_rows}
    spy = next(r for r in ok_rows if r["futu_code"] == "SPY")
    assert spy["close"] and spy["ma200_state"] and spy["dist_high_252_pct"] is not None

    def boom(**_):
        raise RuntimeError("watchlist broke")

    monkeypatch.setattr("quant_system.operations.pipeline.run_watchlist_workflow", boom)
    other, other_kwargs = context(tmp_path / "second")
    failed = run_daily_pipeline(other, mode="replay", **other_kwargs)
    assert failed["status"] == result["status"] and Path(failed["report_path"]).exists()
    assert failed["watchlist_report"] == "failed"
    assert not (Path(failed["report_path"]).parent / "watchlist.json").exists()


def test_stored_summary_has_no_stages_but_report_and_reuse_do(tmp_path):
    settings, kwargs = context(tmp_path)
    prices, news = Service(), Service("DEGRADED")
    first = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    with sqlite3.connect(settings.resolved_data_dir / "db/operations.sqlite") as db:
        (stored,) = db.execute("SELECT summary_json FROM pipeline_runs").fetchone()
    assert "stages" not in json.loads(stored)
    assert "stages" in json.loads(Path(first["pipeline_report_path"]).read_text())
    second = run_daily_pipeline(settings, price_service=prices, news_service=news, **kwargs)
    assert second["reused"] is True
    assert second["stages"] == first["stages"]


@pytest.mark.parametrize("broken", [False, True])
def test_pipeline_backs_up_the_journal_and_survives_backup_failure(tmp_path, monkeypatch, broken):
    settings, kwargs = context(tmp_path)
    with OperationsRegistry(settings.resolved_data_dir / "db/operations.sqlite") as store:
        store.record_manual_decision(symbol="AAPL", decision_session="2026-06-30", action="WATCH")
    if broken:

        def fail(*_args, **_kwargs):
            raise OSError("disk full")

        monkeypatch.setattr("quant_system.operations.pipeline.backup_journal", fail)
    result = run_daily_pipeline(settings, mode="replay", **kwargs)
    assert result["status"] == "DEGRADED"
    backup = settings.resolved_data_dir / "backups/journal-2026-07-01.sqlite"
    assert backup.exists() is not broken


@pytest.mark.parametrize("journal_broken", [False, True])
def test_holding_stage_fetches_holdings_and_never_degrades_run(
    tmp_path, healthy_context, monkeypatch, journal_broken
):
    class Holdings(Service):
        requested = ()

        def run(self, symbols, **kwargs):
            self.status = "SUCCESS"
            if "SGOV" in symbols:
                self.requested, self.status = symbols, "BLOCKED"  # e.g. one symbol failing
            return super().run(symbols, **kwargs)

    with OperationsRegistry(tmp_path / "data/db/operations.sqlite") as registry:
        registry.record_manual_fill(
            symbol="ZZZZ",
            side="BUY",
            quantity=1,
            price=10.0,
            fill_time_utc=datetime(2026, 6, 29, 15, tzinfo=UTC),
        )
    if journal_broken:

        def unreadable(fills):
            raise ValueError("oversold")

        monkeypatch.setattr(
            "quant_system.operations.pipeline.reconstruct_open_positions", unreadable
        )
    service = Holdings()
    result = live_status(tmp_path, service)
    stage = result["stages"]["holding_prices"]["result"]
    assert result["status"] != "DEGRADED"
    assert stage["status"] == "BLOCKED"
    assert {"SGOV", "BIL", "TQQQ", "MUU"} <= set(service.requested)
    assert not {"QQQ", "SPY", "SOXL", "AAPL"} & set(service.requested)  # earlier stages
    assert len(service.requested) == len(set(service.requested))
    assert ("ZZZZ" in service.requested) is not journal_broken
    assert ("journal_error_type" in stage) is journal_broken


@pytest.mark.parametrize("cash", [None, 54321.0])
def test_portfolio_risk_stage_never_counts_and_stores_no_amounts(
    tmp_path, monkeypatch, healthy_context, cash
):
    if cash:
        monkeypatch.setenv("QUANT_PORTFOLIO_CASH", str(cash))
        monkeypatch.setenv("QUANT_PORTFOLIO_CASH_AS_OF", "2026-06-30")
    result = live_status(tmp_path, SplitServices())
    stage = result["stages"]["portfolio_risk"]["result"]
    assert result["status"] != "DEGRADED"
    assert set(stage) <= {"status", "blocked_reasons", "artifact"}
    assert str(cash) not in json.dumps(stage)
    assert stage["status"] == ("SUCCESS" if cash else "BLOCKED"), stage
    assert Path(stage["artifact"]).name == "portfolio_risk.json"


def test_split_refresh_in_a_live_run_is_visible_to_portfolio_risk(
    tmp_path, monkeypatch, healthy_context
):
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH", "1000")
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH_AS_OF", "2026-06-30")
    settings, kwargs = context(tmp_path)
    kwargs.pop("now_utc")
    repo = ParquetRepository(settings.resolved_data_dir)
    stored = repo.read_daily_prices().to_pylist()
    bars = sorted(
        (row for row in stored if row["symbol"] == "AAPL"), key=lambda r: r["session_date_ny"]
    )
    split_session = bars[-2]["session_date_ny"]

    def halved(row):
        return {name: row[name] / 2 for name in ("open", "high", "low", "close")}

    # The split bar and everything after it are already on the new basis; history is not.
    run_id = uuid4()
    repo.write_daily_prices(
        [
            DailyPrice(
                **row
                | halved(row)
                | {
                    "split_factor": 2.0 if row["session_date_ny"] == split_session else 1.0,
                    "fetched_at_utc": row["fetched_at_utc"] + timedelta(minutes=1),
                    "ingestion_run_id": run_id,
                }
            )
            for row in bars[-2:]
        ],
        run_id=run_id,
        batch_id="split",
    )
    with OperationsRegistry(settings.resolved_data_dir / "db/operations.sqlite") as registry:
        registry.record_manual_fill(
            symbol="AAPL",
            side="BUY",
            quantity=1,
            price=91.0,
            fill_time_utc=datetime(2026, 6, 30, 15, tzinfo=UTC),
        )
    refreshed = tuple(
        ProviderBar(
            symbol="AAPL",
            session_date=row["session_date_ny"],
            volume=1_000_000,
            adjusted=True,
            **halved(row),
        )
        for row in bars
    )
    started = datetime(2026, 7, 1, 12, tzinfo=UTC)

    class Ticking(datetime):
        current = started

        @classmethod
        def now(cls, tz=None):
            cls.current += timedelta(seconds=1)
            return cls.current

    for module in ("operations.pipeline", "ingestion.prices"):
        monkeypatch.setattr(f"quant_system.{module}.datetime", Ticking)
    prices = price_update_service(
        tmp_path,
        repo,
        FakeProvider(ProviderBatchResult(bars=refreshed)),
        core_symbols=("QQQ", "SPY"),
    )

    result = run_daily_pipeline(settings, price_service=prices, manual_news=True, **kwargs)

    assert len(prices.provider.calls) == 1  # only the split refresh
    stage = result["stages"]["portfolio_risk"]["result"]
    assert stage["status"] == "SUCCESS", stage
    revisions = [
        row
        for row in repo.read_daily_prices().to_pylist()
        if "provider_revision" in row["quality_flags"]
    ]
    assert len(revisions) == len(bars) - 2
    assert all(row["available_at_utc"] > started + timedelta(seconds=1) for row in revisions)
