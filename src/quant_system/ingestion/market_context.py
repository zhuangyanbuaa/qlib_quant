"""Bounded CNN context acquisition and point-in-time VIX from existing raw prices."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
from zoneinfo import ZoneInfo

import yaml

from quant_system.domain.market_context import MarketContextSettings, MarketObservation, _utc
from quant_system.ingestion.budgets import SQLiteDailyCallBudget, SQLiteMinuteRateLimit
from quant_system.ingestion.reliability import ProviderGuard, RetryPolicy
from quant_system.settings import PROJECT_ROOT

CNN_ENDPOINT = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
CNN_SOURCE_VERSION = "cnn-graphdata-v1-unverified"
MANUAL_SOURCE_VERSION = "cnn-manual-import-v1"


def load_market_context_settings(path=None):
    path = Path(path or PROJECT_ROOT / "configs/sources/market_context.yaml")
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return MarketContextSettings.model_validate(yaml.safe_load(path.read_text()))


class MarketContextUnavailable(RuntimeError):
    def __init__(self, code, *, retry_after_seconds=0):
        super().__init__(code)
        self.retry_after_seconds = retry_after_seconds


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def cnn_transport(timeout):
    request = Request(
        CNN_ENDPOINT, headers={"Accept": "application/json", "User-Agent": "qlib-quant/0.1"}
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(2_000_001)
        if len(raw) > 2_000_000:
            raise MarketContextUnavailable("cnn_response_too_large")
        return json.loads(raw)
    except HTTPError as error:
        try:
            delay = max(60, min(86400, int(error.headers.get("Retry-After", "900"))))
        except (TypeError, ValueError):
            delay = 900
        raise MarketContextUnavailable(
            f"cnn_http_{error.code}", retry_after_seconds=delay
        ) from None
    except (URLError, TimeoutError, OSError, ValueError):
        raise MarketContextUnavailable("cnn_transport_or_response_invalid") from None


def _observation(*, value, timestamp, label, source_url, fetched_at, run_id, manual=False):
    observed = _utc(datetime.fromisoformat(timestamp.replace("Z", "+00:00")))
    return MarketObservation(
        series_id="CNN_FEAR_GREED",
        value=value,
        label=label,
        observed_at_utc=observed,
        observation_date=observed.astimezone(ZoneInfo("America/New_York")).date(),
        source="cnn_manual" if manual else "cnn",
        source_url=source_url,
        source_version=MANUAL_SOURCE_VERSION if manual else CNN_SOURCE_VERSION,
        fetched_at_utc=_utc(fetched_at),
        available_at_utc=_utc(fetched_at),
        ingestion_run_id=run_id,
        quality_flags=("manual_transcription",) if manual else ("adapter_not_live_validated",),
    )


def parse_cnn(payload, *, fetched_at, run_id):
    try:
        values = payload["fear_and_greed"]
        return _observation(
            value=values["score"],
            timestamp=values["timestamp"],
            label=values.get("rating", ""),
            source_url=CNN_ENDPOINT,
            fetched_at=fetched_at,
            run_id=run_id,
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        raise MarketContextUnavailable("cnn_invalid_observation") from None


def import_manual_cnn(payload, *, repository, now_utc=None):
    """Import a sourced transcription; caller cannot supply/backdate availability."""
    required = {"value", "observed_at_utc", "source_url"}
    if (
        not isinstance(payload, dict)
        or not required <= payload.keys()
        or payload.keys() - required - {"label"}
    ):
        raise ValueError(
            "manual CNN requires value, observed_at_utc, source_url and optional label"
        )
    url = urlsplit(payload["source_url"])
    if (
        url.scheme != "https"
        or url.hostname not in {"cnn.com", "www.cnn.com", "edition.cnn.com"}
        or url.path.rstrip("/") != "/markets/fear-and-greed"
        or url.username
        or url.password
    ):
        raise ValueError("manual CNN requires the CNN Fear and Greed source page")
    run_id = uuid4()
    record = _observation(
        value=payload["value"],
        timestamp=payload["observed_at_utc"],
        label=payload.get("label", ""),
        source_url=payload["source_url"],
        fetched_at=_utc(now_utc or datetime.now(UTC)),
        run_id=run_id,
        manual=True,
    )
    paths = repository.write_market_observations([record], run_id=run_id)
    return {
        "status": "SUCCESS",
        "rows_written": 1,
        "run_id": str(run_id),
        "paths": [str(p) for p in paths],
    }


def collect_market_context(settings, config, repository, *, now_utc=None, transport=cnn_transport):
    now = _utc(now_utc or datetime.now(UTC))
    if config.provider == "none":
        return {
            "status": "UNAVAILABLE",
            "reason": "cnn_automatic_source_not_verified",
            "rows_written": 0,
        }
    database = settings.resolved_data_dir / "db/operations.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS market_context_backoff "
            "(provider TEXT PRIMARY KEY, next_at TEXT NOT NULL)"
        )
        row = db.execute(
            "SELECT next_at FROM market_context_backoff WHERE provider='cnn'"
        ).fetchone()
        if row and datetime.fromisoformat(row[0]) > now:
            return {"status": "UNAVAILABLE", "reason": "cnn_provider_backoff", "rows_written": 0}
    try:
        # One attempt per collection. Backoff and budgets survive process restarts.
        clock = (lambda: now) if now_utc is not None else lambda: datetime.now(UTC)
        guard = ProviderGuard(
            budget=SQLiteDailyCallBudget(
                config.daily_call_budget, database_path=database, provider="cnn", clock=clock
            ),
            limiter=SQLiteMinuteRateLimit(
                config.calls_per_minute, database_path=database, provider="cnn", clock=clock
            ),
            retry=RetryPolicy(attempts=1),
        )
        payload = guard.call(lambda: transport(config.timeout_seconds))
        fetched = now if now_utc is not None else datetime.now(UTC)
        run_id = uuid4()
        record = parse_cnn(payload, fetched_at=fetched, run_id=run_id)
        paths = repository.write_market_observations([record], run_id=run_id)
        return {
            "status": "SUCCESS",
            "rows_written": 1,
            "source_version": CNN_SOURCE_VERSION,
            "paths": [str(p) for p in paths],
        }
    except Exception as error:
        reason = str(error) if isinstance(error, MarketContextUnavailable) else type(error).__name__
        delay = max(config.failure_backoff_seconds, getattr(error, "retry_after_seconds", 0))
        with sqlite3.connect(database) as db:
            db.execute(
                "INSERT INTO market_context_backoff VALUES ('cnn', ?) "
                "ON CONFLICT(provider) DO UPDATE SET next_at=excluded.next_at",
                ((now + timedelta(seconds=delay)).isoformat(),),
            )
        return {"status": "UNAVAILABLE", "reason": reason, "rows_written": 0}
