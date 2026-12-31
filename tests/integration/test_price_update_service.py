from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest

from quant_system.backtest.workflow import load_feature_history
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.domain.securities import SecurityLifecycleEvent
from quant_system.ingestion.base import (
    ProviderBar,
    ProviderBatchResult,
    TransientProviderError,
)
from quant_system.ingestion.prices import PriceUpdateConfig, PriceUpdateService
from quant_system.ingestion.reliability import (
    DailyCallBudget,
    ProviderGuard,
    RetryPolicy,
    SlidingWindowRateLimiter,
)
from quant_system.quality.reports import PipelineStatus
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

NOW = datetime(2026, 6, 30, 12, tzinfo=UTC)


class FakeProvider:
    name = "fake"
    version = "1"

    def __init__(self, result=None, error=None) -> None:
        self.result = result or ProviderBatchResult()
        self.error = error
        self.calls: list[tuple[tuple[str, ...], date, date]] = []

    def fetch_daily(self, symbols, *, start, end_exclusive):
        self.calls.append((symbols, start, end_exclusive))
        if self.error:
            raise self.error
        return self.result


def guard(maximum_calls: int = 10) -> ProviderGuard:
    return ProviderGuard(
        budget=DailyCallBudget(maximum_calls),
        limiter=SlidingWindowRateLimiter(1_000),
        retry=RetryPolicy(attempts=1),
        sleeper=lambda _seconds: None,
    )


def provider_bar(symbol: str, session: date, close: float) -> ProviderBar:
    return ProviderBar(
        symbol=symbol,
        session_date=session,
        open=100.0,
        high=max(102.0, close),
        low=99.0,
        close=close,
        volume=1_000,
        adjusted=True,
    )


def seed_price(repository: ParquetRepository, symbol: str, session: date) -> None:
    clock = NyseSessionClock()
    run_id = uuid4()
    close = clock.session_close_utc(session)
    repository.write_daily_prices(
        [
            DailyPrice(
                symbol=symbol,
                timestamp_utc=close,
                session_date_ny=session,
                open=100.0,
                high=102.0,
                low=99.0,
                close=101.0,
                volume=1_000,
                adjusted=True,
                source="seed",
                source_version="1",
                fetched_at_utc=close + timedelta(days=1),
                available_at_utc=close + timedelta(minutes=30),
                ingestion_run_id=run_id,
            )
        ],
        run_id=run_id,
        batch_id=f"seed-{symbol}",
    )


def service(
    tmp_path: Path,
    repository: ParquetRepository,
    provider: FakeProvider,
    *,
    core_symbols: tuple[str, ...],
    max_failure_fraction: float = 1,
) -> PriceUpdateService:
    return PriceUpdateService(
        provider=provider,
        guard=guard(),
        repository=repository,
        database_path=tmp_path / "db" / "analytics.duckdb",
        report_directory=tmp_path / "reports",
        config=PriceUpdateConfig(
            bootstrap_start=date(2026, 1, 1),
            core_symbols=core_symbols,
            overlap_sessions=1,
            stale_after_sessions=1,
            max_failure_fraction=max_failure_fraction,
            batch_size=10,
            max_workers=1,
        ),
    )


def test_incremental_update_uses_overlap_and_advances_latest_session(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = FakeProvider(
        ProviderBatchResult(
            bars=(
                provider_bar("AAPL", date(2026, 6, 26), 101.5),
                provider_bar("AAPL", date(2026, 6, 29), 103.0),
            )
        )
    )

    report, report_path = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("AAPL",),
    ).run(("AAPL",), now_utc=NOW)

    assert report.status is PipelineStatus.SUCCESS
    assert report.updated_symbols == ("AAPL",)
    # The 06-26 overlap row moved 0.5% (101.0 -> 101.5), within the 2% tolerance, so only
    # the new 06-29 bar is written.
    assert report.rows_written == 1
    assert report_path.exists()
    assert provider.calls == [(("AAPL",), date(2026, 6, 25), date(2026, 6, 30))]
    with DuckDBAnalytics(
        tmp_path / "db" / "analytics.duckdb",
        repository.daily_prices_root,
    ) as analytics:
        analytics.refresh_views()
        assert analytics.symbol_date_range("AAPL")[1] == date(2026, 6, 29)


def test_core_failure_blocks_without_destroying_existing_facts(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 26))
    provider = FakeProvider(error=TransientProviderError("provider unavailable"))

    report, _ = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("SPY",),
    ).run(("SPY",), now_utc=NOW)

    assert report.status is PipelineStatus.BLOCKED
    assert report.rows_written == 0
    assert report.blocked_reasons == ("core_symbol_failed:SPY",)
    with DuckDBAnalytics(
        tmp_path / "db" / "analytics.duckdb",
        repository.daily_prices_root,
    ) as analytics:
        analytics.refresh_views()
        assert analytics.symbol_date_range("SPY")[1] == date(2026, 6, 26)


def test_noncore_empty_result_is_degraded_not_blocked(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    provider = FakeProvider(ProviderBatchResult(empty_symbols=("ABC",)))

    report, _ = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("SPY",),
    ).run(("SPY", "ABC"), now_utc=NOW)

    assert report.status is PipelineStatus.DEGRADED
    assert report.empty_symbols == ("ABC",)
    assert report.blocked_reasons == ()
    assert provider.calls[0][0] == ("ABC",)


def test_up_to_date_symbols_do_not_call_provider(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 29))
    provider = FakeProvider()

    report, _ = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("AAPL",),
    ).run(("AAPL",), now_utc=NOW)

    assert report.status is PipelineStatus.SUCCESS
    assert report.up_to_date_symbols == ("AAPL",)
    assert report.provider_calls == 0
    assert provider.calls == []


def test_excessive_noncore_failures_block_the_run(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    provider = FakeProvider(ProviderBatchResult(empty_symbols=("ABC", "DEF")))

    report, _ = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("SPY",),
        max_failure_fraction=0.5,
    ).run(("ABC", "DEF"), now_utc=NOW)

    assert report.status is PipelineStatus.BLOCKED
    assert report.blocked_reasons == ("failure_fraction_exceeded:2/3",)


def test_unexpected_provider_bug_is_not_masked_as_data_failure(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    provider = FakeProvider(error=ValueError("adapter bug"))

    with pytest.raises(ValueError, match="adapter bug"):
        service(
            tmp_path,
            repository,
            provider,
            core_symbols=("SPY",),
        ).run(("SPY",), now_utc=NOW)


def lifecycle(repository, symbol, event_type, successor_symbol="", **changes):
    fact = SecurityLifecycleEvent(
        **(
            dict(
                event_id=f"{symbol}-event",
                security_id=f"local:{symbol}",
                symbol=symbol,
                event_type=event_type,
                successor_symbol=successor_symbol,
                effective_session=date(2026, 6, 29),
                source_url="https://example.com/notice",
                source="exchange",
                source_version="fixture-1",
                ingestion_run_id=uuid4(),
                fetched_at_utc=NOW,
                available_at_utc=NOW,
            )
            | changes
        )
    )
    repository.write_security_lifecycle((fact,), run_id=fact.ingestion_run_id)
    return fact


def test_update_resolves_renames_skips_mergers_and_preserves_old_prices(tmp_path):
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    seed_price(repository, "OLD", date(2026, 6, 26))
    old_files = {
        path: path.read_bytes() for path in repository.daily_prices_root.rglob("*.parquet")
    }
    lifecycle(repository, "OLD", "SYMBOL_CHANGE", "NEW")
    lifecycle(repository, "DEAD", "MERGER", "ACQUIRER")
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("NEW", date(2026, 6, 29), 101),))
    )
    report, _ = service(
        tmp_path, repository, provider, core_symbols=("SPY",), max_failure_fraction=0
    ).run(("OLD", "DEAD"), now_utc=NOW)
    assert report.status is PipelineStatus.SUCCESS
    assert provider.calls[0][0] == ("NEW",)
    assert report.resolved_symbols == {"OLD": "NEW"}
    assert report.skipped_inactive_symbols == {"DEAD": "MERGER"}
    assert report.stale_symbols == ()
    assert report.requested_symbols == ("NEW", "SPY")
    assert all(path.read_bytes() == content for path, content in old_files.items())


def test_inactive_core_with_current_bar_still_blocks(tmp_path):
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    lifecycle(repository, "SPY", "SUSPENDED")
    provider = FakeProvider()
    report, _ = service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("SPY",), now_utc=NOW
    )
    assert report.status is PipelineStatus.BLOCKED
    assert "core_symbol_inactive:SPY" in report.blocked_reasons
    assert not provider.calls


def test_known_suspension_rejects_overlap_rows_without_rewriting_history(tmp_path):
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    lifecycle(repository, "ABC", "SUSPENDED", effective_session=date(2026, 6, 26))
    lifecycle(repository, "ABC", "RESUMED", event_id="ABC-resume")
    provider = FakeProvider(
        ProviderBatchResult(
            bars=(
                provider_bar("ABC", date(2026, 6, 26), 100),
                provider_bar("ABC", date(2026, 6, 29), 101),
            )
        )
    )
    report, _ = service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("ABC",), now_utc=NOW
    )
    assert report.rejected_lifecycle_rows == {"ABC": 1}
    assert report.rows_written == 1


def test_inactive_symbols_do_not_dilute_provider_failure_fraction(tmp_path):
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 29))
    lifecycle(repository, "DEAD", "MERGER")
    provider = FakeProvider(ProviderBatchResult(empty_symbols=("ABC",)))
    report, _ = service(
        tmp_path,
        repository,
        provider,
        core_symbols=("SPY",),
        max_failure_fraction=0.4,
    ).run(("DEAD", "ABC"), now_utc=NOW)
    assert report.status is PipelineStatus.BLOCKED
    assert report.blocked_reasons == ("failure_fraction_exceeded:1/2",)


def latest_rows(tmp_path, repository, symbol):
    with DuckDBAnalytics(tmp_path / "db" / "analytics.duckdb", repository.daily_prices_root) as a:
        a.refresh_views()
        return a.connection.execute(
            "SELECT session_date_ny, close, available_at_utc, quality_flags "
            "FROM daily_prices WHERE symbol=? ORDER BY 1",
            [symbol],
        ).fetchall()


def test_identical_overlap_row_is_not_written(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 6, 26), 101.0),))
    )
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW
    )
    assert report.rows_written == 0
    assert report.warnings == {}


def test_half_percent_overlap_difference_is_not_written(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 6, 26), 101.5),))
    )
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW
    )
    assert report.rows_written == 0
    assert report.warnings == {}
    assert latest_rows(tmp_path, repository, "AAPL")[0][1] == 101.0


def test_large_overlap_difference_is_written_as_revision(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 6, 26), 110.0),))
    )
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW
    )
    assert report.rows_written == 1
    ((_, close, available_at, flags),) = latest_rows(tmp_path, repository, "AAPL")
    assert close == 110.0
    assert available_at == NOW
    assert "provider_revision" in flags


def split_bar(symbol, session, scale, factor=1.0):
    return ProviderBar(
        symbol=symbol,
        session_date=session,
        open=100.0 / scale,
        high=102.0 / scale,
        low=99.0 / scale,
        close=101.0 / scale,
        volume=1_000,
        adjusted=True,
        split_factor=factor,
    )


SESSIONS = (date(2026, 6, 24), date(2026, 6, 25), date(2026, 6, 26), date(2026, 6, 29))


def seed_unadjusted_split(repository, count: int = 4) -> None:
    """Old-basis history (x3) before a 06-26 split bar, then one adjusted bar."""
    clock = NyseSessionClock()
    run_id = uuid4()
    rows = []
    scales, factors = (1 / 3, 1 / 3, 1.0, 1.0), (1.0, 1.0, 3.0, 1.0)
    for session, scale, factor in zip(SESSIONS[:count], scales, factors, strict=False):
        close = clock.session_close_utc(session)
        rows.append(
            DailyPrice(
                symbol="SOXX",
                timestamp_utc=close,
                session_date_ny=session,
                open=100.0 / scale,
                high=102.0 / scale,
                low=99.0 / scale,
                close=101.0 / scale,
                volume=1_000,
                adjusted=True,
                split_factor=factor,
                source="seed",
                source_version="1",
                fetched_at_utc=close + timedelta(hours=1),
                available_at_utc=close + timedelta(minutes=30),
                ingestion_run_id=run_id,
            )
        )
    repository.write_daily_prices(rows, run_id=run_id, batch_id="seed-soxx")


def adjusted_full_history():
    return tuple(
        split_bar("SOXX", s, 1.0, 3.0 if s == date(2026, 6, 26) else 1.0) for s in SESSIONS
    )


def test_unadjusted_split_triggers_full_refetch_and_fixes_basis(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_unadjusted_split(repository)
    provider = FakeProvider(ProviderBatchResult(bars=adjusted_full_history()))
    report, _ = service(tmp_path, repository, provider, core_symbols=("SOXX",)).run(
        ("SOXX",), now_utc=NOW
    )
    assert provider.calls[-1][1] == SESSIONS[0]  # full history from earliest stored session
    assert report.warnings == {}
    closes = [row[1] for row in latest_rows(tmp_path, repository, "SOXX")]
    assert closes == [101.0] * 4


def test_lagging_provider_leaves_split_refresh_pending_then_recovers(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_unadjusted_split(repository)
    old_basis = tuple(split_bar("SOXX", s, 1 / 3) for s in SESSIONS[:2])
    provider = FakeProvider(ProviderBatchResult(bars=(*old_basis, *adjusted_full_history()[2:])))
    # Provider still serves the old basis for the first two sessions.
    report, _ = service(tmp_path, repository, provider, core_symbols=("SOXX",)).run(
        ("SOXX",), now_utc=NOW
    )
    assert report.warnings == {"SOXX": "split_refresh_pending"}
    assert report.status is PipelineStatus.DEGRADED
    assert report.failed_symbols == {}
    provider.result = ProviderBatchResult(bars=adjusted_full_history())
    report, _ = service(tmp_path, repository, provider, core_symbols=("SOXX",)).run(
        ("SOXX",), now_utc=NOW + timedelta(minutes=5)
    )
    assert report.warnings == {}
    assert [row[1] for row in latest_rows(tmp_path, repository, "SOXX")] == [101.0] * 4


def test_refetch_over_budget_warns_and_does_not_block(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_unadjusted_split(repository, count=3)  # one session behind, so the incremental call runs
    provider = FakeProvider(ProviderBatchResult(bars=adjusted_full_history()[-1:]))
    svc = service(tmp_path, repository, provider, core_symbols=("SOXX",))
    svc.guard = guard(maximum_calls=1)  # the incremental fetch consumes the only call
    report, _ = svc.run(("SOXX",), now_utc=NOW)
    assert len(provider.calls) == 1
    assert all(call[1] != SESSIONS[0] for call in provider.calls)  # no full-history refetch
    assert report.warnings == {"SOXX": "split_refresh_pending"}
    assert report.failed_symbols == {}
    assert report.status is not PipelineStatus.BLOCKED


def test_revision_row_lineage_and_point_in_time_features(tmp_path) -> None:
    import pandas as pd

    from quant_system.features.point_in_time import build_point_in_time_features
    from quant_system.features.technical import TechnicalFeatureConfig

    repository = ParquetRepository(tmp_path)
    for session in (date(2026, 6, 24), date(2026, 6, 25), date(2026, 6, 26)):
        seed_price(repository, "AAPL", session)
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 6, 26), 110.0),))
    )
    run_id = uuid4()
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW, run_id=run_id
    )
    assert report.rows_written == 1
    config = TechnicalFeatureConfig(
        fast_ma=1, dip_ma=2, trend_ma=2, long_ma=2, trend_slope_lookback=1,
        rsi_period=1, atr_period=1, adx_period=1, relative_return_period=1,
    )  # fmt: skip
    with DuckDBAnalytics(tmp_path / "db" / "analytics.duckdb", repository.daily_prices_root) as db:
        db.refresh_views()
        versions = db.query_price_versions(
            ("AAPL",), start_date=date(2026, 6, 24), end_date=date(2026, 6, 26), cutoff_utc=NOW
        )
    revision = versions.loc[versions["available_at_utc"] == pd.Timestamp(NOW)]
    assert len(revision) == 1
    row = revision.iloc[0]
    assert pd.Timestamp(row["fetched_at_utc"]) == pd.Timestamp(NOW)
    assert str(row["ingestion_run_id"]) == str(run_id)
    assert row["source_version"] == provider.version
    original = versions.loc[versions["available_at_utc"] != pd.Timestamp(NOW)]
    with_revision = build_point_in_time_features(versions, config=config)
    without = build_point_in_time_features(original, config=config)
    columns = ["symbol", "session_date_ny", "close", "ma20", "atr20"]
    pd.testing.assert_frame_equal(
        with_revision[columns].reset_index(drop=True),
        without[columns].reset_index(drop=True),
        check_dtype=False,
    )
    assert 110.0 not in with_revision["close"].tolist()


def test_full_refresh_flag_refetches_from_earliest_session(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 29))
    provider = FakeProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 6, 29), 101.0),))
    )
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW, full_refresh=True
    )
    assert provider.calls == [(("AAPL",), date(2026, 6, 29), date(2026, 6, 30))]
    assert report.rows_written == 0


def backfill_provider():
    return FakeProvider(
        ProviderBatchResult(
            bars=(
                provider_bar("AAPL", date(2026, 6, 24), 99.0),
                provider_bar("AAPL", date(2026, 6, 25), 100.0),
                provider_bar("AAPL", date(2026, 6, 29), 101.0),
            )
        )
    )


def test_backfill_writes_only_older_bars_and_flags_them(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 29))  # up to date, yet backfill still fetches
    provider = backfill_provider()
    report, _ = service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 24)
    )
    assert {c[0]: c[1] for c in provider.calls}[("AAPL",)] == date(2026, 6, 24)
    assert report.rows_written == 2  # the identical 06-29 overlap bar is not rewritten
    rows = latest_rows(tmp_path, repository, "AAPL")
    assert [r[0] for r in rows] == [date(2026, 6, 24), date(2026, 6, 25), date(2026, 6, 29)]
    flags = [list(r[3] or []) for r in rows]
    assert flags == [["historical_backfill"], ["historical_backfill"], []]


def test_backfill_start_later_than_stored_uses_stored_earliest(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 25))
    provider = backfill_provider()
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 29)
    )
    assert {c[0]: c[1] for c in provider.calls}[("AAPL",)] == date(2026, 6, 25)


def test_backfill_leaves_core_symbols_on_normal_start(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    provider = backfill_provider()
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 24)
    )
    starts = {call[0]: call[1] for call in provider.calls}
    assert starts[("AAPL",)] == date(2026, 6, 24)
    assert starts[("SPY",)] == date(2026, 1, 1)  # bootstrap_start, untouched


def test_no_backfill_flag_keeps_normal_flags_and_start(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = backfill_provider()
    service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(("AAPL",), now_utc=NOW)
    assert provider.calls == [(("AAPL",), date(2026, 6, 25), date(2026, 6, 30))]
    rows = latest_rows(tmp_path, repository, "AAPL")
    assert all("historical_backfill" not in (r[3] or []) for r in rows)


def test_split_refetch_honours_backfill_start(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_unadjusted_split(repository)
    old_basis = tuple(split_bar("SOXX", s, 1 / 3) for s in SESSIONS[:2])  # mismatch persists
    provider = FakeProvider(ProviderBatchResult(bars=(*old_basis, *adjusted_full_history()[2:])))
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("SOXX",), now_utc=NOW, backfill_start=date(2026, 6, 22)
    )
    soxx_starts = [c[1] for c in provider.calls if c[0] == ("SOXX",)]
    assert soxx_starts == [date(2026, 6, 22), date(2026, 6, 22)]  # main fetch and split refetch


def test_backfill_overlap_revision_is_not_flagged_as_backfill(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "AAPL", date(2026, 6, 26))
    provider = FakeProvider(
        ProviderBatchResult(
            bars=(
                provider_bar("AAPL", date(2026, 6, 25), 100.0),
                provider_bar("AAPL", date(2026, 6, 26), 120.0),  # >2% off the stored 101
            )
        )
    )
    service(tmp_path, repository, provider, core_symbols=("AAPL",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 25)
    )
    rows = {r[0]: list(r[3] or []) for r in latest_rows(tmp_path, repository, "AAPL")}
    assert rows[date(2026, 6, 25)] == ["historical_backfill"]
    assert rows[date(2026, 6, 26)] == ["provider_revision"]


def test_backfill_without_stored_bars_flags_every_new_bar(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    provider = backfill_provider()
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 24)
    )
    rows = latest_rows(tmp_path, repository, "AAPL")
    assert len(rows) == 3
    assert all(list(r[3] or []) == ["historical_backfill"] for r in rows)


def test_backfill_core_symbol_with_stored_bars_uses_overlap_start(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    seed_price(repository, "SPY", date(2026, 6, 26))
    provider = backfill_provider()
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 24)
    )
    starts = {call[0]: call[1] for call in provider.calls}
    assert starts[("SPY",)] == date(2026, 6, 25)
    assert starts[("AAPL",)] == date(2026, 6, 24)


def test_backfill_flag_and_adapter_5_source_version_together(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    provider = backfill_provider()
    provider.version = "yfinance-fixture/adapter-5"
    service(tmp_path, repository, provider, core_symbols=("SPY",)).run(
        ("AAPL",), now_utc=NOW, backfill_start=date(2026, 6, 24)
    )
    with DuckDBAnalytics(tmp_path / "db" / "analytics.duckdb", repository.daily_prices_root) as a:
        a.refresh_views()
        rows = a.connection.execute(
            "SELECT source_version, quality_flags FROM daily_prices WHERE symbol='AAPL'"
        ).fetchall()
    assert rows and all(v.endswith("/adapter-5") for v, _ in rows)
    assert all("historical_backfill" in flags for _, flags in rows)


class Arrival:
    """A clock that only moves while the provider call is in flight."""

    def __init__(self, start: datetime, arrives: datetime) -> None:
        self.now, self.arrives = start, arrives

    def __call__(self) -> datetime:
        return self.now


class SlowProvider(FakeProvider):
    def __init__(self, result, clock: Arrival) -> None:
        super().__init__(result)
        self.clock = clock

    def fetch_daily(self, symbols, *, start, end_exclusive):
        self.clock.now = self.clock.arrives
        return super().fetch_daily(symbols, start=start, end_exclusive=end_exclusive)


def test_revision_is_available_only_from_the_time_it_arrived(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    old, new = date(2026, 6, 26), date(2026, 6, 29)
    seed_price(repository, "AAPL", old)
    arrives = NOW + timedelta(minutes=2)
    clock = Arrival(NOW, arrives)
    provider = SlowProvider(
        ProviderBatchResult(
            bars=(provider_bar("AAPL", old, 110.0), provider_bar("AAPL", new, 111.0))
        ),
        clock,
    )

    report, _ = service(tmp_path, repository, provider, core_symbols=()).run(
        ("AAPL",), now_utc=NOW, clock=clock
    )

    assert report.started_at_utc == NOW and report.rows_written == 2
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repository.daily_prices_root) as analytics:
        analytics.refresh_views()

        def closes(cutoff):
            frame = analytics.query_price_versions(
                ("AAPL",), start_date=old, end_date=old, cutoff_utc=cutoff
            )
            return frame["close"].tolist()

        assert closes(NOW + timedelta(minutes=1)) == [101.0]
        assert closes(arrives) == [101.0, 110.0]
        written = analytics.query_price_versions(
            ("AAPL",), start_date=old, end_date=new, cutoff_utc=arrives
        )
    written = written[written["source"] == "fake"].set_index("session_date_ny")
    assert (written["fetched_at_utc"] == arrives).all()
    # A normal new bar keeps its nominal availability.
    nominal = NyseSessionClock().available_at_utc(new)
    assert written["available_at_utc"].max() == arrives
    assert written["available_at_utc"].min() == nominal


def _winter_features(root, start: datetime, arrives: datetime, end: date):
    """Revise the session before `end` in a run that starts and arrives at the given times."""
    repository = ParquetRepository(root)
    sessions = (date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8))
    for symbol in ("AAPL", "QQQ", "SPY"):
        for session in sessions:
            seed_price(repository, symbol, session)
    clock = Arrival(start, arrives)
    provider = SlowProvider(
        ProviderBatchResult(bars=(provider_bar("AAPL", date(2026, 1, 7), 110.0),)), clock
    )
    service(root, repository, provider, core_symbols=()).run(
        ("AAPL",), now_utc=start, clock=clock, full_refresh=True
    )
    frame = load_feature_history(
        repository=repository,
        database_path=root / "db" / "features.duckdb",
        symbols=("AAPL",),
        benchmark_symbol="QQQ",
        start=sessions[0],
        end=end,
    )
    return frame.drop(
        columns=["fetched_at_utc", "available_at_utc", "ingestion_run_id", "filename"],
        errors="ignore",
    ).reset_index(drop=True)


def _previous_close(frame) -> float:
    """The revised 01-07 close as the 01-08 decision sees it."""
    day = frame["session_date_ny"].astype(str).str.startswith("2026-01-08")
    return float(frame.loc[day & (frame["symbol"] == "AAPL"), "previous_close"].iloc[0])


def test_scan_is_unchanged_unless_a_cutoff_lies_between_start_and_arrival(tmp_path) -> None:
    end = date(2026, 1, 8)
    cutoff = datetime(2026, 1, 8, 21, 30, tzinfo=UTC)
    assert NyseSessionClock().available_at_utc(end) == cutoff
    two = timedelta(minutes=2)
    # Normal run at close + 60: stamping on arrival changes nothing.
    start = cutoff + timedelta(minutes=30)
    at_start = _winter_features(tmp_path / "a", start, start, end)
    on_arrival = _winter_features(tmp_path / "b", start, start + two, end)
    pd.testing.assert_frame_equal(at_start, on_arrival)
    # Both times before the cutoff: the revision is visible either way.
    start = cutoff - timedelta(minutes=10)
    at_start = _winter_features(tmp_path / "c", start, start, end)
    on_arrival = _winter_features(tmp_path / "d", start, start + two, end)
    pd.testing.assert_frame_equal(at_start, on_arrival)
    assert _previous_close(on_arrival) == 110.0
    # Started 21:29, arrived 21:31: the 21:30 scan must read the old version.
    start, arrives = cutoff - timedelta(minutes=1), cutoff + timedelta(minutes=1)
    assert _previous_close(_winter_features(tmp_path / "e", start, start, end)) == 110.0
    assert _previous_close(_winter_features(tmp_path / "f", start, arrives, end)) == 101.0
