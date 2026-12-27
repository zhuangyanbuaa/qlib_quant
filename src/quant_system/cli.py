"""Command-line entry point for the quant system."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

import typer
import yaml
from typer.core import TyperGroup

from quant_system import __version__
from quant_system.backtest.daily_scan import run_daily_scan_research
from quant_system.backtest.data_gate import run_data_gate, write_data_gate
from quant_system.backtest.exit_study import (
    DEV_DATA_END,
    DEV_ENTRY_START,
    StudyParams,
    run_exit_study,
    study_populations,
    write_report,
)
from quant_system.backtest.gate_check import run_gate_check, write_gate_check
from quant_system.backtest.levels_validation import prepare_features, run_levels_validation
from quant_system.backtest.panic_report import run_panic_report
from quant_system.backtest.routed_report import run_routed_report
from quant_system.backtest.signal_report import STRATEGIES, run_signal_comparison
from quant_system.backtest.tier_account import run_tier_account, write_tier_account
from quant_system.backtest.tp_diagnostics import DEV_START, LOAD_END, run_diagnostics
from quant_system.backtest.workflow import (
    load_feature_history,
    run_backtest_workflow,
    scan_workflow,
)
from quant_system.decision.gates import (
    latest_report_path,
    run_open_gate_workflow,
    run_preopen_refresh_workflow,
)
from quant_system.decision.hierarchy import run_hierarchy_diagnostics_workflow
from quant_system.decision.journal import reconstruct_open_positions
from quant_system.decision.leverage import (
    run_leverage_overlay_universe_workflow,
    run_leverage_overlay_workflow,
)
from quant_system.decision.manual_research import combine_manual_research, import_manual_research
from quant_system.decision.paper import (
    run_paper_advance_workflow,
    run_paper_update_workflow,
)
from quant_system.decision.portfolio_risk import (
    load_risk_limits,
    run_portfolio_risk_workflow,
    write_portfolio_risk_report,
)
from quant_system.decision.positions import run_position_check_workflow
from quant_system.decision.premarket import run_premarket_workflow
from quant_system.decision.pretrade import (
    load_pretrade_config,
    render_pretrade,
    run_pretrade_check,
)
from quant_system.decision.research import run_research_list_workflow
from quant_system.decision.rotation import run_rotation_diagnostics_workflow
from quant_system.decision.tier_forward import tier_forward_summary
from quant_system.decision.watchlist import run_watchlist_workflow
from quant_system.decision.workbench import run_daily_workbench_workflow
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.companies import ReviewedCompanyMapping
from quant_system.domain.models import EarningsSchedule, ManualEvent
from quant_system.domain.securities import SecurityLifecycleEvent
from quant_system.features.levels import load_levels_config
from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.budgets import SQLiteDailyCallBudget
from quant_system.ingestion.cftc_cot import load_cftc_cot_settings
from quant_system.ingestion.cftc_cot import resume_since as cot_resume_since
from quant_system.ingestion.cik_map import fetch_cik_map
from quant_system.ingestion.config import (
    load_news_source_settings,
    load_price_source_settings,
)
from quant_system.ingestion.earnings_calendar import load_earnings_calendar_settings
from quant_system.ingestion.factory import (
    build_cftc_cot_adapter,
    build_earnings_calendar_adapter,
    build_federal_register_adapter,
    build_fred_adapter,
    build_guard,
    build_news_service,
    build_options_adapter,
    build_sec_backfill_service,
)
from quant_system.ingestion.federal_register import (
    load_federal_register_settings,
    resume_since,
)
from quant_system.ingestion.fred import load_macro_source_settings, release_configs
from quant_system.ingestion.prices import PriceUpdateService
from quant_system.ingestion.reliability import (
    ProviderGuard,
    RequestBudgetExceeded,
    SlidingWindowRateLimiter,
)
from quant_system.ingestion.sec import SecCompanyEventAdapter
from quant_system.ingestion.snapshots import SnapshotBlocked, create_price_snapshot
from quant_system.ingestion.source_health import check_sources
from quant_system.ingestion.yahoo import YahooFinancePriceAdapter
from quant_system.logging import configure_logging, get_logger
from quant_system.migration.legacy_prices import migrate_legacy_prices
from quant_system.models.config import (
    load_ranking_baseline_settings,
    load_ridge_baseline_settings,
)
from quant_system.models.workflow import (
    run_ranking_baseline_workflow,
    run_ridge_baseline_workflow,
)
from quant_system.operations.pipeline import run_daily_pipeline
from quant_system.operations.registry import PipelineBusy, pipeline_lock
from quant_system.operations.scheduling import load_schedule, schedule_windows, tick_daily
from quant_system.operations.session_jobs import session_windows, tick_session_jobs
from quant_system.operations.telegram import TelegramClient, TelegramError
from quant_system.quality.prices import PriceDataBlocked
from quant_system.quality.reports import PipelineStatus
from quant_system.sentiment.coverage import load_coverage
from quant_system.sentiment.risk import assess_news_risk
from quant_system.settings import PROJECT_ROOT, get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.events import (
    cik_map,
    load_earnings_events,
    load_manual_earnings,
    session_position,
)
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry, backup_journal, normalize_strategy
from quant_system.strategy.config import (
    load_buy_the_dip_config,
    load_panic_reentry_config,
    load_ratchet_trend_pullback_config,
    load_trend_pullback_config,
)
from quant_system.strategy.leverage_overlay import (
    load_leverage_overlay_config,
    load_leverage_overlay_universe_config,
)
from quant_system.strategy.panic_reentry import FULL_HISTORY_START
from quant_system.universe.config import (
    backtest_core_backfill_symbols,
    load_backtest_core_config,
    load_daily_digest_config,
    load_futu_watchlist_config,
    load_rotation_config,
    load_rotation_leaders_config,
    load_sector_signal_map,
    load_watchlist_config,
    resolve_signal_etf,
)
from quant_system.universe.lifecycle import LifecycleResolver


class PriceGateGroup(TyperGroup):
    """Translate shared price failures into structured CLI gate results."""

    def invoke(self, ctx: typer.Context):
        try:
            return super().invoke(ctx)
        except PriceDataBlocked as error:
            typer.echo(json.dumps(error.report, indent=2, sort_keys=True))
            raise typer.Exit(code=2) from error


app = typer.Typer(
    cls=PriceGateGroup,
    name="quant",
    help="Daily quantitative research and trading decision support.",
    no_args_is_help=True,
    add_completion=False,
)
data_app = typer.Typer(help="Manage local market-data storage.", no_args_is_help=True)
strategy_app = typer.Typer(help="Generate rules-only strategy candidates.", no_args_is_help=True)
backtest_app = typer.Typer(help="Run conservative portfolio backtests.", no_args_is_help=True)
model_app = typer.Typer(help="Train and evaluate ranking baselines.", no_args_is_help=True)
decision_app = typer.Typer(
    help="Generate daily human decision-support reports.",
    no_args_is_help=True,
)
journal_app = typer.Typer(
    help="Record manual decisions, fills, and holdings.",
    no_args_is_help=True,
)
paper_app = typer.Typer(
    help="Run forward paper-trading ledger updates.",
    no_args_is_help=True,
)
app.add_typer(data_app, name="data")
app.add_typer(strategy_app, name="strategy")
app.add_typer(backtest_app, name="backtest")
app.add_typer(model_app, name="model")
app.add_typer(decision_app, name="decision")
app.add_typer(journal_app, name="journal")
app.add_typer(paper_app, name="paper")
portfolio_app = typer.Typer(
    help="Current portfolio risk worksheets from the manual journal.",
    no_args_is_help=True,
)
app.add_typer(portfolio_app, name="portfolio")
trade_app = typer.Typer(help="Pre-trade checks; never places orders.", no_args_is_help=True)
app.add_typer(trade_app, name="trade")
automation_app = typer.Typer(help="Exchange-calendar scheduling and Telegram notifications.")
app.add_typer(automation_app, name="automation")
events_app = typer.Typer(help="Display-only event calendar (B1).", no_args_is_help=True)
app.add_typer(events_app, name="events")
sentiment_app = typer.Typer(help="Display-only sentiment board (B3).", no_args_is_help=True)
app.add_typer(sentiment_app, name="sentiment")

DAILY_SCHEDULE_PATH = PROJECT_ROOT / "configs/operations/daily.yaml"


@automation_app.command("tick")
def automation_tick(
    config: Annotated[Path, typer.Option("--config", exists=True)] = DAILY_SCHEDULE_PATH,
):
    try:
        result = tick_daily(get_settings(), load_schedule(config))
        result["session_automation"] = tick_session_jobs(get_settings(), load_schedule(config))
    except Exception as error:
        result = {"status": "FAILED", "error_type": type(error).__name__}
    typer.echo(json.dumps(result, indent=2))
    if result["status"] in {"FAILED", "BLOCKED_CONFIGURATION"} or result.get(
        "session_automation", {}
    ).get("status") in {"FAILED", "BLOCKED_CONFIGURATION"}:
        raise typer.Exit(2)


@automation_app.command("status")
def automation_status(
    config: Annotated[Path, typer.Option("--config", exists=True)] = DAILY_SCHEDULE_PATH,
):
    import sqlite3

    from quant_system.operations.launchd import agent_status

    settings = get_settings()
    schedule = load_schedule(config)
    active, upcoming = schedule_windows(schedule, datetime.now(UTC))
    path = settings.resolved_data_dir / "db/operations.sqlite"
    recent = []
    deliveries = []
    if path.exists():
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
            try:
                recent = db.execute(
                    "SELECT session,status,attempts FROM scheduled_daily_runs "
                    "ORDER BY rowid DESC LIMIT 3"
                ).fetchall()
                deliveries = db.execute(
                    "SELECT status,attempts,error_code FROM telegram_outbox "
                    "ORDER BY rowid DESC LIMIT 5"
                ).fetchall()
            except sqlite3.OperationalError:
                pass
    typer.echo(
        json.dumps(
            {
                **agent_status(),
                "telegram_configured": settings.telegram_configured,
                "manual_news": schedule.manual_news,
                "trigger": schedule.trigger,
                "next_trigger_utc": upcoming["due"].isoformat(),
                "current_due_session": active["session"] if active else None,
                "recent_runs": recent,
                "recent_deliveries": deliveries,
                "ranking_policy": schedule.ranking.model_dump(mode="json"),
                "session_jobs": list(schedule.session_jobs),
                "upcoming_jobs": [
                    {"kind": w["kind"], "due_utc": w["due"].isoformat()}
                    for w in session_windows(schedule, datetime.now(UTC))
                    if w["due"] > datetime.now(UTC)
                ][:8],
            },
            indent=2,
        )
    )


@automation_app.command("install")
def automation_install(
    config: Annotated[Path, typer.Option("--config", exists=True)] = DAILY_SCHEDULE_PATH,
):
    from quant_system.operations.launchd import install_agent

    typer.echo(json.dumps(install_agent(get_settings(), config), indent=2))


@automation_app.command("uninstall")
def automation_uninstall():
    from quant_system.operations.launchd import uninstall_agent

    typer.echo(json.dumps(uninstall_agent(), indent=2))


@automation_app.command("collect-intraday")
def automation_collect_intraday(
    symbols: Annotated[str, typer.Option("--symbols", help="Comma-separated candidate symbols.")],
    config: Annotated[Path, typer.Option("--config", exists=True)] = PROJECT_ROOT
    / "configs/sources/intraday.yaml",
):
    from zoneinfo import ZoneInfo

    from quant_system.ingestion.intraday import collect_intraday, load_intraday_settings

    now = datetime.now(UTC)
    session = now.astimezone(ZoneInfo("America/New_York")).date()
    if not NyseSessionClock().calendar.is_session(session):
        typer.echo(json.dumps({"status": "BLOCKED", "reason": "not_an_exchange_session"}))
        raise typer.Exit(2)
    settings = get_settings()
    try:
        with pipeline_lock(settings.resolved_data_dir):
            result = collect_intraday(
                settings,
                load_intraday_settings(config),
                ParquetRepository(settings.resolved_data_dir),
                symbols=tuple(
                    value.strip().upper() for value in symbols.split(",") if value.strip()
                ),
                session=session,
            )
    except Exception as error:
        result = {"status": "FAILED", "error_type": type(error).__name__}
    typer.echo(json.dumps(result, indent=2))
    if result["status"] in {"UNAVAILABLE", "FAILED", "BLOCKED"}:
        raise typer.Exit(2)


@automation_app.command("weekly-review")
def automation_weekly_review():
    from quant_system.operations.weekly import build_weekly_review

    now = datetime.now(UTC)
    settings = get_settings()
    with pipeline_lock(settings.resolved_data_dir):
        result = build_weekly_review(
            settings, session=NyseSessionClock().latest_completed_session(now), cutoff=now
        )
    typer.echo(json.dumps(result, indent=2))


@automation_app.command("model-status")
def automation_model_status(
    config: Annotated[Path, typer.Option("--config", exists=True)] = DAILY_SCHEDULE_PATH,
):
    from quant_system.models.activation import resolve_daily_ranking

    now = datetime.now(UTC)
    settings = get_settings()
    schedule = load_schedule(config)
    _, context = resolve_daily_ranking(
        schedule.ranking,
        database_path=settings.resolved_data_dir / "db/operations.sqlite",
        strategy_config=load_buy_the_dip_config(PROJECT_ROOT / "configs/strategy/buy_the_dip.yaml"),
        session=NyseSessionClock().latest_completed_session(now),
        cutoff=now,
    )
    typer.echo(json.dumps(context, indent=2))


@automation_app.command("telegram-check")
def telegram_check():
    settings = get_settings()
    if not settings.telegram_bot_token or not settings.telegram_bot_token.get_secret_value():
        typer.echo(json.dumps({"status": "BOT_TOKEN_NOT_CONFIGURED"}))
        raise typer.Exit(2)
    try:
        result = TelegramClient(settings.telegram_bot_token).check()
        typer.echo(json.dumps(result | {"telegram_configured": settings.telegram_configured}))
    except TelegramError as error:
        typer.echo(json.dumps({"status": "FAILED", "reason": str(error)}))
        raise typer.Exit(2) from None


@automation_app.command("telegram-find-chat")
def telegram_find_chat(
    save: Annotated[
        bool, typer.Option("--save", help="Save an unambiguous private chat ID to .env.")
    ] = False,
):
    from dotenv import set_key

    settings = get_settings()
    if not settings.telegram_bot_token:
        typer.echo(json.dumps({"status": "BOT_TOKEN_NOT_CONFIGURED"}))
        raise typer.Exit(2)
    try:
        chats = TelegramClient(settings.telegram_bot_token).private_chats()
    except TelegramError as error:
        typer.echo(json.dumps({"status": "FAILED", "reason": str(error)}))
        raise typer.Exit(2) from None
    if save and len(chats) == 1 and not settings.telegram_chat_id:
        set_key(str(PROJECT_ROOT / ".env"), "QUANT_TELEGRAM_CHAT_ID", chats[0], quote_mode="never")
        (PROJECT_ROOT / ".env").chmod(0o600)
        get_settings.cache_clear()
    typer.echo(
        json.dumps(
            {
                "status": "READY"
                if get_settings().telegram_configured
                else "NEEDS_CHAT_CONFIGURATION",
                "private_chat_count": len(chats),
                "chat_ids": chats if not save else [],
                "telegram_configured": get_settings().telegram_configured,
            }
        )
    )


@automation_app.command("telegram-test")
def telegram_test():
    settings = get_settings()
    if not settings.telegram_configured:
        typer.echo(json.dumps({"status": "TELEGRAM_NOT_CONFIGURED"}))
        raise typer.Exit(2)
    try:
        message_id = TelegramClient(settings.telegram_bot_token).send(
            settings.telegram_chat_id,
            "量化日报通知测试: 连接成功。人工新闻模式, 按 NYSE 实际收盘后 60 分钟运行。",
        )
        typer.echo(json.dumps({"status": "SENT", "message_id": message_id}))
    except TelegramError as error:
        typer.echo(json.dumps({"status": "FAILED", "reason": str(error)}))
        raise typer.Exit(2) from None


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def cli(
    version: Annotated[
        bool | None,
        typer.Option("--version", callback=_version_callback, is_eager=True, help="Show version."),
    ] = None,
) -> None:
    """Run research, data, and decision-support workflows."""
    settings = get_settings()
    configure_logging(settings.log_level)


@app.command()
def health() -> None:
    """Check that configuration and logging can initialize."""
    settings = get_settings()
    logger = get_logger(__name__)
    logger.info("health_check", extra={"app_env": settings.app_env})
    typer.echo("ok")


@app.command("show-config")
def show_config() -> None:
    """Print non-secret effective configuration."""
    settings = get_settings()
    typer.echo(json.dumps(settings.public_config(), indent=2, sort_keys=True))


@data_app.command("migrate-legacy")
def migrate_legacy(
    source: Annotated[
        Path,
        typer.Option(
            "--source",
            exists=True,
            file_okay=False,
            help="Directory containing legacy per-symbol CSV files.",
        ),
    ] = PROJECT_ROOT / "legacy" / "data" / "csv",
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Inventory and quarantine without writing Parquet."),
    ] = False,
    stale_after_days: Annotated[
        int,
        typer.Option(min=1, help="Calendar-day lag that marks a symbol stale."),
    ] = 7,
    max_invalid_fraction: Annotated[
        float,
        typer.Option(
            min=0,
            max=1,
            help="Maximum bad-row fraction before quarantining an entire file.",
        ),
    ] = 0.01,
    batch_size: Annotated[
        int,
        typer.Option(min=1, help="Source CSV files per immutable Parquet batch."),
    ] = 100,
    run_id: Annotated[
        UUID | None,
        typer.Option(help="Stable UUID for a reproducible migration run."),
    ] = None,
) -> None:
    """Migrate validated legacy OHLCV data into immutable Parquet."""
    settings = get_settings()
    data_root = settings.resolved_data_dir
    result = migrate_legacy_prices(
        source,
        data_root=data_root,
        report_directory=data_root / "reports" / "migration",
        quarantine_directory=data_root / "quarantine" / "legacy_prices",
        database_path=data_root / "db" / "analytics.duckdb",
        run_id=run_id,
        stale_after_days=stale_after_days,
        max_invalid_fraction=max_invalid_fraction,
        batch_size=batch_size,
        dry_run=dry_run,
    )
    typer.echo(result.summary_path.read_text(encoding="utf-8"))


@data_app.command("bootstrap-duckdb")
def bootstrap_duckdb() -> None:
    """Build analytical views from the current Parquet partitions."""
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    database_path = settings.resolved_data_dir / "db" / "analytics.duckdb"
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        row_count = analytics.connection.execute("SELECT count(*) FROM daily_prices").fetchone()[0]
    typer.echo(json.dumps({"database": str(database_path), "daily_price_rows": row_count}))


@data_app.command("price-range")
def price_range(symbol: str) -> None:
    """Show the first and last stored session for a symbol."""
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    database_path = settings.resolved_data_dir / "db" / "analytics.duckdb"
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        first_session, last_session = analytics.symbol_date_range(symbol)
    typer.echo(
        json.dumps(
            {
                "symbol": symbol.upper(),
                "first_session": str(first_session) if first_session else None,
                "last_session": str(last_session) if last_session else None,
            }
        )
    )


@data_app.command("show-backtest-core")
def show_backtest_core() -> None:
    """Print the backtest baskets, signal ETFs and planned backfill symbols (no download)."""
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    typer.echo(f"{core.universe_type} v{core.version}")
    for basket in ("A", "B"):
        typer.echo(f"basket {basket}:")
        for member in (m for m in core.symbols if m.basket == basket):
            etf = sector_map.signal_etf(member.sector)
            typer.echo(f"  {member.symbol:<6} {member.sector:<24} signal={etf}")
    typer.echo("corporate actions:")
    for member in core.symbols:
        for action in member.corporate_actions:
            status = "verified" if action.verified else "UNVERIFIED"
            typer.echo(
                f"  {member.symbol:<6} {action.date} {action.type} [{status}] {action.note}"
            )
    symbols = backtest_core_backfill_symbols(core)
    typer.echo(f"backfill symbols ({len(symbols)}): {','.join(symbols)}")


@data_app.command("update-prices")
def update_prices(
    symbols: Annotated[
        str | None,
        typer.Option(
            "--symbols",
            help="Comma-separated symbols. Core symbols are always included.",
        ),
    ] = None,
    all_stored: Annotated[
        bool,
        typer.Option("--all-stored", help="Update every symbol already in DuckDB."),
    ] = False,
    universe_path: Annotated[
        Path | None,
        typer.Option(
            "--universe",
            exists=True,
            dir_okay=False,
            help="Watchlist YAML whose members and benchmarks should be updated.",
        ),
    ] = None,
    config_path: Annotated[
        Path,
        typer.Option(
            "--config",
            exists=True,
            dir_okay=False,
            help="Validated price-source YAML configuration.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "prices.yaml",
    full_refresh: Annotated[
        bool,
        typer.Option(
            "--full-refresh",
            help="Refetch each selected symbol from its earliest stored session; "
            "only changed bars are written.",
        ),
    ] = False,
    backfill_start: Annotated[
        datetime | None,
        typer.Option(
            "--backfill-start",
            formats=["%Y-%m-%d"],
            help="Extend history back to this date; requires --symbols.",
        ),
    ] = None,
) -> None:
    """Incrementally update completed daily bars and emit a quality report."""
    if backfill_start is not None and not symbols:
        raise typer.BadParameter("--backfill-start requires --symbols")
    if (
        backfill_start is not None
        and backfill_start.date() > NyseSessionClock().latest_completed_session(datetime.now(UTC))
    ):
        raise typer.BadParameter("--backfill-start is later than the expected latest session")
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            selected_modes = sum(bool(value) for value in (symbols, all_stored, universe_path))
            if selected_modes > 1:
                raise typer.BadParameter("use only one of --symbols, --all-stored, or --universe")
            source_settings = load_price_source_settings(config_path)
            settings = get_settings()
            repository = ParquetRepository(settings.resolved_data_dir)
            database_path = settings.resolved_data_dir / "db" / "analytics.duckdb"

            if all_stored:
                with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
                    analytics.refresh_views()
                    requested = tuple(analytics.stored_symbols())
            elif universe_path is not None:
                universe = load_watchlist_config(universe_path)
                as_of = NyseSessionClock().latest_completed_session(datetime.now(UTC))
                requested = tuple(
                    sorted(
                        {
                            *(member.symbol for member in universe.active_members(as_of)),
                            *universe.benchmark_symbols,
                        }
                    )
                )
            elif symbols:
                requested = tuple(
                    part.strip().upper() for part in symbols.split(",") if part.strip()
                )
            else:
                requested = source_settings.default_symbols

            provider = YahooFinancePriceAdapter(timeout_seconds=source_settings.timeout_seconds)
            guard = ProviderGuard(
                budget=SQLiteDailyCallBudget(
                    source_settings.daily_call_budget,
                    database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
                    provider=provider.name,
                ),
                limiter=SlidingWindowRateLimiter(source_settings.calls_per_minute),
                retry=source_settings.retry.to_policy(),
            )
            service = PriceUpdateService(
                provider=provider,
                guard=guard,
                repository=repository,
                database_path=database_path,
                report_directory=settings.resolved_data_dir / "reports" / "quality",
                config=source_settings.to_update_config(),
            )
            report, report_path = service.run(
                requested,
                full_refresh=full_refresh,
                backfill_start=backfill_start.date() if backfill_start else None,
            )
            output = report.to_dict()
            output["report_path"] = str(report_path)
            typer.echo(json.dumps(output, indent=2, sort_keys=True))
            if report.status is PipelineStatus.BLOCKED:
                raise typer.Exit(code=2)
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("price-snapshot")
def price_snapshot(
    symbols: Annotated[str, typer.Option("--symbols", help="Comma-separated symbols.")],
    start: Annotated[datetime, typer.Option("--start", formats=["%Y-%m-%d"])],
    end: Annotated[
        datetime | None,
        typer.Option(
            "--end", formats=["%Y-%m-%d"], help="Default: latest completed NYSE session."
        ),
    ] = None,
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs" / "sources" / "prices.yaml",
) -> None:
    """Fetch full history once into an immutable research snapshot (all bars, no dedup)."""
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            source_settings = load_price_source_settings(config_path)
            settings = get_settings()
            repository = ParquetRepository(settings.resolved_data_dir)
            provider = YahooFinancePriceAdapter(timeout_seconds=source_settings.timeout_seconds)
            guard = ProviderGuard(
                budget=SQLiteDailyCallBudget(
                    source_settings.daily_call_budget,
                    database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
                    provider=provider.name,
                ),
                limiter=SlidingWindowRateLimiter(source_settings.calls_per_minute),
                retry=source_settings.retry.to_policy(),
            )
            service = PriceUpdateService(
                provider=provider,
                guard=guard,
                repository=repository,
                database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
                report_directory=settings.resolved_data_dir / "reports" / "quality",
                config=source_settings.to_update_config(),
            )
            try:
                directory, manifest = create_price_snapshot(
                    service,
                    tuple(symbols.split(",")),
                    start=start.date(),
                    end=end.date() if end else None,
                )
            except SnapshotBlocked as blocked:
                typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": blocked.reasons}))
                raise typer.Exit(2) from None
            except ValueError as error:
                typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": [str(error)]}))
                raise typer.Exit(2) from None
            typer.echo(json.dumps({**manifest, "path": str(directory)}, indent=2, default=str))
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("import-lifecycle")
def import_lifecycle(
    manifest: Annotated[Path, typer.Option("--manifest", exists=True, dir_okay=False)],
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Append a reviewed local JSON manifest; preserve event provenance and history."""
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            payload = json.loads(manifest.read_text(encoding="utf-8"))
            events = tuple(SecurityLifecycleEvent.model_validate(row) for row in payload["events"])
            repository = ParquetRepository(get_settings().resolved_data_dir)
            existing = {
                event.model_dump_json()
                for event in (
                    SecurityLifecycleEvent.model_validate(row)
                    for row in repository.read_security_lifecycle().to_pylist()
                )
            }
            additions = []
            for event in events:
                serialized = event.model_dump_json()
                if serialized not in existing:
                    additions.append(event)
                    existing.add(serialized)
            files = (
                [] if dry_run else repository.write_security_lifecycle(additions, run_id=uuid4())
            )
            typer.echo(
                json.dumps(
                    {
                        "status": "DRY_RUN" if dry_run else "COMPLETED",
                        "events_in_manifest": len(events),
                        "new_events": len(additions),
                        "files_written": len(files),
                    },
                    indent=2,
                )
            )
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("update-news")
def update_news(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated symbols to update."),
    ],
    start: Annotated[
        datetime | None,
        typer.Option("--start", help="UTC start timestamp. Defaults to risk lookback."),
    ] = None,
    end: Annotated[
        datetime | None,
        typer.Option("--end", help="UTC end timestamp. Defaults to now."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Fetch and classify without writing Parquet."),
    ] = False,
    config_path: Annotated[
        Path,
        typer.Option(
            "--config",
            exists=True,
            dir_okay=False,
            help="Validated news-source YAML configuration.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
) -> None:
    """Incrementally update point-in-time news and SEC event records."""
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            requested = _parse_symbols(symbols)
            source_settings = load_news_source_settings(config_path)
            settings = get_settings()
            repository = ParquetRepository(settings.resolved_data_dir)
            end_utc = _ensure_utc(end or datetime.now(UTC))
            start_utc = _ensure_utc(
                start or (end_utc - timedelta(hours=source_settings.risk.lookback_hours))
            )
            service = build_news_service(settings, source_settings, repository)
            report, report_path = service.run(
                requested,
                start_utc=start_utc,
                end_utc=end_utc,
                dry_run=dry_run,
            )
            output = report.to_dict()
            output["report_path"] = str(report_path)
            typer.echo(json.dumps(output, indent=2, sort_keys=True))
            if report.status is PipelineStatus.BLOCKED:
                raise typer.Exit(code=2)
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("sec-cik-map")
def sec_cik_map(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/news.yaml",
) -> None:
    """Download SEC company_tickers.json once (guarded) into raw/reference_cik."""
    settings = get_settings()
    config = load_news_source_settings(config_path)
    if not settings.sec_contact_configured:
        raise typer.BadParameter("set QUANT_SEC_USER_AGENT to a real contact before SEC downloads")
    repository = ParquetRepository(settings.resolved_data_dir)
    with pipeline_lock(settings.resolved_data_dir):
        sec = SecCompanyEventAdapter(
            cik_by_symbol={},
            user_agent=settings.sec_user_agent,
            timeout_seconds=config.sec.timeout_seconds,
            forms=(),
        )
        rows = fetch_cik_map(
            guard=build_guard(settings, sec, config.sec),
            user_agent=settings.sec_user_agent,
            timeout_seconds=config.sec.timeout_seconds,
            repository=repository,
        )
    core = load_backtest_core_config(sector_map=load_sector_signal_map())
    mapping = cik_map(repository)
    unmapped = [m.symbol for m in core.symbols if m.symbol not in mapping]
    typer.echo(json.dumps({"rows_written": rows, "unmapped_core_symbols": unmapped}, indent=2))


@data_app.command("add-earnings-date")
def add_earnings_date(
    symbol: Annotated[str, typer.Option("--symbol")],
    reaction_date: Annotated[str, typer.Option("--reaction-date", help="YYYY-MM-DD session.")],
    timing: Annotated[str, typer.Option("--timing", help="amc (after close) or bmo.")],
    source_url: Annotated[str, typer.Option("--source-url", help="Where the date was read.")],
) -> None:
    """Append a manually confirmed next earnings reaction day (raw/earnings_schedule)."""
    timing = timing.strip().lower()
    if timing not in ("amc", "bmo"):
        raise typer.BadParameter("--timing must be amc or bmo")
    try:
        day = date.fromisoformat(reaction_date)
        session_position(day)  # must be an NYSE session inside the calendar
    except ValueError as error:
        raise typer.BadParameter(f"--reaction-date: {error}") from None
    now = datetime.now(UTC)
    run_id = uuid4()
    try:
        record = EarningsSchedule(
            symbol=symbol, reaction_date=day, timing=timing, source_url=source_url,
            source="manual", source_version="manual-earnings-v1", fetched_at_utc=now,
            available_at_utc=now, ingestion_run_id=run_id, is_stale=False,
            quality_flags=("manual_entry",),
        )  # fmt: skip
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    settings = get_settings()
    # no pipeline lock: a unique new file, so it cannot collide with a running pipeline
    ParquetRepository(settings.resolved_data_dir).write_earnings_schedule([record], run_id=run_id)
    typer.echo(
        f"reaction day = {day} (timing={timing}; for amc confirm it is the session "
        "after the announcement)",
        err=True,
    )
    if day < now.date():
        typer.secho(
            f"WARNING: reaction day {day} is before today; recorded anyway.",
            fg=typer.colors.YELLOW,
            err=True,
        )
    typer.echo(
        json.dumps(
            {"symbol": record.symbol, "reaction_date": day.isoformat(), "timing": timing,
             "available_at_utc": now.isoformat(), "ingestion_run_id": str(run_id)},
            indent=2,
        )
    )


@data_app.command("sec-earnings-backfill")
def sec_earnings_backfill(
    start: Annotated[str, typer.Option("--start")] = "2010-01-01",
    symbols: Annotated[
        str | None, typer.Option("--symbols", help="Defaults to all backtest_core stocks.")
    ] = None,
    skip_done: Annotated[
        bool, typer.Option("--skip-done/--no-skip-done", help="Skip symbols already backfilled.")
    ] = True,
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/news.yaml",
) -> None:
    """Backfill 8-K filings (incl. older pages) for core stocks; stops when the budget is gone."""
    settings = get_settings()
    if not settings.sec_contact_configured:
        typer.echo("set QUANT_SEC_USER_AGENT in .env to a real contact first", err=True)
        raise typer.Exit(2)
    config = load_news_source_settings(config_path)
    repository = ParquetRepository(settings.resolved_data_dir)
    start_day = date.fromisoformat(start)
    start_utc = datetime.combine(start_day, datetime.min.time(), tzinfo=UTC)
    core = load_backtest_core_config(sector_map=load_sector_signal_map())
    requested = _parse_symbols(symbols) if symbols else tuple(m.symbol for m in core.symbols)
    mapping = cik_map(repository)
    unmapped = [s for s in requested if s not in mapping]
    done = set()
    if skip_done:  # only records written by a history backfill certify completed history
        done = {
            row["symbol"]
            for row in repository.read_news_coverage().to_pylist()
            if row["channel"] == "sec"
            and "history_backfill" in (row["quality_flags"] or [])
            and row["result"] in {"SUCCESS", "EMPTY"}
            and row["window_start_utc"] <= start_utc
        }
    todo = [s for s in requested if s in mapping and s not in done]
    # Keep 20% of the SEC daily budget for the daily flow.
    cap = int(config.sec.daily_call_budget * 0.8)
    service = build_sec_backfill_service(settings, config, repository, mapping, call_cap=cap)
    budget = service.event_guard.budget
    typer.echo(
        json.dumps(
            {
                "unmapped": unmapped,
                "symbols_todo": len(todo),
                "min_requests": len(todo),
                "note": "plus one request per older page (unknown until each recent page is read)",
                "daily_call_budget": config.sec.daily_call_budget,
                "backfill_call_cap": cap,
                "used_today": budget.used,
            }
        )
    )
    finished, stopped = [], None
    with pipeline_lock(settings.resolved_data_dir):
        for symbol in todo:
            if budget.used >= cap:
                stopped = "backfill_call_cap_reached"
                break
            report, _ = service.run((symbol,), start_utc=start_utc, end_utc=datetime.now(UTC),
                                    include_history=True)
            if report.coverage_results.get(f"sec:{symbol}") not in {"SUCCESS", "EMPTY"}:
                stopped = report.failed_sources or report.warnings
                break
            finished.append(symbol)
    # A first 8-K Item 2.02 long after the start often means a CIK change (e.g. GOOGL, AVGO).
    late_first = {}
    for symbol in finished:
        events = load_earnings_events(repository, symbol)
        first = min((e.reaction_day for e in events), default=None)
        if first is None or (first - start_day).days > 120:
            late_first[symbol] = first.isoformat() if first else None
    typer.echo(
        json.dumps(
            {
                "finished": finished,
                "remaining": todo[len(finished):],
                "stopped_reason": stopped,
                "requests_used_today": budget.used,
                "late_first_earnings_check_cik_change": late_first,
            },
            indent=2,
        )
    )


MACRO_CONFIG_PATH = PROJECT_ROOT / "configs" / "sources" / "macro.yaml"


@data_app.command("fred-backfill")
def fred_backfill(
    series: Annotated[
        str | None,
        typer.Option("--series", help="Comma-separated FRED series IDs; default all configured."),
    ] = None,
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = MACRO_CONFIG_PATH,
) -> None:
    """Append every ALFRED vintage of the configured macro series (raw/macro_observations)."""
    settings = get_settings()
    if not settings.fred_key_configured:
        typer.secho(
            "QUANT_FRED_API_KEY is not set; get a free key at "
            "https://fred.stlouisfed.org/docs/api/api_key.html and put it in .env.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)
    config = load_macro_source_settings(config_path)
    selected = config.series
    if series:
        wanted = [item.strip().upper() for item in series.split(",") if item.strip()]
        unknown = sorted(set(wanted) - {item.series_id for item in config.series})
        if unknown:
            raise typer.BadParameter(f"--series not in {config_path.name}: {unknown}")
        selected = tuple(item for item in config.series if item.series_id in wanted)
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    failed = False
    for item in selected:
        run_id = uuid4()
        try:
            result = adapter.fetch_series(
                item, fetched_at_utc=datetime.now(UTC), run_id=run_id
            )
        except (ProviderError, RequestBudgetExceeded) as error:
            summary.append({"series_id": item.series_id, "error": str(error)})
            failed = True
            break  # no further calls after a failure; the guard already bounded retries
        repository.write_macro_observations(result.observations, run_id=run_id)
        summary.append(
            {
                "series_id": item.series_id,
                "rows_written": len(result.observations),
                "skipped_future_release": result.skipped_future,
                "pages": result.pages,
                "ingestion_run_id": str(run_id),
            }
        )
    typer.echo(json.dumps({"series": summary}, indent=2))
    if failed:
        raise typer.Exit(1)


@data_app.command("fred-release-dates")
def fred_release_dates(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = MACRO_CONFIG_PATH,
) -> None:
    """Append a release-calendar snapshot per configured FRED release (raw/macro_release_*)."""
    settings = get_settings()
    if not settings.fred_key_configured:
        typer.secho(
            "QUANT_FRED_API_KEY is not set; get a free key at "
            "https://fred.stlouisfed.org/docs/api/api_key.html and put it in .env.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)
    config = load_macro_source_settings(config_path)
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    failed = False
    for release in release_configs(config.series):
        run_id = uuid4()
        try:
            snapshot = adapter.fetch_release_dates(
                release, fetched_at_utc=datetime.now(UTC), run_id=run_id
            )
        except (ProviderError, RequestBudgetExceeded) as error:
            summary.append({"release_id": release.release_id, "error": str(error)})
            failed = True
            break  # no further calls after a failure
        # dates first, fetch marker last: a crash in between leaves no visible snapshot
        repository.write_macro_release_dates(snapshot.dates, run_id=run_id)
        repository.write_macro_release_fetches([snapshot.fetch], run_id=run_id)
        summary.append(
            {
                "release_id": release.release_id,
                "dates": len(snapshot.dates),
                "pages": snapshot.pages,
                "ingestion_run_id": str(run_id),
            }
        )
    typer.echo(json.dumps({"releases": summary}, indent=2))
    if failed:
        raise typer.Exit(1)


FEDERAL_REGISTER_CONFIG_PATH = PROJECT_ROOT / "configs" / "sources" / "federal_register.yaml"
EARNINGS_CALENDAR_CONFIG_PATH = PROJECT_ROOT / "configs" / "sources" / "earnings_calendar.yaml"


@data_app.command("federal-register")
def federal_register(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = FEDERAL_REGISTER_CONFIG_PATH,
) -> None:
    """Append BIS / semiconductor Federal Register documents page by page (raw only)."""
    settings = get_settings()
    config = load_federal_register_settings(config_path)
    adapter = build_federal_register_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    stored_max: dict[str, date] = {}
    for row in repository.read_federal_register_documents().select(
        ["matched_query", "publication_date"]
    ).to_pylist():
        name, published = row["matched_query"], row["publication_date"]
        if name not in stored_max or published > stored_max[name]:
            stored_max[name] = published
    now = datetime.now(UTC)
    summary: list[dict[str, object]] = []
    failed = False
    for query in config.expanded_queries():
        since = resume_since(
            stored_max.get(query.name),
            today=now.date(),
            lookback_days=config.first_run_lookback_days,
            overlap_days=config.overlap_days,
        )
        run_id = uuid4()
        entry: dict[str, object] = {
            "query": query.name, "since": since.isoformat(), "pages": 0, "documents": 0,
            "skipped_future": 0, "ingestion_run_id": str(run_id),
        }  # fmt: skip
        summary.append(entry)
        try:
            for page in adapter.iter_pages(query, since=since, fetched_at_utc=now, run_id=run_id):
                repository.write_federal_register_documents(
                    page.documents, run_id=run_id, batch_id=f"fr-p{page.page}"
                )
                entry["pages"] += 1  # type: ignore[operator]
                entry["documents"] += len(page.documents)  # type: ignore[operator]
                entry["skipped_future"] += page.skipped_future  # type: ignore[operator]
        except (ProviderError, RequestBudgetExceeded) as error:
            entry["error"] = str(error)
            failed = True
            break  # no further calls after a failure; stored pages stay valid
    typer.echo(json.dumps({"queries": summary}, indent=2))
    if failed:
        raise typer.Exit(1)


CFTC_COT_CONFIG_PATH = PROJECT_ROOT / "configs" / "sources" / "cftc_cot.yaml"


@data_app.command("cftc-cot")
def cftc_cot(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = CFTC_COT_CONFIG_PATH,
) -> None:
    """Append CFTC TFF positioning rows (ES, VIX) page by page; available at fetch time."""
    settings = get_settings()
    config = load_cftc_cot_settings(config_path)
    adapter = build_cftc_cot_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    stored_max: date | None = None
    for row in repository.read_survey_observations().select(
        ["series_id", "observation_date"]
    ).to_pylist():
        if row["series_id"].startswith("COT_") and (
            stored_max is None or row["observation_date"] > stored_max
        ):
            stored_max = row["observation_date"]
    now = datetime.now(UTC)
    since = cot_resume_since(
        stored_max,
        today=now.date(),
        lookback_days=config.first_run_lookback_days,
        overlap_days=config.overlap_days,
    )
    run_id = uuid4()
    entry: dict[str, object] = {
        "since": since.isoformat(), "pages": 0, "rows": 0, "skipped_future": 0,
        "ingestion_run_id": str(run_id),
    }  # fmt: skip
    failed = False
    try:
        for page in adapter.iter_pages(since=since, fetched_at_utc=now, run_id=run_id):
            repository.write_survey_observations(
                page.observations, run_id=run_id, batch_id=f"cot-p{page.page}"
            )
            entry["pages"] += 1  # type: ignore[operator]
            entry["rows"] += len(page.observations)  # type: ignore[operator]
            entry["skipped_future"] += page.skipped_future  # type: ignore[operator]
    except (ProviderError, RequestBudgetExceeded) as error:
        entry["error"] = str(error)
        failed = True
    typer.echo(json.dumps(entry, indent=2))
    if failed:
        raise typer.Exit(1)


@data_app.command("import-survey")
def data_import_survey(
    kind: Annotated[str, typer.Option("--kind", help="naaim or aaii")],
    source_path: Annotated[Path, typer.Option("--file", exists=True, dir_okay=False)],
) -> None:
    """Append manually transcribed NAAIM / AAII rows; the whole file is validated first."""
    from quant_system.ingestion.surveys import COLUMNS, parse_survey_csv

    if kind not in COLUMNS:
        raise typer.BadParameter("--kind must be naaim or aaii")
    settings = get_settings()
    run_id = uuid4()
    try:
        records = parse_survey_csv(
            source_path.read_text(encoding="utf-8"),
            kind,
            fetched_at_utc=datetime.now(UTC),
            run_id=run_id,
        )
        with pipeline_lock(settings.resolved_data_dir):
            paths = ParquetRepository(settings.resolved_data_dir).write_survey_observations(
                records, run_id=run_id, batch_id=f"survey-{kind}"
            )
    except (ValueError, OSError, PipelineBusy) as error:
        raise typer.BadParameter(f"survey import rejected: {error}") from None
    typer.echo(
        json.dumps(
            {"kind": kind, "rows_written": len(records), "run_id": str(run_id),
             "paths": [str(p) for p in paths]},
            indent=2,
        )
    )


def _earnings_calendar_symbols(settings) -> tuple[str, ...]:
    """Open positions plus the configured daily-digest universe files."""
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        held = [p.symbol for p in reconstruct_open_positions(store.manual_fills())]
    from quant_system.universe.config import load_daily_digest_config

    members = [
        member.symbol
        for path in load_daily_digest_config().universe_paths
        for member in load_watchlist_config(path).symbols
    ]
    return tuple(sorted({symbol.upper() for symbol in (*held, *members)}))


@data_app.command("earnings-calendar")
def earnings_calendar(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = EARNINGS_CALENDAR_CONFIG_PATH,
) -> None:
    """Append an upcoming-earnings snapshot for held and universe symbols (display only)."""
    settings = get_settings()
    if not settings.alpha_vantage_key_configured:
        typer.secho(
            "QUANT_ALPHA_VANTAGE_API_KEY is not set (or is a placeholder).",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(1)
    config = load_earnings_calendar_settings(config_path)
    symbols = _earnings_calendar_symbols(settings)
    if not symbols:
        typer.secho("No held or universe symbols to filter on.", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    adapter = build_earnings_calendar_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    run_id = uuid4()
    try:
        snapshot = adapter.fetch_upcoming(
            symbols, fetched_at_utc=datetime.now(UTC), run_id=run_id
        )
    except (ProviderError, RequestBudgetExceeded) as error:
        typer.echo(json.dumps({"error": str(error)}, indent=2))
        raise typer.Exit(1) from None
    # rows first, fetch marker last: a crash in between leaves no visible snapshot
    repository.write_upcoming_earnings(snapshot.rows, run_id=run_id)
    repository.write_earnings_calendar_fetches([snapshot.fetch], run_id=run_id)
    typer.echo(
        json.dumps(
            {"rows": len(snapshot.rows), "provider_rows": snapshot.provider_rows,
             "symbols_requested": len(symbols), "ingestion_run_id": str(run_id)},
            indent=2,
        )
    )


@data_app.command("add-event")
def add_event(
    event_type: Annotated[
        str,
        typer.Option(
            "--type", help="korea_exports, tsmc_monthly_revenue, sia_monthly_sales or other."
        ),
    ],
    event_date: Annotated[str, typer.Option("--date", help="YYYY-MM-DD.")],
    title: Annotated[str, typer.Option("--title")],
    timezone: Annotated[str, typer.Option("--timezone", help="IANA, e.g. Asia/Seoul.")],
    local_time: Annotated[str | None, typer.Option("--time", help="Local HH:MM.")] = None,
    source_url: Annotated[str, typer.Option("--source-url")] = "",
    note: Annotated[str, typer.Option("--note")] = "",
) -> None:
    """Append a manually entered dated event (raw/manual_events); display only."""
    try:
        day = date.fromisoformat(event_date)
        parsed_time = time.fromisoformat(local_time) if local_time else None
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    now = datetime.now(UTC)
    run_id = uuid4()
    try:
        record = ManualEvent(
            event_id=uuid4(), event_type=event_type.strip().lower(), event_date=day,
            local_time=parsed_time, timezone=timezone, title=title, source_url=source_url,
            note=note, source="manual", source_version="manual-events-v1",
            fetched_at_utc=now, available_at_utc=now, ingestion_run_id=run_id,
            is_stale=False, quality_flags=("manual_entry",),
        )  # fmt: skip
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None
    settings = get_settings()
    ParquetRepository(settings.resolved_data_dir).write_manual_events([record], run_id=run_id)
    typer.echo(
        json.dumps(
            {"event_id": str(record.event_id), "event_type": record.event_type,
             "event_date": day.isoformat(), "available_at_utc": now.isoformat(),
             "ingestion_run_id": str(run_id)},
            indent=2,
        )
    )


@data_app.command("macro-latest")
def macro_latest(
    cutoff: Annotated[
        str | None,
        typer.Option("--cutoff", help="ISO datetime; naive values are read as UTC. Default now."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Emit JSON.")] = False,
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = MACRO_CONFIG_PATH,
) -> None:
    """Show the latest macro vintage per series as known at the cutoff, with freshness."""
    cutoff_utc = _parse_cli_datetime(cutoff) if cutoff else datetime.now(UTC)
    config = load_macro_source_settings(config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    ) as analytics:
        analytics.refresh_macro_views()
        frame = analytics.query_macro_observations(
            cutoff_utc=cutoff_utc, series_ids=tuple(item.series_id for item in config.series)
        )
    rows = []
    for item in config.series:
        own = frame[frame["series_id"] == item.series_id]
        entry: dict[str, object] = {
            "series_id": item.series_id,
            "units": item.units,
            "stale_after_days": item.stale_after_days,
            "latest_observation_date": None,
            "latest_value": None,
            "latest_released_at_utc": None,
            "stale": True,
        }
        if not own.empty:
            released = own["released_at_utc"].max().to_pydatetime()
            valued = own.dropna(subset=["value"])
            if not valued.empty:
                last = valued.iloc[-1]
                entry["latest_observation_date"] = last["observation_date"].strftime("%Y-%m-%d")
                entry["latest_value"] = float(last["value"])
            entry["latest_released_at_utc"] = released.astimezone(UTC).isoformat()
            entry["stale"] = (cutoff_utc - released) > timedelta(days=item.stale_after_days)
        rows.append(entry)
    payload = {"cutoff_utc": cutoff_utc.isoformat(), "series": rows}
    if as_json:
        typer.echo(json.dumps(payload, indent=2))
        return
    for entry in rows:
        typer.echo(
            f"{entry['series_id']}: {entry['latest_value']} "
            f"({entry['latest_observation_date']}) released {entry['latest_released_at_utc']}"
            f"{' STALE' if entry['stale'] else ''}"
        )


def _utc_now() -> datetime:
    return datetime.now(UTC)


@events_app.command("calendar")
def events_calendar(
    as_of: Annotated[
        str | None,
        typer.Option("--as-of", help="ISO UTC cutoff (Z allowed). Default: now."),
    ] = None,
) -> None:
    """Merge B1 event sources into calendar.json and calendar.ics (display only)."""
    from quant_system.events.calendar import StaleConfig, build_calendar, write_calendar
    from quant_system.events.fomc import load_fomc_calendar
    from quant_system.ingestion.federal_register import load_federal_register_settings

    cutoff_utc = _parse_cli_datetime(as_of) if as_of else _utc_now()
    macro = load_macro_source_settings(MACRO_CONFIG_PATH)
    release_days: dict[int, int] = {}
    for item in macro.series:
        release_days[item.release_id] = min(
            item.stale_after_days, release_days.get(item.release_id, item.stale_after_days)
        )
    stale = StaleConfig(
        fred_release_days=release_days,
        federal_register_days=load_federal_register_settings(
            FEDERAL_REGISTER_CONFIG_PATH
        ).stale_after_days,
        earnings_days=load_earnings_calendar_settings(
            EARNINGS_CALENDAR_CONFIG_PATH
        ).stale_after_days,
    )
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    ) as analytics:
        analytics.refresh_macro_views()
        payload = build_calendar(
            analytics, cutoff=cutoff_utc, fomc=load_fomc_calendar(), stale=stale
        )
    json_path, ics_path = write_calendar(payload, settings.resolved_data_dir / "reports")
    typer.echo(
        json.dumps(
            {
                "session": payload["session"],
                "cutoff_utc": payload["cutoff_utc"],
                "rows": {k: len(v["rows"]) for k, v in payload["windows"].items()},
                "missing_sources": payload["missing_sources"],
                "warnings": payload["warnings"],
                "json": str(json_path),
                "ics": str(ics_path),
            },
            indent=2,
        )
    )


OPTIONS_CONFIG_PATH = PROJECT_ROOT / "configs" / "sources" / "options.yaml"
options_app = typer.Typer(help="Display-only option snapshots (B5).", no_args_is_help=True)
app.add_typer(options_app, name="options")


def _options_symbols(settings) -> tuple[str, ...]:
    """Open positions first, then the semiconductor leaders (priority order for the cap)."""
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        held = sorted({p.symbol.upper() for p in reconstruct_open_positions(store.manual_fills())})
    try:
        leaders = load_rotation_leaders_config().symbols_for("semiconductors")
    except Exception as error:  # option history cannot be backfilled: keep the holdings
        typer.secho(f"warning: rotation leaders unavailable, holdings only: {error}", err=True)
        leaders = ()
    return tuple(dict.fromkeys([*held, *leaders]))


@options_app.command("snapshot")
def options_snapshot(
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = OPTIONS_CONFIG_PATH,
) -> None:
    """Append near-the-money option quotes for held and semiconductor-leader symbols."""
    from zoneinfo import ZoneInfo

    from quant_system.ingestion.options import load_options_settings

    settings = get_settings()
    config = load_options_settings(config_path)
    now = datetime.now(UTC)
    today = now.astimezone(ZoneInfo("America/New_York")).date()
    symbols = _options_symbols(settings)
    if not symbols:
        typer.secho("No held or leader symbols.", fg=typer.colors.RED, err=True)
        raise typer.Exit(1)
    repository = ParquetRepository(settings.resolved_data_dir)
    earnings: dict[str, date] = {}
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    ) as analytics:
        analytics.refresh_macro_views()
        frame = analytics.query_earnings_calendar_upcoming(cutoff_utc=now, symbols=symbols)
    for row in frame.itertuples():
        report = row.report_date.date() if hasattr(row.report_date, "date") else row.report_date
        if report >= today and (row.symbol not in earnings or report < earnings[row.symbol]):
            earnings[row.symbol] = report
    adapter = build_options_adapter(settings, config)
    run_id = uuid4()
    snapshot = adapter.fetch_snapshot(
        symbols, fetched_at_utc=now, run_id=run_id, earnings_dates=earnings
    )
    # rows first, run markers last: a crash in between leaves no visible snapshot
    repository.write_option_quotes(snapshot.quotes, run_id=run_id)
    repository.write_option_fetch_runs(snapshot.runs, run_id=run_id)
    by_status: dict[str, list[str]] = {"ok": [], "empty": [], "failed": []}
    for run in snapshot.runs:
        by_status[run.status].append(run.symbol)
    typer.echo(
        json.dumps(
            {
                "rows": len(snapshot.quotes),
                **by_status,
                "errors": dict(snapshot.errors),
                "stopped": snapshot.stopped,
                "not_attempted": list(snapshot.symbols_skipped),
                "units_charged": snapshot.units_charged,
                "ingestion_run_id": str(run_id),
            },
            indent=2,
        )
    )
    if snapshot.runs and not by_status["ok"] and not by_status["empty"]:
        raise typer.Exit(1)


@options_app.command("board")
def options_board(
    as_of: Annotated[
        str | None,
        typer.Option("--as-of", help="ISO UTC cutoff (Z allowed). Default: now."),
    ] = None,
) -> None:
    """Write reports/options/<session>/options.json (display only; no rule reads it)."""
    from quant_system.board.options import build_board, write_board

    cutoff_utc = _parse_cli_datetime(as_of) if as_of else _utc_now()
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    ) as analytics:
        board = build_board(analytics, cutoff=cutoff_utc)
    path = write_board(board, settings.resolved_data_dir / "reports")
    typer.echo(
        json.dumps(
            {
                "session": board["session"],
                "cutoff_utc": board["cutoff_utc"],
                "missing": [r["symbol"] for r in board["rows"] if "missing" in r["flags"]],
                "no_usable_atm": [
                    r["symbol"] for r in board["rows"] if "no_usable_atm" in r["flags"]
                ],
                "json": str(path),
            },
            indent=2,
        )
    )


@sentiment_app.command("board")
def sentiment_board(
    as_of: Annotated[
        str | None,
        typer.Option("--as-of", help="ISO UTC cutoff (Z allowed). Default: now."),
    ] = None,
) -> None:
    """Write reports/sentiment/<session>/board.json (display only; no rule reads it)."""
    from quant_system.board.sentiment import build_board, write_board

    cutoff_utc = _parse_cli_datetime(as_of) if as_of else _utc_now()
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    ) as analytics:
        board = build_board(analytics, cutoff=cutoff_utc, rotation=load_rotation_config())
    path = write_board(board, settings.resolved_data_dir / "reports")
    typer.echo(
        json.dumps(
            {
                "session": board["session"],
                "cutoff_utc": board["cutoff_utc"],
                "missing": [r["name"] for r in board["indicators"] if "missing" in r["flags"]],
                "stale": [r["name"] for r in board["indicators"] if "stale" in r["flags"]],
                "json": str(path),
            },
            indent=2,
        )
    )


@data_app.command("check-sources")
def source_check(
    symbols: Annotated[str, typer.Option("--symbols")] = "AAPL,MSFT,NVDA",
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/news.yaml",
) -> None:
    settings = get_settings()
    result = check_sources(
        settings,
        load_news_source_settings(config_path),
        ParquetRepository(settings.resolved_data_dir),
        _parse_symbols(symbols),
        cutoff_utc=datetime.now(UTC),
    )
    typer.echo(json.dumps(result, indent=2))


@data_app.command("import-company-mappings")
def import_company_mappings(
    manifest: Annotated[Path, typer.Option("--manifest", exists=True, dir_okay=False)],
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            facts = tuple(
                ReviewedCompanyMapping.model_validate(row)
                for row in json.loads(manifest.read_text())["mappings"]
            )
            repository = ParquetRepository(get_settings().resolved_data_dir)
            existing = {
                ReviewedCompanyMapping.model_validate(row).model_dump_json()
                for row in repository.read_company_mappings().to_pylist()
            }
            additions = []
            for fact in facts:
                if fact.available_at_utc > datetime.now(UTC) or fact.fetched_at_utc > datetime.now(
                    UTC
                ):
                    raise typer.BadParameter("reviewed mapping cannot be imported from the future")
                if fact.model_dump_json() not in existing:
                    additions.append(fact)
                    existing.add(fact.model_dump_json())
            files = [] if dry_run else repository.write_company_mappings(additions, run_id=uuid4())
            typer.echo(
                json.dumps(
                    {
                        "status": "DRY_RUN" if dry_run else "COMPLETED",
                        "new_mappings": len(additions),
                        "files_written": len(files),
                    }
                )
            )
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("verify-news")
def verify_news(
    symbols: Annotated[str, typer.Option("--symbols")] = "AAPL,MSFT,NVDA",
    config_path: Annotated[
        Path, typer.Option("--config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/news.yaml",
) -> None:
    try:
        with pipeline_lock(get_settings().resolved_data_dir):
            requested = _parse_symbols(symbols)
            if len(set(requested)) > 3:
                raise typer.BadParameter("live verification is limited to three symbols")
            settings = get_settings()
            repository = ParquetRepository(settings.resolved_data_dir)
            config = load_news_source_settings(config_path)
            ready = check_sources(
                settings, config, repository, requested, cutoff_utc=datetime.now(UTC)
            )
            end = datetime.now(UTC)
            report, path = build_news_service(settings, config, repository).run(
                requested, start_utc=end - timedelta(hours=config.risk.lookback_hours), end_utc=end
            )
            outcomes = set(report.coverage_results.values())
            verification = (
                "SUCCESS"
                if outcomes and outcomes <= {"SUCCESS", "EMPTY"}
                else ("UNAVAILABLE" if outcomes == {"UNAVAILABLE"} else "PARTIAL")
            )
            result = report.to_dict() | {
                "readiness": ready,
                "report_path": str(path),
                "verification": verification,
            }
            typer.echo(json.dumps(result, indent=2))
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None


@data_app.command("update-daily")
def update_daily(
    as_of: Annotated[datetime | None, typer.Option("--date")] = None,
    manual_news: Annotated[
        bool,
        typer.Option("--manual-news", help="Skip news APIs and export a manual research package."),
    ] = False,
    replay: Annotated[
        bool, typer.Option("--replay", help="Historical replay; skip network acquisition.")
    ] = False,
    retry: Annotated[
        bool,
        typer.Option("--retry", help="Retry the current request with new acquisition attempt IDs."),
    ] = False,
    refresh_window: Annotated[
        datetime | None,
        typer.Option(
            "--refresh-window",
            formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"],
        ),
    ] = None,
    universe: Annotated[
        list[Path] | None, typer.Option("--universe", exists=True, dir_okay=False)
    ] = None,
    price_config: Annotated[
        Path, typer.Option("--price-config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/prices.yaml",
    news_config: Annotated[
        Path, typer.Option("--news-config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/sources/news.yaml",
) -> None:
    result = run_daily_pipeline(
        get_settings(),
        signal_session=as_of.date() if as_of else None,
        mode="replay" if replay else "live",
        universe_paths=tuple(universe) if universe else None,
        price_config_path=price_config,
        news_config_path=news_config,
        refresh_window=_ensure_utc(refresh_window) if refresh_window else None,
        retry=retry,
        manual_news=manual_news,
    )
    typer.echo(json.dumps(result, indent=2, default=str))
    if result["status"] in {"BLOCKED", "FAILED"}:
        raise typer.Exit(2)


@data_app.command("news-risk")
def news_risk(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated symbols to assess."),
    ],
    cutoff: Annotated[
        datetime,
        typer.Option("--cutoff", help="UTC point-in-time cutoff."),
    ],
    config_path: Annotated[
        Path,
        typer.Option(
            "--config",
            exists=True,
            dir_okay=False,
            help="Validated news-source YAML configuration.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
) -> None:
    """Show point-in-time news risk and traceable veto references."""
    requested = _parse_symbols(symbols)
    source_settings = load_news_source_settings(config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    cutoff_utc = _ensure_utc(cutoff)
    with DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb",
        repository.daily_prices_root,
    ) as analytics:
        analytics.refresh_views()
        assessments = assess_news_risk(
            coverage=load_coverage(repository),
            symbols=requested,
            articles=analytics.query_news_articles(
                requested,
                cutoff_utc=cutoff_utc,
                lookback_hours=source_settings.risk.lookback_hours,
            ),
            events=analytics.query_company_events(
                requested,
                cutoff_utc=cutoff_utc,
                lookback_hours=source_settings.risk.lookback_hours,
            ),
            cutoff_utc=cutoff_utc,
            lookback_hours=source_settings.risk.lookback_hours,
        )
    typer.echo(
        json.dumps(
            {
                "cutoff_utc": cutoff_utc.isoformat(),
                "lookback_hours": source_settings.risk.lookback_hours,
                "risk": {symbol: risk.to_dict() for symbol, risk in assessments.items()},
            },
            indent=2,
            sort_keys=True,
        )
    )


@strategy_app.command("scan")
def strategy_scan(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated symbols to scan."),
    ],
    as_of: Annotated[
        datetime,
        typer.Option("--date", help="Signal session in YYYY-MM-DD form."),
    ],
    config_path: Annotated[
        Path,
        typer.Option(
            "--config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    news_risk: Annotated[
        bool,
        typer.Option("--news-risk/--no-news-risk", help="Apply Phase 4 news vetoes."),
    ] = True,
    news_config_path: Annotated[
        Path,
        typer.Option(
            "--news-config",
            exists=True,
            dir_okay=False,
            help="News-source YAML used for risk lookback settings.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
) -> None:
    """Scan one historical or current completed session."""
    requested = _parse_symbols(symbols)
    news_source_settings = load_news_source_settings(news_config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    signals = scan_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        symbols=requested,
        as_of=as_of.date(),
        config=load_buy_the_dip_config(config_path),
        include_news_risk=news_risk,
        news_lookback_hours=news_source_settings.risk.lookback_hours,
    )
    typer.echo(json.dumps({"date": as_of.date().isoformat(), "signals": signals}, indent=2))


@strategy_app.command("panic-scan")
def strategy_panic_scan(
    as_of: Annotated[datetime, typer.Option("--as-of", help="Signal session, YYYY-MM-DD.")],
    universe: Annotated[
        str,
        typer.Option("--universe", help="daily (ETFs + daily watchlist stocks), etf, A or B."),
    ] = "daily",
) -> None:
    """Simulated panic re-entry state on one session (full-history replay; JSON on stdout)."""
    from quant_system.decision.panic_scan import daily_stock_themes, run_panic_scan

    kind = universe if universe in ("daily", "etf") else universe.upper()
    if kind not in ("daily", "etf", "A", "B"):
        raise typer.BadParameter("--universe must be daily, etf, A or B")
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    day = as_of.date()
    stocks: dict[str, str | None] = {}
    if kind == "daily":
        stocks = daily_stock_themes(
            load_daily_digest_config().universe_paths,
            as_of=day,
            resolver=LifecycleResolver.from_repository(repository),
        )
    elif kind in ("A", "B"):
        core = load_backtest_core_config(sector_map=load_sector_signal_map())
        stocks = {m.symbol: None for m in core.symbols if m.basket == kind}
    scan = run_panic_scan(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        as_of=day,
        stocks=stocks,
        include_etfs=kind in ("daily", "etf"),
    )
    typer.echo(json.dumps(scan, indent=2, sort_keys=True))


@backtest_app.command("daily-scan")
def backtest_daily_scan(
    start: Annotated[datetime, typer.Option("--start", help="First date, including holidays.")],
    end: Annotated[datetime, typer.Option("--end", help="Last completed evaluation date.")],
) -> None:
    """Replay all watchlists; export scores and outcome labels with conservative no-fill."""
    settings = get_settings()
    summary = run_daily_scan_research(
        repository=ParquetRepository(settings.resolved_data_dir),
        database_path=settings.resolved_data_dir / "db" / "daily_scan_research.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "backtests",
        start=start.date(),
        end=end.date(),
        strategy_config=load_buy_the_dip_config(
            PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml"
        ),
        digest_config=load_daily_digest_config(),
        progress=lambda message: typer.echo(message, err=True),
    )
    typer.echo(json.dumps(summary, ensure_ascii=False, indent=2))


@backtest_app.command("levels-validation")
def backtest_levels_validation(
    basket: Annotated[str, typer.Option("--basket", help="Backtest basket: A or B.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    start: Annotated[datetime | None, typer.Option("--start")] = None,
    end: Annotated[datetime | None, typer.Option("--end")] = None,
) -> None:
    """Check whether the support/resistance level table holds better than controls."""
    basket = basket.upper()
    if basket not in ("A", "B"):
        raise typer.BadParameter("--basket must be A or B")
    settings = get_settings()
    data_dir = settings.resolved_data_dir
    manifest = json.loads(
        (data_dir / "research" / "price_snapshots" / snapshot / "manifest.json").read_text()
    )
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    members = [m for m in core.symbols if m.basket == basket]
    symbols = tuple(
        dict.fromkeys(
            [m.symbol for m in members] + [sector_map.signal_etf(m.sector) for m in members]
        )
    )
    first = start.date() if start else date(2010, 1, 1)
    last = end.date() if end else date.fromisoformat(manifest["end"])
    repository = ParquetRepository(data_dir)
    features = load_feature_history(
        repository=repository,
        database_path=data_dir / "db" / "levels_validation.duckdb",
        symbols=symbols,
        benchmark_symbol="QQQ",
        start=first,
        end=last,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    report, out_dir = run_levels_validation(
        basket=basket,
        snapshot_run_id=snapshot,
        features=prepare_features(features, symbols),
        symbols=symbols,
        cfg=load_levels_config(PROJECT_ROOT / "configs" / "strategy" / "levels.yaml"),
        data_dir=data_dir,
        start=first,
        end=last,
        progress=lambda message: typer.echo(message, err=True),
    )
    typer.echo(json.dumps({"verdict": report["checkpoint_2b"], "report": str(out_dir)}, indent=2))


@backtest_app.command("exit-study")
def backtest_exit_study(
    snapshot_run_id: Annotated[str, typer.Option("--snapshot-run-id", help="Price snapshot id.")],
    period: Annotated[str, typer.Option("--period", help="Only dev is implemented.")] = "dev",
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", help="Default: data/reports/exit_study/<snapshot-run-id>/."),
    ] = None,
) -> None:
    """R1.2 exit study on the dev period (entries 2010-03-01..2019-12-31, bars to 2020-12-31)."""
    if period != "dev":
        raise typer.BadParameter("only --period dev is implemented")
    settings = get_settings()
    data_dir = settings.resolved_data_dir
    manifest_path = data_dir / "research" / "price_snapshots" / snapshot_run_id / "manifest.json"
    if not manifest_path.exists():
        raise typer.BadParameter(f"unknown snapshot: {snapshot_run_id}")
    rotation = load_rotation_config()
    core = load_backtest_core_config(sector_map=load_sector_signal_map())
    members = [(m.symbol, m.sector, m.basket) for m in core.symbols]
    populations = study_populations(rotation, members)
    symbols = tuple(dict.fromkeys(s for members in populations.values() for s in members))
    features = load_feature_history(
        repository=ParquetRepository(data_dir),
        database_path=data_dir / "db" / "exit_study.duckdb",
        symbols=symbols,
        benchmark_symbol="SPY",
        start=DEV_ENTRY_START,
        end=DEV_DATA_END,
        warmup_calendar_days=6000,
        snapshot_run_id=snapshot_run_id,
        critical_gap_policy="block_session",
    )
    report, trades = run_exit_study(
        features,
        populations,
        StudyParams.from_config(rotation),
        snapshot_run_id,
        meta={"rotation_version": rotation.version, "core_version": core.version},
        progress=lambda message: typer.echo(message, err=True),
    )
    out_dir = output_dir or data_dir / "reports" / "exit_study" / snapshot_run_id
    write_report(report, trades, out_dir)
    typer.echo(
        json.dumps(
            {
                "chosen": report["selection"]["chosen"],
                "multiple_comparisons": report["meta"]["multiple_comparisons"],
                "report": str(out_dir),
            },
            indent=2,
        )
    )


@backtest_app.command("data-gate")
def backtest_data_gate(
    snapshot_run_id: Annotated[str, typer.Option("--snapshot-run-id", help="Price snapshot id.")],
) -> None:
    """R0 data checks and raw-vs-snapshot seam check; no strategy returns."""
    data_dir = get_settings().resolved_data_dir
    try:
        report = run_data_gate(
            ParquetRepository(data_dir),
            data_dir / "db" / "data_gate.duckdb",
            snapshot_run_id,
            load_rotation_config(),
        )
    except (ValueError, FileNotFoundError) as error:
        typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": [str(error)]}))
        raise typer.Exit(2) from None
    out_dir = data_dir / "reports" / "data_gate" / snapshot_run_id
    write_data_gate(report, out_dir)
    typer.echo(
        json.dumps(
            {
                "g2_kept": report["g2"]["kept"],
                "live_input_path": report["seam"]["live_input_path"],
                "differing_sessions": report["seam"]["differing_sessions"],
                "split_check_passed": all(c["passed"] for c in report["split_check"].values()),
                "report": str(out_dir),
            },
            indent=2,
        )
    )


@backtest_app.command("gate-check")
def backtest_gate_check(
    snapshot_run_id: Annotated[str, typer.Option("--snapshot-run-id", help="Price snapshot id.")],
) -> None:
    """Market-gate check on the dev period; prints only where the report was written."""
    data_dir = get_settings().resolved_data_dir
    out_dir = data_dir / "reports" / "gate_check" / snapshot_run_id
    try:
        if (out_dir / "report.json").exists():
            raise ValueError(f"report already exists, rename it as a backup first: {out_dir}")
        rotation = load_rotation_config()
        report = run_gate_check(
            ParquetRepository(data_dir),
            snapshot_run_id,
            rotation,
            StudyParams.from_config(rotation),
        )
    except (ValueError, FileNotFoundError) as error:
        typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": [str(error)]}))
        raise typer.Exit(2) from None
    write_gate_check(report, out_dir)
    typer.echo(str(out_dir))


@backtest_app.command("tier-account")
def backtest_tier_account(
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    tbill_snapshot: Annotated[
        str, typer.Option("--tbill-snapshot", help="Snapshot run_id holding ^IRX.")
    ],
    basket: Annotated[str, typer.Option("--basket", help="A, B or AB.")] = "AB",
    seeds: Annotated[int, typer.Option("--seeds", min=1)] = 20,
    output_dir: Annotated[
        Path | None,
        typer.Option("--output-dir", help="Default: data/reports/tier_account/<run-id>/."),
    ] = None,
) -> None:
    """Risk tiers: index base plus stock entries, simulated as one account."""
    basket = basket.upper()
    if basket not in ("A", "B", "AB"):
        raise typer.BadParameter("--basket must be A, B or AB")
    data_dir = get_settings().resolved_data_dir
    try:
        report = run_tier_account(
            ParquetRepository(data_dir),
            data_dir / "db" / "signals_backtest.duckdb",
            snapshot,
            tbill_snapshot,
            basket=basket,
            seeds=seeds,
        )
    except PriceDataBlocked as error:
        reasons = error.report.get("blocked_reasons", ["blocked"])
        typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": reasons}))
        raise typer.Exit(2) from None
    except (ValueError, FileNotFoundError) as error:
        typer.echo(json.dumps({"status": "BLOCKED", "blocked_reasons": [str(error)]}))
        raise typer.Exit(2) from None
    out_dir = output_dir or data_dir / "reports" / "tier_account" / report["run_id"]
    write_tier_account(report, out_dir)
    typer.echo(json.dumps({"run_id": report["run_id"], "report": str(out_dir)}, indent=2))


@backtest_app.command("signals")
def backtest_signals(
    strategy: Annotated[str, typer.Option("--strategy", help="trend_pullback or buy_the_dip.")],
    basket: Annotated[str, typer.Option("--basket", help="Backtest basket: A or B.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    exits: Annotated[str, typer.Option("--exits", help="common or native.")] = "common",
    start: Annotated[datetime | None, typer.Option("--start")] = None,
    end: Annotated[datetime | None, typer.Option("--end")] = None,
    assistant_rules: Annotated[
        bool,
        typer.Option(
            "--assistant-rules",
            help="Trail only moves up, open trades block no signal; forces native exits.",
        ),
    ] = False,
) -> None:
    """Compare single-entry signal outcomes of trend_pullback and buy_the_dip (Phase 3.8)."""
    basket = basket.upper()
    if basket not in ("A", "B"):
        raise typer.BadParameter("--basket must be A or B")
    if strategy not in STRATEGIES:
        raise typer.BadParameter(f"--strategy must be one of {STRATEGIES}")
    if exits not in ("common", "native"):
        raise typer.BadParameter("--exits must be common or native")
    if assistant_rules:
        if strategy != "trend_pullback":
            raise typer.BadParameter("--assistant-rules supports trend_pullback only")
        exits = "native"
    if strategy == "buy_the_dip" and exits != "common":
        raise typer.BadParameter("buy_the_dip supports --exits common only")
    data_dir = get_settings().resolved_data_dir
    manifest = json.loads(
        (data_dir / "research" / "price_snapshots" / snapshot / "manifest.json").read_text()
    )
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    members = [m for m in core.symbols if m.basket == basket]
    symbols = tuple(
        dict.fromkeys(
            [m.symbol for m in members]
            + [sector_map.signal_etf(m.sector) for m in members]
            + ["QQQ", "SPY", "^VIX"]
        )
    )
    first = start.date() if start else date(2010, 3, 1)
    last = end.date() if end else date.fromisoformat(manifest["end"])
    features = load_feature_history(
        repository=ParquetRepository(data_dir),
        database_path=data_dir / "db" / "signals_backtest.duckdb",
        symbols=symbols,
        benchmark_symbol="QQQ",
        start=first,
        end=last,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    report, out_dir = run_signal_comparison(
        strategy=strategy,
        exits=exits,
        basket=basket,
        snapshot_run_id=snapshot,
        features=features,
        cfg=load_ratchet_trend_pullback_config()
        if assistant_rules
        else load_trend_pullback_config(
            PROJECT_ROOT / "configs" / "strategy" / "trend_pullback.yaml"
        ),
        suppress_open=not assistant_rules,
        core=core,
        sector_map=sector_map,
        data_dir=data_dir,
        start=first,
        end=last,
        progress=lambda message: typer.echo(message, err=True),
    )
    typer.echo(
        json.dumps(
            {"run_id": report["run_id"], "signals": report["signals"], "report": str(out_dir)},
            indent=2,
        )
    )


@backtest_app.command("tp-diagnostics")
def backtest_tp_diagnostics(
    basket: Annotated[str, typer.Option("--basket", help="Backtest basket: A or B.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
) -> None:
    """Development-period (2010-03..2020-12) trend_pullback diagnostics (Phase 3b step 1)."""
    basket = basket.upper()
    if basket not in ("A", "B"):
        raise typer.BadParameter("--basket must be A or B")
    data_dir = get_settings().resolved_data_dir
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    members = [m for m in core.symbols if m.basket == basket]
    symbols = tuple(
        dict.fromkeys(
            [m.symbol for m in members]
            + [sector_map.signal_etf(m.sector) for m in members]
            + ["QQQ", "SPY", "^VIX"]
        )
    )
    features = load_feature_history(
        repository=ParquetRepository(data_dir),
        database_path=data_dir / "db" / "signals_backtest.duckdb",
        symbols=symbols,
        benchmark_symbol="QQQ",
        start=DEV_START,
        end=LOAD_END,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    report, out_dir = run_diagnostics(
        basket=basket,
        snapshot_run_id=snapshot,
        features=features,
        cfg=load_trend_pullback_config(
            PROJECT_ROOT / "configs" / "strategy" / "trend_pullback.yaml"
        ),
        core=core,
        sector_map=sector_map,
        data_dir=data_dir,
        progress=lambda message: typer.echo(message, err=True),
    )
    typer.echo(
        json.dumps(
            {"run_id": report["run_id"], "fills": report["fills"], "report": str(out_dir)},
            indent=2,
        )
    )


def _panic_universe(universe: str, sector_map, core) -> tuple[tuple[str, ...], dict, dict]:
    """(symbols, signal_map, sector_of) for the etf / A / B panic and routed backtests."""
    if universe == "etf":
        symbols = tuple(
            dict.fromkeys(("SOXX", "QQQ", "SPY", *sector_map.sector_signal_etf.values()))
        )
        signal_map = {s: ("QQQ" if s == "SPY" else s) for s in symbols}
        sector_of = {s: s for s in symbols}
        sector_of.update({v: k for k, v in sector_map.sector_signal_etf.items()})
        sector_of.update({"QQQ": "index", "SPY": "index"})
    else:
        members = [m for m in core.symbols if m.basket == universe]
        symbols = tuple(m.symbol for m in members)
        signal_map = {
            s: resolve_signal_etf(s, None, sector_map=sector_map, core=core) for s in symbols
        }
        sector_of = {m.symbol: m.sector for m in members}
    return symbols, signal_map, sector_of


@backtest_app.command("panic-reentry")
def backtest_panic_reentry(
    universe: Annotated[str, typer.Option("--universe", help="etf, A or B.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    start: Annotated[datetime | None, typer.Option("--start")] = None,
    end: Annotated[datetime | None, typer.Option("--end")] = None,
    batch_pcts: Annotated[
        str | None, typer.Option("--batch-pcts", help="Override, e.g. 0.3,0.3,0.4.")
    ] = None,
    rearm_cooldown: Annotated[
        str | None,
        typer.Option("--rearm-cooldown", help="Sessions (int) or none; default from the config."),
    ] = None,
    compare_to: Annotated[
        Path | None,
        typer.Option("--compare-to", exists=True, file_okay=False, help="Older report directory."),
    ] = None,
) -> None:
    """Panic re-entry backtest and checkpoint-5 report (Phase 5.4)."""
    universe = universe if universe == "etf" else universe.upper()
    if universe not in ("etf", "A", "B"):
        raise typer.BadParameter("--universe must be etf, A or B")
    cfg_path = PROJECT_ROOT / "configs" / "strategy" / "panic_reentry.yaml"
    cfg = load_panic_reentry_config(cfg_path)
    overrides: dict = {}
    if batch_pcts:
        pcts = tuple(float(x) for x in batch_pcts.split(","))
        if len(pcts) != 3 or min(pcts) < 0 or abs(sum(pcts) - 1.0) > 1e-9:
            raise typer.BadParameter("--batch-pcts needs three non-negative numbers summing to 1")
        cfg = cfg.model_copy(update={"batch_pcts": pcts})
    if rearm_cooldown is not None:
        text = rearm_cooldown.strip().lower()
        msg = "--rearm-cooldown must be a positive integer or none"
        try:
            value = None if text == "none" else int(text)
        except ValueError:
            raise typer.BadParameter(msg) from None
        if value is not None and value < 1:
            raise typer.BadParameter(msg)
        cfg = cfg.model_copy(update={"rearm_cooldown": value})
        overrides["rearm_cooldown"] = value
    data_dir = get_settings().resolved_data_dir
    manifest = json.loads(
        (data_dir / "research" / "price_snapshots" / snapshot / "manifest.json").read_text()
    )
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    symbols, signal_map, sector_of = _panic_universe(universe, sector_map, core)
    load = tuple(dict.fromkeys((*symbols, *signal_map.values(), "QQQ", "SPY", "^VIX")))
    first = start.date() if start else FULL_HISTORY_START
    last = end.date() if end else date.fromisoformat(manifest["end"])
    repository = ParquetRepository(data_dir)
    features = load_feature_history(
        repository=repository,
        database_path=data_dir / "db" / "panic_backtest.duckdb",
        symbols=load,
        benchmark_symbol="QQQ",
        start=first,
        end=last,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    earnings = (
        {}
        if universe == "etf"
        else {s: load_earnings_events(repository, s) for s in symbols}
    )
    report, out_dir = run_panic_report(
        universe=universe, snapshot_run_id=snapshot, features=features, cfg=cfg,
        cfg_path=cfg_path, symbols=symbols, signal_map=signal_map, sector_of=sector_of,
        earnings=earnings, data_dir=data_dir, start=first, end=last, compare_to=compare_to,
        overrides=overrides,
        progress=lambda message: typer.echo(message, err=True),
    )  # fmt: skip
    if report["data_warning"]:
        typer.secho(
            f"!!! WARNING: {report['data_warning']}", fg=typer.colors.RED, bold=True, err=True
        )
    typer.echo(
        json.dumps(
            {"run_id": report["run_id"], "episodes": report["summary"]["episodes"],
             "report": str(out_dir)},
            indent=2,
        )
    )


@backtest_app.command("panic-sensitivity")
def backtest_panic_sensitivity(
    universe: Annotated[str, typer.Option("--universe", help="etf only.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    start: Annotated[datetime | None, typer.Option("--start")] = None,
    end: Annotated[datetime | None, typer.Option("--end")] = None,
) -> None:
    """One-at-a-time panic re-entry sensitivity and per-period report (descriptive only)."""
    from quant_system.backtest.panic_sensitivity import run_panic_sensitivity

    if universe != "etf":
        raise typer.BadParameter("--universe must be etf")
    cfg_path = PROJECT_ROOT / "configs" / "strategy" / "panic_reentry.yaml"
    cfg = load_panic_reentry_config(cfg_path)
    data_dir = get_settings().resolved_data_dir
    manifest = json.loads(
        (data_dir / "research" / "price_snapshots" / snapshot / "manifest.json").read_text()
    )
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    symbols, signal_map, _ = _panic_universe(universe, sector_map, core)
    load = tuple(dict.fromkeys((*symbols, *signal_map.values(), "QQQ", "SPY", "^VIX")))
    first = start.date() if start else FULL_HISTORY_START
    last = end.date() if end else date.fromisoformat(manifest["end"])
    features = load_feature_history(
        repository=ParquetRepository(data_dir),
        database_path=data_dir / "db" / "panic_backtest.duckdb",
        symbols=load,
        benchmark_symbol="QQQ",
        start=first,
        end=last,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    report, out_dir = run_panic_sensitivity(
        universe=universe, snapshot_run_id=snapshot, features=features, cfg=cfg,
        cfg_path=cfg_path, symbols=symbols, signal_map=signal_map, data_dir=data_dir,
        start=first, end=last, progress=lambda m: typer.echo(m, err=True),
    )  # fmt: skip
    typer.echo(json.dumps({"run_id": report["run_id"], "variants": report["n_variants"],
                           "elapsed_seconds": report["elapsed_seconds"], "report": str(out_dir)}))


@backtest_app.command("routed")
def backtest_routed(
    universe: Annotated[str, typer.Option("--universe", help="etf, A or B.")],
    snapshot: Annotated[str, typer.Option("--snapshot", help="Price snapshot run_id.")],
    start: Annotated[
        datetime | None,
        typer.Option("--start", help="Only trims the report; the replay starts at 2010-03-01."),
    ] = None,
    end: Annotated[datetime | None, typer.Option("--end")] = None,
) -> None:
    """Routed portfolio backtest: panic_reentry in panic windows, else buy_the_dip."""
    universe = universe if universe == "etf" else universe.upper()
    if universe not in ("etf", "A", "B"):
        raise typer.BadParameter("--universe must be etf, A or B")
    data_dir = get_settings().resolved_data_dir
    manifest = json.loads(
        (data_dir / "research" / "price_snapshots" / snapshot / "manifest.json").read_text()
    )
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    symbols, signal_map, _ = _panic_universe(universe, sector_map, core)
    load = tuple(dict.fromkeys((*symbols, *signal_map.values(), "QQQ", "SPY", "^VIX")))
    last = end.date() if end else date.fromisoformat(manifest["end"])
    repository = ParquetRepository(data_dir)
    features = load_feature_history(
        repository=repository,
        database_path=data_dir / "db" / "routed_backtest.duckdb",
        symbols=load,
        benchmark_symbol="QQQ",
        start=FULL_HISTORY_START,
        end=last,
        snapshot_run_id=snapshot,
        critical_gap_policy="block_session",
    )
    earnings = (
        {} if universe == "etf" else {s: load_earnings_events(repository, s) for s in symbols}
    )
    report, out_dir = run_routed_report(
        universe=universe, snapshot_run_id=snapshot, features=features,
        panic_cfg=load_panic_reentry_config(PROJECT_ROOT / "configs/strategy/panic_reentry.yaml"),
        exec_cfg=load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback.yaml"),
        symbols=symbols, signal_map=signal_map, earnings=earnings, data_dir=data_dir, end=last,
        start=start.date() if start else FULL_HISTORY_START,
        progress=lambda message: typer.echo(message, err=True),
    )  # fmt: skip
    if report["data_warning"]:
        typer.secho(
            f"!!! WARNING: {report['data_warning']}", fg=typer.colors.RED, bold=True, err=True
        )
    typer.echo(
        json.dumps(
            {"run_id": report["run_id"], "by_mode": {
                m: v["entered"] for m, v in report["by_mode"].items()},
             "report": str(out_dir)},
            indent=2,
        )
    )


@backtest_app.command("run")
def backtest_run(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated current-snapshot universe."),
    ],
    start: Annotated[datetime, typer.Option("--start", help="First signal session.")],
    end: Annotated[datetime, typer.Option("--end", help="Last evaluation session.")],
    stress: Annotated[
        bool,
        typer.Option("--stress", help="Run the fixed pessimistic robustness grid."),
    ] = False,
    config_path: Annotated[
        Path,
        typer.Option(
            "--config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
) -> None:
    """Run a cash-aware daily-bar portfolio backtest."""
    requested = _parse_symbols(symbols)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    summary, _artifacts = run_backtest_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "backtests",
        symbols=requested,
        start=start.date(),
        end=end.date(),
        config=load_buy_the_dip_config(config_path),
        include_stress=stress,
    )
    typer.echo(json.dumps(summary, indent=2, sort_keys=True))


@model_app.command("ridge-baseline")
def model_ridge_baseline(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated current-snapshot universe."),
    ],
    start: Annotated[datetime, typer.Option("--start", help="First signal session.")],
    end: Annotated[datetime, typer.Option("--end", help="Last evaluation session.")],
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge baseline model YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ridge_baseline.yaml",
) -> None:
    """Run purged walk-forward Ridge validation on rules-approved candidates."""
    requested = _parse_symbols(symbols)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    result = run_ridge_baseline_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "models",
        symbols=requested,
        start=start.date(),
        end=end.date(),
        strategy_config=load_buy_the_dip_config(strategy_config_path),
        model_settings=load_ridge_baseline_settings(model_config_path),
    )
    typer.echo(json.dumps(result.summary, indent=2, sort_keys=True))


@model_app.command("ranking-baseline")
def model_ranking_baseline(
    symbols: Annotated[
        str,
        typer.Option("--symbols", help="Comma-separated current-snapshot universe."),
    ],
    start: Annotated[datetime, typer.Option("--start", help="First signal session.")],
    end: Annotated[datetime, typer.Option("--end", help="Last evaluation session.")],
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge + LightGBM ranking baseline YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ranking_baseline.yaml",
) -> None:
    """Compare rules-only candidates, Ridge, and conservative LightGBM."""
    requested = _parse_symbols(symbols)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    result = run_ranking_baseline_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        operations_database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
        report_root=settings.resolved_data_dir / "reports" / "models",
        symbols=requested,
        start=start.date(),
        end=end.date(),
        strategy_config=load_buy_the_dip_config(strategy_config_path),
        model_settings=load_ranking_baseline_settings(model_config_path),
    )
    typer.echo(json.dumps(result.summary, indent=2, sort_keys=True))


@decision_app.command("tier-forward")
def decision_tier_forward() -> None:
    """Show the simulated risk-tier record (read-only; not your account)."""
    path = get_settings().resolved_data_dir / "db" / "operations.sqlite"
    record = tier_forward_summary(path) or {"series_start": None, "sessions": 0}
    typer.echo(json.dumps(record, indent=2, ensure_ascii=False))


@decision_app.command("premarket")
def decision_premarket(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Signal session in YYYY-MM-DD form. Defaults to latest completed NYSE session.",
        ),
    ] = None,
    ai_universe_path: Annotated[
        Path,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="AI alpha watchlist YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_watchlist.yaml",
    hedge_universe_path: Annotated[
        Path,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "hedge_overlay.yaml",
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    news_risk: Annotated[
        bool,
        typer.Option("--news-risk/--no-news-risk", help="Apply Phase 4 news vetoes."),
    ] = True,
    news_config_path: Annotated[
        Path,
        typer.Option(
            "--news-config",
            exists=True,
            dir_okay=False,
            help="News-source YAML used for risk lookback settings.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
    calibration: Annotated[
        bool,
        typer.Option(
            "--calibration/--no-calibration",
            help="Attach read-only hierarchy and tiered-candidate calibration context.",
        ),
    ] = True,
    benchmark_path: Annotated[
        Path,
        typer.Option(
            "--benchmarks",
            exists=True,
            dir_okay=False,
            help="Benchmark ETF YAML used by calibration context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "benchmarks.yaml",
    model_ranking: Annotated[
        bool,
        typer.Option(
            "--model-ranking/--no-model-ranking",
            help="Attach read-only LightGBM rank context without changing actions.",
        ),
    ] = True,
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge + LightGBM ranking YAML used for daily rank context.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ranking_baseline.yaml",
    news_cutoff: Annotated[
        datetime | None,
        typer.Option(
            "--news-cutoff",
            formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"],
            help="Explicit UTC forward news cutoff; defaults to historical price cutoff.",
        ),
    ] = None,
) -> None:
    """Generate JSON, CSV, and Markdown artifacts for the premarket plan."""
    signal_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    news_source_settings = load_news_source_settings(news_config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_premarket_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        universe_paths=(ai_universe_path, hedge_universe_path),
        signal_session=signal_session,
        config=load_buy_the_dip_config(strategy_config_path),
        include_news_risk=news_risk,
        news_lookback_hours=news_source_settings.risk.lookback_hours,
        news_cutoff_utc=_ensure_utc(news_cutoff) if news_cutoff else None,
        include_calibration=calibration,
        benchmark_path=benchmark_path,
        include_model_ranking=model_ranking,
        model_settings=load_ranking_baseline_settings(model_config_path) if model_ranking else None,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("satellite")
def decision_satellite(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Satellite scan signal session in YYYY-MM-DD form.",
        ),
    ] = None,
    satellite_universe_path: Annotated[
        Path,
        typer.Option(
            "--satellite-universe",
            exists=True,
            dir_okay=False,
            help="AI satellite watchlist YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_satellite_watchlist.yaml",
    ai_universe_path: Annotated[
        Path,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="Core AI alpha watchlist YAML used for context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_watchlist.yaml",
    hedge_universe_path: Annotated[
        Path,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML used for context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "hedge_overlay.yaml",
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    news_risk: Annotated[
        bool,
        typer.Option("--news-risk/--no-news-risk", help="Apply Phase 4 news vetoes."),
    ] = True,
    news_config_path: Annotated[
        Path,
        typer.Option(
            "--news-config",
            exists=True,
            dir_okay=False,
            help="News-source YAML used for risk lookback settings.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
    calibration: Annotated[
        bool,
        typer.Option(
            "--calibration/--no-calibration",
            help="Attach read-only hierarchy and tiered-candidate calibration context.",
        ),
    ] = True,
    benchmark_path: Annotated[
        Path,
        typer.Option(
            "--benchmarks",
            exists=True,
            dir_okay=False,
            help="Benchmark ETF YAML used by calibration context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "benchmarks.yaml",
    model_ranking: Annotated[
        bool,
        typer.Option(
            "--model-ranking/--no-model-ranking",
            help="Attach read-only LightGBM rank context without changing actions.",
        ),
    ] = True,
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge + LightGBM ranking YAML used for daily rank context.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ranking_baseline.yaml",
    news_cutoff: Annotated[
        datetime | None,
        typer.Option(
            "--news-cutoff",
            formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"],
            help="Explicit UTC forward news cutoff; defaults to historical price cutoff.",
        ),
    ] = None,
) -> None:
    """Generate a separate AI satellite scan without widening the core watchlist."""
    signal_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    news_source_settings = load_news_source_settings(news_config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_premarket_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        universe_paths=(satellite_universe_path,),
        calibration_universe_paths=(
            ai_universe_path,
            satellite_universe_path,
            hedge_universe_path,
        ),
        signal_session=signal_session,
        config=load_buy_the_dip_config(strategy_config_path),
        include_news_risk=news_risk,
        news_lookback_hours=news_source_settings.risk.lookback_hours,
        news_cutoff_utc=_ensure_utc(news_cutoff) if news_cutoff else None,
        include_calibration=calibration,
        benchmark_path=benchmark_path,
        include_model_ranking=model_ranking,
        model_settings=load_ranking_baseline_settings(model_config_path) if model_ranking else None,
        report_stem="satellite",
        report_title="AI Satellite Scan",
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("research-list")
def decision_research_list(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Research-list signal session in YYYY-MM-DD form.",
        ),
    ] = None,
    ai_universe_path: Annotated[
        Path,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="AI alpha watchlist YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_watchlist.yaml",
    hedge_universe_path: Annotated[
        Path,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "hedge_overlay.yaml",
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    news_risk: Annotated[
        bool,
        typer.Option("--news-risk/--no-news-risk", help="Apply Phase 4 news vetoes."),
    ] = True,
    news_config_path: Annotated[
        Path,
        typer.Option(
            "--news-config",
            exists=True,
            dir_okay=False,
            help="News-source YAML used for risk lookback settings.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
    benchmark_path: Annotated[
        Path,
        typer.Option(
            "--benchmarks",
            exists=True,
            dir_okay=False,
            help="Benchmark ETF YAML used by calibration context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "benchmarks.yaml",
    model_ranking: Annotated[
        bool,
        typer.Option(
            "--model-ranking/--no-model-ranking",
            help="Attach read-only LightGBM rank context without changing actions.",
        ),
    ] = True,
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge + LightGBM ranking YAML used for daily rank context.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ranking_baseline.yaml",
    max_symbols: Annotated[
        int,
        typer.Option("--max-symbols", min=1, max=50, help="Maximum research symbols."),
    ] = 20,
    news_summary_days: Annotated[
        int,
        typer.Option("--news-days", min=1, max=30, help="News prompt lookback days."),
    ] = 7,
    news_cutoff: Annotated[
        datetime | None,
        typer.Option(
            "--news-cutoff",
            formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"],
            help="Explicit UTC forward news cutoff; defaults to historical price cutoff.",
        ),
    ] = None,
) -> None:
    """Generate a wider manual research list and copy/paste news prompt."""
    signal_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    news_source_settings = load_news_source_settings(news_config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_research_list_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        universe_paths=(ai_universe_path, hedge_universe_path),
        signal_session=signal_session,
        config=load_buy_the_dip_config(strategy_config_path),
        include_news_risk=news_risk,
        news_lookback_hours=news_source_settings.risk.lookback_hours,
        news_cutoff_utc=_ensure_utc(news_cutoff) if news_cutoff else None,
        benchmark_path=benchmark_path,
        include_model_ranking=model_ranking,
        model_settings=load_ranking_baseline_settings(model_config_path) if model_ranking else None,
        max_symbols=max_symbols,
        news_summary_days=news_summary_days,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@data_app.command("import-cnn")
def data_import_cnn(
    source_path: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
) -> None:
    """Append a sourced CNN transcription with actual local import availability."""
    from quant_system.ingestion.market_context import import_manual_cnn

    settings = get_settings()
    try:
        if source_path.stat().st_size > 100_000:
            raise ValueError("manual CNN input exceeds 100 KB")
        with pipeline_lock(settings.resolved_data_dir):
            result = import_manual_cnn(
                json.loads(source_path.read_text(encoding="utf-8")),
                repository=ParquetRepository(settings.resolved_data_dir),
            )
    except (ValueError, OSError, PipelineBusy) as error:
        raise typer.BadParameter(f"manual CNN import rejected: {type(error).__name__}") from None
    typer.echo(json.dumps(result, indent=2, sort_keys=True))


@decision_app.command("daily-workbench")
def decision_daily_workbench(
    digest_config_path: Annotated[
        Path, typer.Option("--digest-config", exists=True, dir_okay=False)
    ] = PROJECT_ROOT / "configs/reports/daily_digest.yaml",
    manual_news: Annotated[
        bool, typer.Option("--manual-news", help="Export manual research; keep news unverified.")
    ] = False,
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Daily workbench signal session in YYYY-MM-DD form.",
        ),
    ] = None,
    ai_universe_path: Annotated[
        Path | None,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="AI alpha watchlist YAML.",
        ),
    ] = None,
    hedge_universe_path: Annotated[
        Path | None,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML.",
        ),
    ] = None,
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
    news_risk: Annotated[
        bool,
        typer.Option("--news-risk/--no-news-risk", help="Apply Phase 4 news vetoes."),
    ] = True,
    news_config_path: Annotated[
        Path,
        typer.Option(
            "--news-config",
            exists=True,
            dir_okay=False,
            help="News-source YAML used for risk lookback settings.",
        ),
    ] = PROJECT_ROOT / "configs" / "sources" / "news.yaml",
    benchmark_path: Annotated[
        Path,
        typer.Option(
            "--benchmarks",
            exists=True,
            dir_okay=False,
            help="Benchmark ETF YAML used by calibration context.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "benchmarks.yaml",
    model_ranking: Annotated[
        bool,
        typer.Option(
            "--model-ranking/--no-model-ranking",
            help="Attach read-only LightGBM rank context without changing actions.",
        ),
    ] = True,
    model_config_path: Annotated[
        Path,
        typer.Option(
            "--model-config",
            exists=True,
            dir_okay=False,
            help="Ridge + LightGBM ranking YAML used for daily rank context.",
        ),
    ] = PROJECT_ROOT / "configs" / "models" / "ranking_baseline.yaml",
    leverage_config_path: Annotated[
        Path,
        typer.Option(
            "--leverage-config",
            exists=True,
            dir_okay=False,
            help="Manual 2x overlay strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "leverage_overlay.yaml",
    leverage_universe_path: Annotated[
        Path,
        typer.Option(
            "--leverage-universe",
            exists=True,
            dir_okay=False,
            help="Manual 2x overlay universe YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "leverage_overlay_universe.yaml",
    max_research_symbols: Annotated[
        int,
        typer.Option("--max-research-symbols", min=1, max=50),
    ] = 20,
    news_summary_days: Annotated[
        int,
        typer.Option("--news-days", min=1, max=30, help="News prompt lookback days."),
    ] = 7,
    positions: Annotated[
        bool,
        typer.Option("--positions/--no-positions", help="Include manual position checks."),
    ] = True,
    news_cutoff: Annotated[
        datetime | None,
        typer.Option(
            "--news-cutoff",
            formats=["%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S"],
            help="Explicit UTC forward news cutoff; defaults to historical price cutoff.",
        ),
    ] = None,
) -> None:
    """Run premarket, research, 2x overlay, positions, and write daily_index."""
    signal_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    news_source_settings = load_news_source_settings(news_config_path)
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    from quant_system.universe.config import load_daily_digest_config

    digest_config = load_daily_digest_config(digest_config_path)
    universe_paths = digest_config.universe_paths
    if ai_universe_path is not None or hedge_universe_path is not None:
        universe_paths = (
            ai_universe_path or PROJECT_ROOT / "configs/universe/ai_watchlist.yaml",
            hedge_universe_path or PROJECT_ROOT / "configs/universe/hedge_overlay.yaml",
        )
    report, _artifacts = run_daily_workbench_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        operations_database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        signal_session=signal_session,
        universe_paths=universe_paths,
        digest_config=digest_config,
        strategy_config=load_buy_the_dip_config(strategy_config_path),
        include_news_risk=news_risk,
        news_lookback_hours=news_source_settings.risk.lookback_hours,
        news_cutoff_utc=_ensure_utc(news_cutoff) if news_cutoff else None,
        manual_news=manual_news,
        benchmark_path=benchmark_path,
        include_model_ranking=model_ranking,
        model_settings=load_ranking_baseline_settings(model_config_path) if model_ranking else None,
        leverage_config=load_leverage_overlay_config(leverage_config_path),
        leverage_universe=load_leverage_overlay_universe_config(leverage_universe_path),
        max_research_symbols=max_research_symbols,
        news_summary_days=news_summary_days,
        include_positions=positions,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("import-manual-research")
def decision_import_manual_research(
    package: Annotated[Path, typer.Option("--package", exists=True, dir_okay=False)],
    result: Annotated[Path, typer.Option("--result", exists=True, dir_okay=False)],
    reviewed_by: Annotated[
        str, typer.Option("--reviewed-by", help="Human source/provenance reviewer.")
    ],
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
) -> None:
    """Validate reviewed web research, append provenance and generate combined reports."""
    settings = get_settings()
    try:
        with pipeline_lock(settings.resolved_data_dir):
            output = import_manual_research(
                repository=ParquetRepository(settings.resolved_data_dir),
                database_path=settings.resolved_data_dir / "db/analytics.duckdb",
                report_root=settings.resolved_data_dir / "reports/daily",
                package_path=package,
                result_path=result,
                reviewed_by=reviewed_by,
                dry_run=dry_run,
            )
        typer.echo(json.dumps(output, indent=2))
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None
    except (ValueError, OSError, KeyError, TypeError) as error:
        typer.echo(
            json.dumps(
                {
                    "status": "REJECTED",
                    "error_type": type(error).__name__,
                    "reason": str(error)[:1000],
                }
            )
        )
        raise typer.Exit(2) from None


@decision_app.command("combine-manual-research")
def decision_combine_manual_research(
    package: Annotated[Path, typer.Option("--package", exists=True, dir_okay=False)],
    cutoff: Annotated[
        str | None, typer.Option("--cutoff", help="UTC knowledge cutoff; defaults to now.")
    ] = None,
) -> None:
    """Regenerate a research-only report from facts visible at the requested cutoff."""
    settings = get_settings()
    try:
        with pipeline_lock(settings.resolved_data_dir):
            output = combine_manual_research(
                repository=ParquetRepository(settings.resolved_data_dir),
                database_path=settings.resolved_data_dir / "db/analytics.duckdb",
                report_root=settings.resolved_data_dir / "reports/daily",
                package_path=package,
                cutoff_utc=_parse_cli_datetime(cutoff) if cutoff else None,
            )
        typer.echo(json.dumps({"status": "RESEARCH_ONLY", **output}, indent=2))
    except PipelineBusy:
        typer.echo(
            json.dumps({"status": "BLOCKED", "blocked_reasons": ["pipeline_already_running"]})
        )
        raise typer.Exit(2) from None
    except (ValueError, OSError, KeyError, TypeError) as error:
        typer.echo(
            json.dumps(
                {
                    "status": "REJECTED",
                    "error_type": type(error).__name__,
                    "reason": str(error)[:1000],
                }
            )
        )
        raise typer.Exit(2) from None


@decision_app.command("leverage-overlay")
def decision_leverage_overlay(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="2x overlay signal session in YYYY-MM-DD form.",
        ),
    ] = None,
    underlying: Annotated[
        str,
        typer.Option("--underlying", help="Underlying common stock symbol, e.g. MU."),
    ] = "MU",
    leveraged_etf: Annotated[
        str | None,
        typer.Option("--leveraged-etf", help="Optional 2x ETF symbol, e.g. MUU."),
    ] = None,
    sector_etf: Annotated[
        str,
        typer.Option("--sector-etf", help="Sector/theme ETF confirmation symbol."),
    ] = "SOXX",
    market_symbol: Annotated[
        str,
        typer.Option("--market", help="Broad market risk-on proxy."),
    ] = "QQQ",
    catalyst_confirmed: Annotated[
        bool,
        typer.Option(
            "--catalyst-confirmed/--catalyst-review-needed",
            help="Whether human/news review already confirmed a valid catalyst.",
        ),
    ] = False,
    leverage_config_path: Annotated[
        Path,
        typer.Option(
            "--leverage-config",
            exists=True,
            dir_okay=False,
            help="Manual 2x overlay strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "leverage_overlay.yaml",
    scan_all: Annotated[
        bool,
        typer.Option(
            "--all/--single",
            help="Scan the configured manual 2x overlay universe instead of one pair.",
        ),
    ] = False,
    leverage_universe_path: Annotated[
        Path,
        typer.Option(
            "--leverage-universe",
            exists=True,
            dir_okay=False,
            help="Manual 2x overlay universe YAML used with --all.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "leverage_overlay_universe.yaml",
) -> None:
    """Evaluate a subsidiary manual-only 2x ETF overlay."""
    signal_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    config = load_leverage_overlay_config(leverage_config_path)
    if scan_all:
        report, _artifacts = run_leverage_overlay_universe_workflow(
            repository=repository,
            database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
            report_root=settings.resolved_data_dir / "reports" / "daily",
            signal_session=signal_session,
            config=config,
            universe=load_leverage_overlay_universe_config(leverage_universe_path),
            catalyst_confirmed=catalyst_confirmed,
        )
    else:
        report, _artifacts = run_leverage_overlay_workflow(
            repository=repository,
            database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
            report_root=settings.resolved_data_dir / "reports" / "daily",
            signal_session=signal_session,
            underlying_symbol=underlying,
            leveraged_etf_symbol=leveraged_etf,
            sector_etf=sector_etf,
            market_symbol=market_symbol,
            config=config,
            catalyst_confirmed=catalyst_confirmed,
        )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("positions")
def decision_positions(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help=(
                "Position check session in YYYY-MM-DD form. "
                "Defaults to latest completed NYSE session."
            ),
        ),
    ] = None,
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
) -> None:
    """Check recorded open positions for HOLD/EXIT/DEFENSIVE actions."""
    check_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_position_check_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        operations_database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        as_of=check_session,
        config=load_buy_the_dip_config(strategy_config_path),
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("rotation")
def decision_rotation(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help=(
                "Rotation diagnostic session in YYYY-MM-DD form. "
                "Defaults to latest completed NYSE session."
            ),
        ),
    ] = None,
    ai_universe_path: Annotated[
        Path,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="AI alpha watchlist YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_watchlist.yaml",
    hedge_universe_path: Annotated[
        Path,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "hedge_overlay.yaml",
    benchmark_symbol: Annotated[
        str,
        typer.Option("--benchmark", help="Default benchmark for mixed groups."),
    ] = "QQQ",
) -> None:
    """Generate read-only sector/theme rotation diagnostics for calibration."""
    diagnostic_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_rotation_diagnostics_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        universe_paths=(ai_universe_path, hedge_universe_path),
        as_of=diagnostic_session,
        benchmark_symbol=benchmark_symbol,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("watchlist")
def decision_watchlist(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Session in YYYY-MM-DD form. Defaults to latest completed NYSE session.",
        ),
    ] = None,
) -> None:
    """Write the display-only Futu watchlist report (watchlist.json); gates nothing."""
    session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    report, artifacts = run_watchlist_workflow(
        repository=ParquetRepository(settings.resolved_data_dir),
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        futu_config=load_futu_watchlist_config(),
        leaders=load_rotation_leaders_config(),
        as_of=session,
    )
    typer.echo(json.dumps({"counts": report["counts"], "json": str(artifacts.json_path)}))


@decision_app.command("hierarchy")
def decision_hierarchy(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help=(
                "Hierarchy diagnostic session in YYYY-MM-DD form. "
                "Defaults to latest completed NYSE session."
            ),
        ),
    ] = None,
    ai_universe_path: Annotated[
        Path,
        typer.Option(
            "--ai-universe",
            exists=True,
            dir_okay=False,
            help="AI alpha watchlist YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "ai_watchlist.yaml",
    hedge_universe_path: Annotated[
        Path,
        typer.Option(
            "--hedge-universe",
            exists=True,
            dir_okay=False,
            help="Defensive hedge overlay YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "hedge_overlay.yaml",
    benchmark_path: Annotated[
        Path,
        typer.Option(
            "--benchmarks",
            exists=True,
            dir_okay=False,
            help="Benchmark ETF YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "universe" / "benchmarks.yaml",
    benchmark_symbol: Annotated[
        str,
        typer.Option("--benchmark", help="Default benchmark for relative returns."),
    ] = "QQQ",
) -> None:
    """Generate market/sector/stock diagnostics and calibration context."""
    diagnostic_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_hierarchy_diagnostics_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        universe_paths=(ai_universe_path, hedge_universe_path),
        benchmark_path=benchmark_path,
        as_of=diagnostic_session,
        benchmark_symbol=benchmark_symbol,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("preopen-refresh")
def decision_preopen_refresh(
    premarket_report_path: Annotated[
        Path | None,
        typer.Option(
            "--premarket-report",
            exists=True,
            dir_okay=False,
            help="Premarket JSON report. Defaults to latest under data/reports/daily.",
        ),
    ] = None,
    snapshot_path: Annotated[
        Path | None,
        typer.Option(
            "--snapshot",
            exists=True,
            dir_okay=False,
            help="Optional CSV/JSON broker snapshot with symbol,last_price,news_risk.",
        ),
    ] = None,
) -> None:
    """Run a conservative pre-open refresh before manual order entry."""
    settings = get_settings()
    source_report = _resolve_premarket_report(
        premarket_report_path,
        settings.resolved_data_dir,
    )
    report, _artifacts = run_preopen_refresh_workflow(
        premarket_report_path=source_report,
        report_root=settings.resolved_data_dir / "reports" / "daily",
        snapshot_path=snapshot_path,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@decision_app.command("open-gate")
def decision_open_gate(
    minutes: Annotated[
        int,
        typer.Option("--minutes", min=30, max=60, help="Open gate minute: 30 or 60."),
    ],
    premarket_report_path: Annotated[
        Path | None,
        typer.Option(
            "--premarket-report",
            exists=True,
            dir_okay=False,
            help="Premarket JSON report. Defaults to latest under data/reports/daily.",
        ),
    ] = None,
    snapshot_path: Annotated[
        Path | None,
        typer.Option(
            "--snapshot",
            exists=True,
            dir_okay=False,
            help="Optional CSV/JSON broker snapshot with symbol,last_price,news_risk.",
        ),
    ] = None,
) -> None:
    """Run T+30/T+60 KEEP/DEFER/CANCEL gate checks."""
    settings = get_settings()
    source_report = _resolve_premarket_report(
        premarket_report_path,
        settings.resolved_data_dir,
    )
    report, _artifacts = run_open_gate_workflow(
        premarket_report_path=source_report,
        report_root=settings.resolved_data_dir / "reports" / "daily",
        minutes=minutes,
        snapshot_path=snapshot_path,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@journal_app.command("add-fill")
def journal_add_fill(
    symbol: Annotated[str, typer.Option("--symbol", help="Ticker symbol.")],
    side: Annotated[str, typer.Option("--side", help="BUY or SELL.")],
    quantity: Annotated[int, typer.Option("--quantity", min=1, help="Filled shares.")],
    price: Annotated[float, typer.Option("--price", min=0.01, help="Fill price.")],
    fill_time: Annotated[
        str | None,
        typer.Option(
            "--fill-time",
            help=("UTC fill timestamp, e.g. 2026-07-27T13:30:00+00:00. Defaults to now."),
        ),
    ] = None,
    commission: Annotated[
        float,
        typer.Option("--commission", min=0, help="Absolute commission amount."),
    ] = 0.0,
    signal_id: Annotated[
        str | None,
        typer.Option("--signal-id", help="Optional system signal UUID."),
    ] = None,
    stop_price: Annotated[
        float | None,
        typer.Option("--stop-price", min=0.01, help="Optional planned stop price."),
    ] = None,
    target_price: Annotated[
        float | None,
        typer.Option("--target-price", min=0.01, help="Optional planned target price."),
    ] = None,
    notes: Annotated[str, typer.Option("--notes", help="Human note.")] = "",
    strategy: Annotated[
        str | None,
        typer.Option("--strategy", help="Explicit strategy label for the fill."),
    ] = None,
) -> None:
    """Record a manual broker fill in operations SQLite."""
    settings = get_settings()
    filled_at = _parse_cli_datetime(fill_time) if fill_time else datetime.now(UTC)
    created_at = datetime.now(UTC)
    try:
        strategy = normalize_strategy(strategy)
    except ValueError as error:
        raise typer.BadParameter(str(error), param_hint="--strategy") from error
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        trial = {
            "symbol": symbol,
            "side": side,
            "quantity": quantity,
            "price": price,
            "commission": commission,
            "strategy": strategy,
            "signal_id": signal_id,
            "fill_time_utc": filled_at.isoformat(),
            "created_at_utc": created_at.isoformat(),
        }
        try:
            reconstruct_open_positions([*store.manual_fills(symbol=symbol), trial])
        except ValueError as error:
            raise typer.BadParameter(str(error)) from error
        record = store.record_manual_fill(
            symbol=symbol,
            side=side,
            quantity=quantity,
            price=price,
            fill_time_utc=filled_at,
            commission=commission,
            signal_id=signal_id,
            strategy=strategy,
            stop_price=stop_price,
            target_price=target_price,
            notes=notes,
            created_at_utc=created_at,
        )
    try:
        backup_journal(
            settings.resolved_data_dir / "db" / "operations.sqlite",
            settings.resolved_data_dir / "backups",
            now=created_at,
        )
    except Exception as error:  # the fill is already recorded
        typer.echo(f"warning: journal backup failed: {error}", err=True)
    typer.echo(json.dumps(record, indent=2, sort_keys=True))


@journal_app.command("decision")
def journal_decision(
    symbol: Annotated[str, typer.Option("--symbol", help="Ticker symbol.")],
    action: Annotated[
        str,
        typer.Option("--action", help="ACCEPT, REJECT, DEFER, WATCH, REDUCE, EXIT."),
    ],
    decision_session: Annotated[
        datetime | None,
        typer.Option("--date", help="Decision session. Defaults to latest completed NYSE session."),
    ] = None,
    reason: Annotated[str, typer.Option("--reason", help="Human reason.")] = "",
    signal_id: Annotated[
        str | None,
        typer.Option("--signal-id", help="Optional system signal UUID."),
    ] = None,
    report_run_id: Annotated[
        str | None,
        typer.Option("--report-run-id", help="Optional premarket report run UUID."),
    ] = None,
) -> None:
    """Record a manual decision linked to an optional system signal."""
    session = (
        decision_session.date()
        if decision_session is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    settings = get_settings()
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        record = store.record_manual_decision(
            symbol=symbol,
            decision_session=session.isoformat(),
            action=action,
            reason=reason,
            signal_id=signal_id,
            report_run_id=report_run_id,
        )
    typer.echo(json.dumps(record, indent=2, sort_keys=True))


@journal_app.command("positions")
def journal_positions() -> None:
    """Show open positions reconstructed from manual fills."""
    settings = get_settings()
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        positions = reconstruct_open_positions(store.manual_fills())
    typer.echo(
        json.dumps(
            {"open_positions": [position.to_dict() for position in positions]},
            indent=2,
            sort_keys=True,
        )
    )


@journal_app.command("fills")
def journal_fills(
    symbol: Annotated[
        str | None,
        typer.Option("--symbol", help="Optional ticker filter."),
    ] = None,
) -> None:
    """List manual fills from operations SQLite."""
    settings = get_settings()
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        fills = store.manual_fills(symbol=symbol)
    typer.echo(json.dumps({"fills": fills}, indent=2, sort_keys=True))


@paper_app.command("update")
def paper_update(
    premarket_report_path: Annotated[
        Path | None,
        typer.Option(
            "--premarket-report",
            exists=True,
            dir_okay=False,
            help="Premarket JSON report. Defaults to latest under data/reports/daily.",
        ),
    ] = None,
    gate_report_path: Annotated[
        Path | None,
        typer.Option(
            "--gate-report",
            exists=True,
            dir_okay=False,
            help="Optional open-gate JSON report; non-KEEP rows are skipped.",
        ),
    ] = None,
    fill_session: Annotated[
        datetime | None,
        typer.Option("--fill-session", help="Paper fill session. Defaults to report next session."),
    ] = None,
    quantity: Annotated[
        int,
        typer.Option("--quantity", min=1, help="Paper shares per accepted signal."),
    ] = 1,
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
) -> None:
    """Create forward paper BUY fills for eligible premarket candidates."""
    settings = get_settings()
    source_report = _resolve_premarket_report(
        premarket_report_path,
        settings.resolved_data_dir,
    )
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_paper_update_workflow(
        premarket_report_path=source_report,
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        operations_database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        config=load_buy_the_dip_config(strategy_config_path),
        gate_report_path=gate_report_path,
        fill_session=fill_session.date() if fill_session else None,
        quantity=quantity,
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@paper_app.command("advance")
def paper_advance(
    as_of: Annotated[
        datetime | None,
        typer.Option(
            "--date",
            help="Paper exit-check session. Defaults to latest completed NYSE session.",
        ),
    ] = None,
    strategy_config_path: Annotated[
        Path,
        typer.Option(
            "--strategy-config",
            exists=True,
            dir_okay=False,
            help="Buy-the-Dip strategy YAML.",
        ),
    ] = PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml",
) -> None:
    """Advance open paper positions and record paper SELL fills when exits trigger."""
    settings = get_settings()
    check_session = (
        as_of.date()
        if as_of is not None
        else NyseSessionClock().latest_completed_session(datetime.now(UTC))
    )
    repository = ParquetRepository(settings.resolved_data_dir)
    report, _artifacts = run_paper_advance_workflow(
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        operations_database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
        report_root=settings.resolved_data_dir / "reports" / "daily",
        as_of=check_session,
        config=load_buy_the_dip_config(strategy_config_path),
    )
    typer.echo(json.dumps(report, indent=2, sort_keys=True))


@paper_app.command("positions")
def paper_positions() -> None:
    """Show open paper positions reconstructed from paper fills."""
    settings = get_settings()
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        positions = reconstruct_open_positions(store.paper_fills())
    typer.echo(
        json.dumps(
            {"open_positions": [position.to_dict() for position in positions]},
            indent=2,
            sort_keys=True,
        )
    )


@paper_app.command("fills")
def paper_fills(
    symbol: Annotated[
        str | None,
        typer.Option("--symbol", help="Optional ticker filter."),
    ] = None,
) -> None:
    """List forward paper fills from operations SQLite."""
    settings = get_settings()
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        fills = store.paper_fills(symbol=symbol)
    typer.echo(json.dumps({"fills": fills}, indent=2, sort_keys=True))


@portfolio_app.command("risk")
def portfolio_risk() -> None:
    """Write the current portfolio risk worksheet (JSON + Markdown); exit 2 when BLOCKED."""
    settings = get_settings()
    data_root = settings.resolved_data_dir
    try:
        limits = load_risk_limits(PROJECT_ROOT / "configs" / "portfolio" / "risk_limits.yaml")
    except (ValueError, OSError, yaml.YAMLError) as error:
        first_line = (str(error).splitlines() or [type(error).__name__])[0]
        typer.echo(f"invalid risk_limits.yaml: {first_line}", err=True)
        raise typer.Exit(code=1) from None
    report = run_portfolio_risk_workflow(
        repository=ParquetRepository(data_root),
        database_path=data_root / "db" / "analytics.duckdb",
        operations_database_path=data_root / "db" / "operations.sqlite",
        limits=limits,
        leverage_universe=load_leverage_overlay_universe_config(
            PROJECT_ROOT / "configs" / "universe" / "leverage_overlay_universe.yaml"
        ),
        strategy_config=load_buy_the_dip_config(
            PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml"
        ),
        portfolio_cash=settings.portfolio_cash,
        portfolio_cash_as_of=settings.portfolio_cash_as_of,
    )
    json_path, markdown_path = write_portfolio_risk_report(
        report, report_root=data_root / "reports" / "daily"
    )
    typer.echo(f"status: {report['status']}")
    typer.echo(str(json_path))
    typer.echo(str(markdown_path))
    if report["status"] == "BLOCKED":
        raise typer.Exit(code=2)


@trade_app.callback()
def trade() -> None:
    """Keep `check` a subcommand while it is the only one."""


@trade_app.command("check")
def trade_check(
    symbol: Annotated[str, typer.Option("--symbol", help="要买的产品代码")],
    price: Annotated[
        float | None, typer.Option("--price", min=0.01, help="要买的产品价格；默认用收盘价")  # noqa: RUF001
    ] = None,
    skip: Annotated[str | None, typer.Option("--skip", help="放弃这个买点并记录原因")] = None,
) -> None:
    """Check the rules before buying; exit 2 when a rule is broken or unknown."""
    if price is not None and not math.isfinite(price):
        raise typer.BadParameter("price must be finite", param_hint="--price")
    if skip is not None and not skip.strip():
        raise typer.BadParameter("reason must not be empty", param_hint="--skip")
    settings = get_settings()
    data_root = settings.resolved_data_dir
    operations = data_root / "db" / "operations.sqlite"
    try:
        limits = load_risk_limits(PROJECT_ROOT / "configs" / "portfolio" / "risk_limits.yaml")
        config = load_pretrade_config(PROJECT_ROOT / "configs" / "portfolio" / "pretrade.yaml")
    except (ValueError, OSError, yaml.YAMLError) as error:
        first_line = (str(error).splitlines() or [type(error).__name__])[0]
        typer.echo(f"invalid portfolio config: {first_line}", err=True)
        raise typer.Exit(code=1) from None
    result = run_pretrade_check(
        repository=ParquetRepository(data_root),
        database_path=data_root / "db" / "analytics.duckdb",
        operations_database_path=operations,
        symbol=symbol,
        price=price,
        limits=limits,
        config=config,
        leverage_universe=load_leverage_overlay_universe_config(
            PROJECT_ROOT / "configs" / "universe" / "leverage_overlay_universe.yaml"
        ),
        strategy_config=load_buy_the_dip_config(
            PROJECT_ROOT / "configs" / "strategy" / "buy_the_dip.yaml"
        ),
        universe_paths=load_daily_digest_config().universe_paths,
        portfolio_cash=settings.portfolio_cash,
        portfolio_cash_as_of=settings.portfolio_cash_as_of,
    )
    earnings = _next_earnings(
        ParquetRepository(data_root),
        data_root / "db" / "analytics.duckdb",
        result["underlying"],
        datetime.now(UTC),
    )
    typer.echo(render_pretrade(result, earnings))
    if skip is None:
        if not result["passed"]:
            raise typer.Exit(code=2)
        return
    if not result["triggered"]:
        typer.echo(f"{result['symbol']} 在 {result['session']} 没有买点，不记录", err=True)  # noqa: RUF001
        raise typer.Exit(code=2)
    now = datetime.now(UTC)
    with OperationsRegistry(operations) as store:
        store.record_manual_decision(
            symbol=result["symbol"],
            decision_session=result["session"],
            action="SKIP",
            reason=skip.strip(),
            signal_id=result["signal_id"],
            created_at_utc=now,
        )
    try:
        backup_journal(operations, data_root / "backups", now=now)
    except Exception as error:  # the decision is already recorded
        typer.echo(f"warning: journal backup failed: {error}", err=True)
    typer.echo(f"已记录放弃：{result['symbol']}（{result['session']}）")  # noqa: RUF001


def _next_earnings(
    repository: ParquetRepository, database_path: Path, symbol: str, now: datetime
) -> date | None:
    """Next known report date, display only: whatever cannot be read stays unknown."""
    today = now.date()
    days: list[date] = []
    try:
        days += [
            m.reaction_day
            for m in load_manual_earnings(repository, symbol)
            if m.available_at_utc <= now and m.reaction_day >= today
        ]
        with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
            analytics.refresh_macro_views()
            frame = analytics.query_earnings_calendar_upcoming(cutoff_utc=now, symbols=(symbol,))
        for value in frame["report_date"]:
            report = value.date() if hasattr(value, "date") else value
            if report >= today:
                days.append(report)
    except Exception:
        pass
    return min(days, default=None)


def _parse_symbols(value: str) -> tuple[str, ...]:
    symbols = tuple(
        dict.fromkeys(part.strip().upper() for part in value.split(",") if part.strip())
    )
    if not symbols:
        raise typer.BadParameter("at least one symbol is required")
    return symbols


def _ensure_utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_cli_datetime(value: str) -> datetime:
    try:
        return _ensure_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except ValueError as error:
        raise typer.BadParameter(f"invalid ISO datetime: {value}") from error


def _resolve_premarket_report(value: Path | None, data_root: Path) -> Path:
    if value is not None:
        return value
    resolved = latest_report_path(data_root / "reports" / "daily", stem="premarket")
    if resolved is None:
        raise typer.BadParameter("no premarket report found; run quant decision premarket")
    return resolved


def main() -> None:
    """Invoke the Typer application."""
    app()
