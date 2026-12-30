"""Fetch and board bodies shared by the CLI commands and the scheduled information refresh.

Each function returns a dict whose ``status`` is SUCCESS, FAILED or SKIPPED; the other keys
are the payload the matching CLI command prints. Display only: no rule or gate reads them.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from quant_system.board import industry as industry_board_module
from quant_system.board import macro as macro_board_module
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
    build_squeezemetrics_adapter,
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
from quant_system.ingestion.squeezemetrics import RateLimitedError, load_squeezemetrics_settings
from quant_system.logging import get_logger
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
SQUEEZEMETRICS_CONFIG_PATH = SOURCES_DIR / "squeezemetrics.yaml"
SQUEEZE_SPACING = timedelta(minutes=15)  # the source asks for this between checks
SQUEEZE_MAX_WAIT = timedelta(seconds=120)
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
    clock: Callable[[], datetime] | None = None,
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
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    status = "SUCCESS"
    for item in selected:
        run_id = uuid4()
        try:
            result = adapter.fetch_series(item, clock=clock, run_id=run_id)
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
    settings,
    *,
    now_utc: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    config_path: Path = MACRO_CONFIG_PATH,
) -> dict[str, Any]:
    """Append a release-calendar snapshot per configured FRED release."""
    if not settings.fred_key_configured:
        return {"status": "SKIPPED", "reason": "fred_api_key_missing"}
    config = load_macro_source_settings(config_path)
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    adapter = build_fred_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    summary: list[dict[str, object]] = []
    status = "SUCCESS"
    for release in release_configs(config.series):
        run_id = uuid4()
        try:
            snapshot = adapter.fetch_release_dates(release, clock=clock, run_id=run_id)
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
    clock: Callable[[], datetime] | None = None,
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
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    now = now_utc or clock()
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
            for page in adapter.iter_pages(query, since=since, clock=clock, run_id=run_id):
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
    settings,
    *,
    now_utc: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    config_path: Path = CFTC_COT_CONFIG_PATH,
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
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    now = now_utc or clock()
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
        for page in adapter.iter_pages(since=since, clock=clock, run_id=run_id):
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


def squeezemetrics(
    settings,
    *,
    session: date,
    clock: Callable[[], datetime] | None = None,
    requested_at_utc: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    config_path: Path = SQUEEZEMETRICS_CONFIG_PATH,
) -> dict[str, Any]:
    """Append new or changed DIX / GEX rows; FAILED while ``session`` is overdue.

    ``requested_at_utc`` is the request time of an earlier attempt, to keep requests apart.
    """
    clock = clock or (lambda: datetime.now(UTC))
    if requested_at_utc:
        wait = datetime.fromisoformat(requested_at_utc) + SQUEEZE_SPACING - clock()
        if wait > SQUEEZE_MAX_WAIT:
            return {
                "status": "FAILED", "reason": "too_soon", "requested_at_utc": requested_at_utc,
            }  # fmt: skip
        if wait > timedelta(0):
            sleep(wait.total_seconds())
    config = load_squeezemetrics_settings(config_path)
    adapter = build_squeezemetrics_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    stored: dict[tuple[str, date], tuple[datetime, float]] = {}
    for row in repository.read_survey_observations().to_pylist():
        if row["series_id"].startswith("SQZME_"):
            key = (row["series_id"], row["observation_date"])
            if key not in stored or row["fetched_at_utc"] >= stored[key][0]:
                stored[key] = (row["fetched_at_utc"], row["value"])
    run_id = uuid4()
    requested = clock().astimezone(UTC).isoformat()
    try:
        snapshot = adapter.fetch(
            clock=clock, run_id=run_id, stored_latest=max((d for _, d in stored), default=None)
        )
    except RateLimitedError as error:
        return {
            "status": "SKIPPED", "reason": "rate_limited", "error": str(error),
            "requested_at_utc": requested,
        }  # fmt: skip
    except Exception as error:  # the request time must survive for the retry
        return {
            "status": "FAILED", "error_type": type(error).__name__, "error": str(error),
            "requested_at_utc": requested,
        }  # fmt: skip
    changed = [
        item
        for item in snapshot.observations
        if stored.get((item.series_id, item.observation_date), (None, None))[1] != item.value
    ]
    if changed:
        repository.write_survey_observations(changed, run_id=run_id, batch_id="sqzme")
    latest = max((item.observation_date for item in snapshot.observations), default=None)
    result: dict[str, Any] = {
        "status": "SUCCESS",
        "rows": len(changed),
        "revised": sum((item.series_id, item.observation_date) in stored for item in changed),
        "skipped_future": snapshot.skipped_future,
        "latest_observation": latest and latest.isoformat(),
        "requested_at_utc": requested,
        "ingestion_run_id": str(run_id),
    }
    if not any(item.observation_date == session for item in snapshot.observations):
        # only an early close may end without the row; a normal day must stay retryable
        early = NyseSessionClock().session_close_utc(session).astimezone(NY).hour < 16
        published_by = datetime(session.year, session.month, session.day, 18, tzinfo=NY)
        if not early or snapshot.fetched_at_utc >= published_by:
            result.update(status="FAILED", reason="not_published")
    return result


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
    clock: Callable[[], datetime] | None = None,
    config_path: Path = EARNINGS_CALENDAR_CONFIG_PATH,
) -> dict[str, Any]:
    """Append an upcoming-earnings snapshot for held and universe symbols."""
    if not settings.alpha_vantage_key_configured:
        return {"status": "SKIPPED", "reason": "alpha_vantage_api_key_missing"}
    config = load_earnings_calendar_settings(config_path)
    symbols = _earnings_calendar_symbols(settings)
    if not symbols:
        return {"status": "SKIPPED", "reason": "no_symbols"}
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    adapter = build_earnings_calendar_adapter(settings, config)
    repository = ParquetRepository(settings.resolved_data_dir)
    run_id = uuid4()
    try:
        snapshot = adapter.fetch_upcoming(symbols, clock=clock, run_id=run_id)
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
    clock: Callable[[], datetime] | None = None,
    symbols: tuple[str, ...] | None = None,
    config_path: Path = OPTIONS_CONFIG_PATH,
) -> dict[str, Any]:
    """Append near-the-money option quotes; FAILED when any symbol failed."""
    config = load_options_settings(config_path)
    clock = clock or (lambda: now_utc or datetime.now(UTC))  # an injected time is fixed
    now = now_utc or clock()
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
        symbols, started_at_utc=now, clock=clock, run_id=run_id, earnings_dates=earnings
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


def board_prices(
    settings,
    *,
    now_utc: datetime | None = None,
    symbols: tuple[str, ...] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Update board symbols in the canonical daily-price layer (no core symbols).

    The price service skips current symbols and repairs split history itself.
    """
    now = now_utc or datetime.now(UTC)
    repository = ParquetRepository(settings.resolved_data_dir)
    config = load_price_source_settings(PRICES_CONFIG_PATH).model_copy(
        update={"core_symbols": ()}
    )
    service = build_price_service(settings, config, repository)
    if clock is None:  # an injected time is a fixed clock
        clock = (lambda: datetime.now(UTC)) if now_utc is None else (lambda: now)
    report, path = service.run(
        symbols or board_price_symbols(), now_utc=now, run_id=uuid4(), clock=clock
    )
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


def macro_board(settings, *, now_utc: datetime | None = None) -> dict[str, Any]:
    """Write reports/macro/<session>/macro.json."""
    cutoff = now_utc or datetime.now(UTC)
    config = load_macro_source_settings(MACRO_CONFIG_PATH)
    repository = ParquetRepository(settings.resolved_data_dir)
    with _analytics(settings, repository) as analytics:
        board = macro_board_module.build_board(analytics, config, cutoff=cutoff)
    path = macro_board_module.write_board(board, settings.resolved_data_dir / "reports")
    return {
        "status": "SUCCESS",
        "session": board["session"],
        "cutoff_utc": board["cutoff_utc"],
        "missing": board["missing"],
        "stale": [r["key"] for r in board["series"] if r["stale"]],
        "json": str(path),
    }


def industry_fetch(
    settings,
    source: str,
    *,
    now_utc: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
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
            clock=clock or (lambda: now_utc or datetime.now(UTC)),
            run_id=uuid4(),
            user_agent=settings.sec_user_agent if source == "sec_xbrl" else "",
        )


def industry_twse(settings, *, clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "twse", clock=clock)


def industry_census(settings, *, clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "census", clock=clock)


def industry_epoch(settings, *, clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "epoch", clock=clock)


def industry_sec_xbrl(settings, *, clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    return industry_fetch(settings, "sec_xbrl", clock=clock)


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
