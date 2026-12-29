"""Fetch and board bodies shared by the CLI commands and the scheduled information refresh.

Each function returns a dict whose ``status`` is SUCCESS, FAILED or SKIPPED; the other keys
are the payload the matching CLI command prints. Display only: no rule or gate reads them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from quant_system.board import industry as industry_board_module
from quant_system.board import options as options_board_module
from quant_system.board import sentiment as sentiment_board_module
from quant_system.decision.journal import reconstruct_open_positions
from quant_system.domain.clocks import NyseSessionClock
from quant_system.events.calendar import StaleConfig, build_calendar, write_calendar
from quant_system.events.fomc import load_fomc_calendar
from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.cftc_cot import load_cftc_cot_settings
from quant_system.ingestion.cftc_cot import resume_since as cot_resume_since
from quant_system.ingestion.config import load_price_source_settings
from quant_system.ingestion.earnings_calendar import load_earnings_calendar_settings
from quant_system.ingestion.factory import (
    build_cftc_cot_adapter,
    build_earnings_calendar_adapter,
    build_federal_register_adapter,
    build_fred_adapter,
    build_guard,
    build_options_adapter,
    build_price_service,
)
from quant_system.ingestion.federal_register import load_federal_register_settings, resume_since
from quant_system.ingestion.fred import load_macro_source_settings, release_configs
from quant_system.ingestion.industry.agent_import import due_series, import_observations
from quant_system.ingestion.industry.base import Fetcher
from quant_system.ingestion.industry.base import Transport as IndustryTransport
from quant_system.ingestion.industry.registry import load_industry_registry
from quant_system.ingestion.industry.service import run_source
from quant_system.ingestion.options import load_options_settings
from quant_system.ingestion.reliability import RequestBudgetExceeded
from quant_system.logging import get_logger
from quant_system.quality.prices import price_quality_mask
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.universe.config import (
    load_rotation_config,
    load_rotation_leaders_config,
    load_watchlist_config,
)

SOURCES_DIR = PROJECT_ROOT / "configs" / "sources"
MACRO_CONFIG_PATH = SOURCES_DIR / "macro.yaml"
FEDERAL_REGISTER_CONFIG_PATH = SOURCES_DIR / "federal_register.yaml"
EARNINGS_CALENDAR_CONFIG_PATH = SOURCES_DIR / "earnings_calendar.yaml"
CFTC_COT_CONFIG_PATH = SOURCES_DIR / "cftc_cot.yaml"
OPTIONS_CONFIG_PATH = SOURCES_DIR / "options.yaml"
PRICES_CONFIG_PATH = SOURCES_DIR / "prices.yaml"
INDUSTRY_CONFIG_PATH = SOURCES_DIR / "industry.yaml"
NY = ZoneInfo("America/New_York")
logger = get_logger(__name__)


def _analytics(settings, repository) -> DuckDBAnalytics:
    return DuckDBAnalytics(
        settings.resolved_data_dir / "db" / "analytics.duckdb", repository.daily_prices_root
    )


def fred_observations(
    settings,
    *,
    now_utc: datetime | None = None,
    series: str | None = None,
    config_path: Path = MACRO_CONFIG_PATH,
) -> dict[str, Any]:
    """Append every ALFRED vintage; an unknown ``series`` raises ValueError before any call."""
    if not settings.fred_key_configured:
        return {"status": "SKIPPED", "reason": "fred_api_key_missing"}
    config = load_macro_source_settings(config_path)
    selected = config.series
    if series:
        wanted = [item.strip().upper() for item in series.split(",") if item.strip()]
        unknown = sorted(set(wanted) - {item.series_id for item in config.series})
        if unknown:
            raise ValueError(f"--series not in {config_path.name}: {unknown}")
        selected = tuple(item for item in config.series if item.series_id in wanted)
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    status = "SUCCESS"
    for item in selected:
        run_id = uuid4()
        try:
            result = adapter.fetch_series(
                item, fetched_at_utc=now_utc or datetime.now(UTC), run_id=run_id
            )
        except (ProviderError, RequestBudgetExceeded) as error:
            summary.append({"series_id": item.series_id, "error": str(error)})
            status = "FAILED"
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
    return {"status": status, "series": summary}


def fred_release_dates(
    settings, *, now_utc: datetime | None = None, config_path: Path = MACRO_CONFIG_PATH
) -> dict[str, Any]:
    """Append a release-calendar snapshot per configured FRED release."""
    if not settings.fred_key_configured:
        return {"status": "SKIPPED", "reason": "fred_api_key_missing"}
    config = load_macro_source_settings(config_path)
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    status = "SUCCESS"
    for release in release_configs(config.series):
        run_id = uuid4()
        try:
            snapshot = adapter.fetch_release_dates(
                release, fetched_at_utc=now_utc or datetime.now(UTC), run_id=run_id
            )
        except (ProviderError, RequestBudgetExceeded) as error:
            summary.append({"release_id": release.release_id, "error": str(error)})
            status = "FAILED"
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
    return {"status": status, "releases": summary}


def federal_register(
    settings,
    *,
    now_utc: datetime | None = None,
    config_path: Path = FEDERAL_REGISTER_CONFIG_PATH,
) -> dict[str, Any]:
    """Append BIS / semiconductor Federal Register documents page by page."""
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
    now = now_utc or datetime.now(UTC)
    summary: list[dict[str, object]] = []
    status = "SUCCESS"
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
            status = "FAILED"
            break  # no further calls after a failure; stored pages stay valid
    return {"status": status, "queries": summary}


def cftc_cot(
    settings, *, now_utc: datetime | None = None, config_path: Path = CFTC_COT_CONFIG_PATH
) -> dict[str, Any]:
    """Append CFTC TFF positioning rows (ES, VIX) page by page; available at fetch time."""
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
    now = now_utc or datetime.now(UTC)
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
    status = "SUCCESS"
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
        status = "FAILED"
    return {"status": status, **entry}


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


def earnings_calendar(
    settings,
    *,
    now_utc: datetime | None = None,
    config_path: Path = EARNINGS_CALENDAR_CONFIG_PATH,
) -> dict[str, Any]:
    """Append an upcoming-earnings snapshot for held and universe symbols."""
    if not settings.alpha_vantage_key_configured:
        return {"status": "SKIPPED", "reason": "alpha_vantage_api_key_missing"}
    config = load_earnings_calendar_settings(config_path)
    symbols = _earnings_calendar_symbols(settings)
    if not symbols:
        return {"status": "SKIPPED", "reason": "no_symbols"}
    adapter = build_earnings_calendar_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    run_id = uuid4()
    try:
        snapshot = adapter.fetch_upcoming(
            symbols, fetched_at_utc=now_utc or datetime.now(UTC), run_id=run_id
        )
    except (ProviderError, RequestBudgetExceeded) as error:
        return {"status": "FAILED", "error": str(error)}
    # rows first, fetch marker last: a crash in between leaves no visible snapshot
    repository.write_upcoming_earnings(snapshot.rows, run_id=run_id)
    repository.write_earnings_calendar_fetches([snapshot.fetch], run_id=run_id)
    return {
        "status": "SUCCESS",
        "rows": len(snapshot.rows),
        "provider_rows": snapshot.provider_rows,
        "symbols_requested": len(symbols),
        "ingestion_run_id": str(run_id),
    }


def _options_symbols(settings) -> tuple[str, ...]:
    """Open positions first, then the semiconductor leaders (priority order for the cap)."""
    with OperationsRegistry(settings.resolved_data_dir / "db" / "operations.sqlite") as store:
        held = sorted({p.symbol.upper() for p in reconstruct_open_positions(store.manual_fills())})
    try:
        leaders = load_rotation_leaders_config().symbols_for("semiconductors")
    except Exception as error:  # option history cannot be backfilled: keep the holdings
        logger.warning("rotation leaders unavailable, holdings only: %s", error)
        leaders = ()
    return tuple(dict.fromkeys([*held, *leaders]))


def options_retry_symbols(settings, session: date, failed: list[str] | None) -> tuple[str, ...]:
    """Symbols of an earlier attempt that still lack a stored ok / empty run for ``session``.

    ``failed`` is None when the earlier attempt left no result (killed): then every symbol
    is a candidate and the stored run markers alone decide what already succeeded.
    """
    candidates = failed if failed is not None else _options_symbols(settings)
    latest: dict[str, tuple[datetime, str]] = {}
    runs = ParquetRepository(settings.resolved_data_dir).read_option_fetch_runs()
    for row in runs.to_pylist():
        if row["quote_session"] != session:
            continue
        current = latest.get(row["symbol"])
        if current is None or row["fetched_at_utc"] >= current[0]:
            latest[row["symbol"]] = (row["fetched_at_utc"], row["status"])
    return tuple(s for s in candidates if latest.get(s, (None, None))[1] not in {"ok", "empty"})


def options_snapshot(
    settings,
    *,
    now_utc: datetime | None = None,
    symbols: tuple[str, ...] | None = None,
    config_path: Path = OPTIONS_CONFIG_PATH,
) -> dict[str, Any]:
    """Append near-the-money option quotes; FAILED when any symbol failed."""
    config = load_options_settings(config_path)
    now = now_utc or datetime.now(UTC)
    today = now.astimezone(NY).date()
    if symbols is None:
        symbols = _options_symbols(settings)
    if not symbols:
        return {"status": "SKIPPED", "reason": "no_symbols"}
    repository = ParquetRepository(settings.resolved_data_dir)
    earnings: dict[str, date] = {}
    with _analytics(settings, repository) as analytics:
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
    return {
        "status": "FAILED" if by_status["failed"] else "SUCCESS",
        "rows": len(snapshot.quotes),
        **by_status,
        "errors": dict(snapshot.errors),
        "stopped": snapshot.stopped,
        "not_attempted": list(snapshot.symbols_skipped),
        "units_charged": snapshot.units_charged,
        "ingestion_run_id": str(run_id),
    }


def board_price_symbols() -> tuple[str, ...]:
    """Symbols the sentiment board needs beyond what the daily pipeline maintains."""
    rotation = load_rotation_config()
    return tuple(
        sorted(
            {
                *sentiment_board_module.EXTRA_SYMBOLS,
                *rotation.sector_etfs,
                *rotation.breadth_members,
            }
        )
    )


def _without_session_bar(
    settings, repository, symbols: tuple[str, ...], now: datetime
) -> tuple[str, ...]:
    session = NyseSessionClock().latest_completed_session(now)
    with _analytics(settings, repository) as analytics:
        analytics.refresh_views()
        frame = analytics.connection.execute(
            "SELECT * FROM daily_prices WHERE symbol IN (SELECT unnest(?::VARCHAR[])) "
            "AND session_date_ny = ? AND available_at_utc <= ?",
            [list(symbols), session, now],
        ).fetchdf()
    current = set(frame.loc[price_quality_mask(frame), "symbol"])
    return tuple(symbol for symbol in symbols if symbol not in current)


def board_prices(
    settings, *, now_utc: datetime | None = None, symbols: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Update board symbols in the canonical daily-price layer (no core symbols).

    Symbols that already have a valid bar for the signal session are not fetched again.
    """
    now = now_utc or datetime.now(UTC)
    repository = ParquetRepository(settings.resolved_data_dir)
    missing = _without_session_bar(settings, repository, symbols or board_price_symbols(), now)
    if not missing:
        return {
            "status": "SUCCESS", "failed": [], "reason": "all_current",
            "report_status": None, "report_path": None,
        }  # fmt: skip
    config = load_price_source_settings(PRICES_CONFIG_PATH).model_copy(
        update={"core_symbols": ()}
    )
    service = build_price_service(settings, config, repository)
    report, path = service.run(missing, now_utc=now, run_id=uuid4())
    payload = report.to_dict()
    report_status = payload.get("status")
    failed = sorted(payload.get("failed_symbols") or ())
    return {
        "status": "FAILED" if failed or report_status in {"BLOCKED", "FAILED"} else "SUCCESS",
        "failed": failed,
        "report_status": report_status,
        "report_path": str(path),
    }


def sentiment_board(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Write reports/sentiment/<session>/board.json."""
    cutoff = now_utc or datetime.now(UTC)
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        board = sentiment_board_module.build_board(
            analytics, cutoff=cutoff, rotation=load_rotation_config()
        )
    path = sentiment_board_module.write_board(board, settings.resolved_data_dir / "reports")
    return {
        "status": "SUCCESS",
        "session": board["session"],
        "cutoff_utc": board["cutoff_utc"],
        "missing": [r["name"] for r in board["indicators"] if "missing" in r["flags"]],
        "stale": [r["name"] for r in board["indicators"] if "stale" in r["flags"]],
        "json": str(path),
    }


def options_board(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Write reports/options/<session>/options.json."""
    cutoff = now_utc or datetime.now(UTC)
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        board = options_board_module.build_board(analytics, cutoff=cutoff)
    path = options_board_module.write_board(board, settings.resolved_data_dir / "reports")
    return {
        "status": "SUCCESS",
        "session": board["session"],
        "cutoff_utc": board["cutoff_utc"],
        "missing": [r["symbol"] for r in board["rows"] if "missing" in r["flags"]],
        "no_usable_atm": [r["symbol"] for r in board["rows"] if "no_usable_atm" in r["flags"]],
        "json": str(path),
    }


def events_calendar(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Merge the B1 event sources into calendar.json and calendar.ics."""
    cutoff = now_utc or datetime.now(UTC)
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
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        analytics.refresh_macro_views()
        payload = build_calendar(analytics, cutoff=cutoff, fomc=load_fomc_calendar(), stale=stale)
    json_path, ics_path = write_calendar(payload, settings.resolved_data_dir / "reports")
    return {
        "status": "SUCCESS",
        "session": payload["session"],
        "cutoff_utc": payload["cutoff_utc"],
        "rows": {k: len(v["rows"]) for k, v in payload["windows"].items()},
        "missing_sources": payload["missing_sources"],
        "warnings": payload["warnings"],
        "json": str(json_path),
        "ics": str(ics_path),
    }


def industry_fetch(
    settings,
    source: str,
    *,
    now_utc: datetime | None = None,
    config_path: Path = INDUSTRY_CONFIG_PATH,
    transport: IndustryTransport | None = None,
) -> dict[str, Any]:
    """Append new or changed values of one industry source (twse, census, epoch, sec_xbrl)."""
    registry = load_industry_registry(config_path)
    registry.for_source(source)  # unknown source raises before any call
    if source == "sec_xbrl" and not settings.sec_contact_configured:
        return {"status": "SKIPPED", "reason": "sec_user_agent_missing"}
    limits = registry.providers[source]
    guard = build_guard(settings, SimpleNamespace(name=f"industry_{source}"), limits)
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        return run_source(
            source,
            registry=registry,
            fetcher=Fetcher(limits, guard=guard, transport=transport),
            repository=repository,
            analytics=analytics,
            now_utc=now_utc or datetime.now(UTC),
            run_id=uuid4(),
            user_agent=settings.sec_user_agent if source == "sec_xbrl" else "",
        )


def industry_twse(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "twse", now_utc=now_utc)


def industry_census(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "census", now_utc=now_utc)


def industry_epoch(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "epoch", now_utc=now_utc)


def industry_sec_xbrl(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "sec_xbrl", now_utc=now_utc)


def industry_import(
    settings,
    payload: str,
    *,
    confirm: tuple[str, ...] = (),
    now_utc: datetime | None = None,
    config_path: Path = INDUSTRY_CONFIG_PATH,
) -> dict[str, Any]:
    """Append agent-entered values (all or nothing); status SUCCESS / NEEDS_REVIEW / INVALID."""
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        return import_observations(
            payload,
            registry=load_industry_registry(config_path),
            repository=repository,
            analytics=analytics,
            now_utc=now_utc or datetime.now(UTC),
            run_id=uuid4(),
            confirm=confirm,
        )


def industry_due(
    settings, *, now_utc: datetime | None = None, config_path: Path = INDUSTRY_CONFIG_PATH
) -> dict[str, Any]:
    """Agent series that are stale or were never entered."""
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        due = due_series(
            analytics,
            load_industry_registry(config_path),
            now_utc=now_utc or datetime.now(UTC),
        )
    return {"status": "SUCCESS", "due": due}


def industry_board(
    settings, *, now_utc: datetime | None = None, config_path: Path = INDUSTRY_CONFIG_PATH
) -> dict[str, Any]:
    """Write reports/industry/<session>/industry.json."""
    cutoff = now_utc or datetime.now(UTC)
    registry = load_industry_registry(config_path)
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        board = industry_board_module.build_board(analytics, registry, cutoff=cutoff)
    path = industry_board_module.write_board(board, settings.resolved_data_dir / "reports")
    return {
        "status": "SUCCESS",
        "session": board["session"],
        "cutoff_utc": board["cutoff_utc"],
        "missing": board["missing"],
        "stale": [r["series_id"] for r in board["series"] if r["stale"]],
        "json": str(path),
    }
