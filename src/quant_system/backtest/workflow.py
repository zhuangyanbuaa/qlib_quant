"""High-level scan and backtest workflows used by the CLI."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pandas as pd

from quant_system.backtest.engine import BacktestEngine
from quant_system.backtest.metrics import calculate_metrics
from quant_system.backtest.reports import BacktestArtifacts, write_backtest_report
from quant_system.backtest.stress import run_stress_grid
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.point_in_time import build_point_in_time_features
from quant_system.features.technical import build_technical_features
from quant_system.quality.prices import (
    PriceDataBlocked,
    critical_gap_sessions,
    critical_symbols,
    price_quality_mask,
    require_critical_prices,
)
from quant_system.sentiment.coverage import load_coverage
from quant_system.sentiment.risk import NewsRiskAssessment, assess_news_risk
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import read_price_snapshot
from quant_system.strategy.buy_the_dip import BuyTheDipStrategy
from quant_system.strategy.config import BuyTheDipConfig
from quant_system.universe.lifecycle import LifecycleResolver, apply_lifecycle_quality


def _on_latest_basis(
    pit: pd.DataFrame, prices: pd.DataFrame, *, benchmark_symbol: str, cutoff: datetime
) -> pd.DataFrame:
    """Every point-in-time row with the latest visible version, so rows share one split basis.

    A row passes quality only if both its point-in-time and its latest version pass.
    """
    keys = ["symbol", "session_date_ny"]
    latest = prices.sort_values(["fetched_at_utc", "filename"], kind="stable").drop_duplicates(
        keys, keep="last"
    )
    latest = latest.drop(columns="filename").assign(
        session_date_ny=lambda f: pd.to_datetime(f["session_date_ny"]),
        available_at_utc=lambda f: pd.to_datetime(f["available_at_utc"], utc=True),
        fetched_at_utc=lambda f: pd.to_datetime(f["fetched_at_utc"], utc=True),
    )
    gates = [c for c in ("price_quality_pass", "lifecycle_tradable") if c in pit]
    out = build_technical_features(latest, benchmark_symbol=benchmark_symbol).merge(
        pit[keys + gates], on=keys
    )
    out["price_quality_pass"] = price_quality_mask(out)
    out["data_cutoff_utc"] = pd.Timestamp(cutoff)
    return out.sort_values(["session_date_ny", "symbol"]).reset_index(drop=True)


def load_feature_history(
    *,
    repository: ParquetRepository,
    database_path: Path,
    symbols: tuple[str, ...],
    benchmark_symbol: str,
    start: date,
    end: date,
    warmup_calendar_days: int = 450,
    snapshot_run_id: str | None = None,
    critical_gap_policy: Literal["raise", "block_session", "block_historical"] = "raise",
) -> pd.DataFrame:
    """Load enough pre-start history to build 200-session causal features.

    With critical_gap_policy="block_session", a non-final session whose critical
    prices are missing (no bar) or fail quality is not raised but listed in
    attrs["blocked_critical_sessions"]; all its rows get critical_prices_available=False.
    "block_historical" does the same on the live DuckDB view (no snapshot needed): history is not
    pinned, so it is for daily scans, not reproducible research. Its numbers and lineage come from
    the latest version visible at the end cutoff (one split basis), so a revised row's
    available_at_utc is later than its session: take the gaps from attrs, do not recompute them
    from the frame.
    """
    if critical_gap_policy not in ("raise", "block_session", "block_historical"):
        raise ValueError(f"unknown critical_gap_policy: {critical_gap_policy}")
    if critical_gap_policy == "block_session" and snapshot_run_id is None:
        raise ValueError("block_session requires snapshot_run_id")
    clock = NyseSessionClock()
    requested = tuple(sorted(set(symbols) | set(critical_symbols(benchmark_symbol))))
    if snapshot_run_id is not None:
        prices = read_price_snapshot(
            repository.data_root,
            snapshot_run_id,
            requested,
            start_date=start - timedelta(days=warmup_calendar_days),
            end_date=end,
            cutoff_utc=clock.available_at_utc(end),
        )
    else:
        with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
            analytics.refresh_views()
            prices = analytics.query_price_versions(
                requested,
                start_date=start - timedelta(days=warmup_calendar_days),
                end_date=end,
                cutoff_utc=clock.available_at_utc(end),
            )
    features = build_point_in_time_features(prices, benchmark_symbol=benchmark_symbol, clock=clock)
    features = apply_lifecycle_quality(features, LifecycleResolver.from_repository(repository))
    live_historical = critical_gap_policy == "block_historical" and snapshot_run_id is None
    if live_historical and not features.empty:
        features = _on_latest_basis(
            features, prices, benchmark_symbol=benchmark_symbol, cutoff=clock.available_at_utc(end)
        )
    if not features.empty:
        required = set(critical_symbols(benchmark_symbol))
        reliable = (
            features.loc[features["price_quality_pass"]]
            .groupby("session_date_ny")["symbol"]
            .agg(set)
        )
        features["critical_prices_available"] = (
            features["session_date_ny"]
            .map(reliable.map(required.issubset))
            .fillna(False)
            .astype(bool)
        )
    blocked: list[str] = []
    sessions = [s.date() for s in clock.calendar.sessions_in_range(start, end)]
    # Latest-basis rows were already filtered by visibility; their revision time must not gate.
    gated = (
        features.drop(columns="available_at_utc", errors="ignore") if live_historical else features
    )
    gaps = critical_gap_sessions(gated, sessions, benchmark_symbol=benchmark_symbol, clock=clock)
    for session in sessions:
        if session not in gaps:
            continue
        try:  # the exact gate builds the report; the grouped pass only finds the gaps
            require_critical_prices(
                gated, session=session, benchmark_symbol=benchmark_symbol, clock=clock
            )
        except PriceDataBlocked:
            # The final session may never be skipped silently.
            if critical_gap_policy == "raise" or session == end:
                raise
            blocked.append(session.isoformat())
    if blocked and not features.empty:
        day = pd.to_datetime(features["session_date_ny"]).dt.date.map(lambda d: d.isoformat())
        features.loc[day.isin(blocked), "critical_prices_available"] = False
    features.attrs["blocked_critical_sessions"] = blocked
    return features


def load_price_snapshot(
    *,
    repository: ParquetRepository,
    database_path: Path,
    symbols: tuple[str, ...],
    start: date,
    end: date,
    benchmark_symbol: str = "QQQ",
) -> pd.DataFrame:
    """Load visible history and apply the shared critical-price gate."""
    clock = NyseSessionClock()
    requested = tuple(sorted(set(symbols) | set(critical_symbols(benchmark_symbol))))
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        prices = analytics.query_price_history(
            requested,
            start_date=start,
            end_date=end,
            cutoff_utc=clock.available_at_utc(end),
        )
    prices = apply_lifecycle_quality(
        prices,
        LifecycleResolver.from_repository(repository),
        as_of=end,
        cutoff_utc=clock.available_at_utc(end),
    )
    require_critical_prices(prices, session=end, benchmark_symbol=benchmark_symbol, clock=clock)
    return prices


def run_backtest_workflow(
    *,
    repository: ParquetRepository,
    database_path: Path,
    report_root: Path,
    symbols: tuple[str, ...],
    start: date,
    end: date,
    config: BuyTheDipConfig,
    include_stress: bool,
    run_id: UUID | None = None,
) -> tuple[dict[str, object], BacktestArtifacts]:
    """Run the rules baseline and persist a complete artifact bundle."""
    if start > end:
        raise ValueError("backtest start must not follow end")
    run_id = run_id or uuid4()
    benchmark_symbol = config.strategy.benchmark_symbol.upper()
    features = load_feature_history(
        repository=repository,
        database_path=database_path,
        symbols=symbols,
        benchmark_symbol=benchmark_symbol,
        start=start,
        end=end,
    )
    strategy = BuyTheDipStrategy(config.strategy)
    result = BacktestEngine(strategy, config).run(features, start=start, end=end)
    benchmark_prices = features.loc[
        (features["symbol"] == benchmark_symbol)
        & features["session_date_ny"].dt.date.between(start, end, inclusive="both"),
        ["session_date_ny", "close"],
    ]
    metrics = calculate_metrics(
        result,
        benchmark_prices=benchmark_prices,
        initial_cash=config.portfolio.initial_cash,
    )
    stress_results = (
        run_stress_grid(
            features,
            benchmark_prices,
            config,
            start=start,
            end=end,
        )
        if include_stress
        else None
    )
    artifacts = write_backtest_report(
        result=result,
        metrics=metrics,
        config=config,
        run_id=run_id,
        start=start,
        end=end,
        symbols=tuple(sorted(set(symbols))),
        report_root=report_root,
        stress_results=stress_results,
    )
    summary = {
        "run_id": str(run_id),
        "status": "COMPLETED",
        "universe_type": config.backtest.universe_type,
        "symbol_count": len(set(symbols)),
        "metrics": metrics,
        "open_positions": list(result.open_positions),
        "report_directory": str(artifacts.directory),
    }
    return summary, artifacts


def scan_workflow(
    *,
    repository: ParquetRepository,
    database_path: Path,
    symbols: tuple[str, ...],
    as_of: date,
    config: BuyTheDipConfig,
    include_news_risk: bool = False,
    news_lookback_hours: int = 72,
) -> list[dict[str, object]]:
    """Generate one-date candidates through the exact backtest strategy code."""
    features = load_feature_history(
        repository=repository,
        database_path=database_path,
        symbols=symbols,
        benchmark_symbol=config.strategy.benchmark_symbol,
        start=as_of,
        end=as_of,
    )
    news_risk: dict[str, NewsRiskAssessment] | None = None
    if include_news_risk:
        cutoff = NyseSessionClock().available_at_utc(as_of)
        with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
            analytics.refresh_views()
            news_risk = assess_news_risk(
                coverage=load_coverage(repository),
                symbols=symbols,
                articles=analytics.query_news_articles(
                    symbols,
                    cutoff_utc=cutoff,
                    lookback_hours=news_lookback_hours,
                ),
                events=analytics.query_company_events(
                    symbols,
                    cutoff_utc=cutoff,
                    lookback_hours=news_lookback_hours,
                ),
                cutoff_utc=cutoff,
                lookback_hours=news_lookback_hours,
            )
    signals = BuyTheDipStrategy(config.strategy).generate_signals(
        features,
        as_of=as_of,
        news_risk=news_risk,
    )
    return [signal.model_dump(mode="json") for signal in signals]
