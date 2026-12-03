"""Read-only market context selection for decisions (no download code)."""

import json
from datetime import UTC, timedelta

from quant_system.decision.digest import DigestValue
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.market_context import (
    VIX_VIEW_VERSION,
    MarketContextSettings,
    MarketObservation,
    _utc,
)
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.duckdb import DuckDBAnalytics


def _digest_value(record, *, session, stale_after_sessions):
    if record is None:
        return DigestValue(reason="no_observation_before_cutoff").model_dump(mode="json")
    if any(
        flag == "quality_blocked" or flag.startswith("invalid_") for flag in record.quality_flags
    ):
        return DigestValue(
            reason="latest_observation_unreliable", provenance=record.model_dump(mode="json")
        ).model_dump(mode="json")
    clock = NyseSessionClock()
    lag = (
        len(clock.calendar.sessions_in_range(record.observation_date + timedelta(days=1), session))
        if record.observation_date < session
        else 0
    )
    stale = record.is_stale or lag > stale_after_sessions
    return DigestValue(
        status="STALE" if stale else "AVAILABLE",
        value=record.value,
        reason="observation_stale" if stale else "",
        units=record.units,
        provenance=record.model_dump(mode="json") | {"derived_stale": stale, "session_lag": lag},
    ).model_dump(mode="json")


def select_market_context(repository, database_path, *, session, cutoff, config=None):
    config = config or MarketContextSettings()
    cutoff = _utc(cutoff)
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as db:
        db.refresh_views()
        facts = db.query_market_observations(cutoff_utc=cutoff)
        vix_rows = db.query_vix_context(cutoff_utc=cutoff, session=session)
    cnn = None
    for row in facts.to_dict(orient="records"):
        if row["series_id"] == "CNN_FEAR_GREED":
            row = {key: row[key] for key in MarketObservation.model_fields}
            row["observation_date"] = row["observation_date"].date()
            row["quality_flags"] = tuple(row["quality_flags"])
            for key in ("observed_at_utc", "available_at_utc", "fetched_at_utc"):
                row[key] = row[key].to_pydatetime().astimezone(UTC)
            cnn = MarketObservation.model_validate(row)
    vix = None
    vix_reason = None
    if not vix_rows.empty:
        # Do not fall back to an older healthy record when the newest record is invalid.
        latest = vix_rows.tail(1)
        if not price_quality_mask(latest.assign(is_stale=False)).iloc[0]:
            vix_reason = "latest_vix_price_unreliable"
        else:
            row = latest.iloc[0].to_dict()
            origin = {
                key: str(row[key])
                for key in (
                    "symbol",
                    "session_date_ny",
                    "source",
                    "source_version",
                    "fetched_at_utc",
                    "available_at_utc",
                    "ingestion_run_id",
                    "filename",
                )
            }
            vix = MarketObservation(
                series_id="VIX",
                value=float(row["close"]),
                observed_at_utc=row["timestamp_utc"].to_pydatetime().astimezone(UTC),
                observation_date=row["session_date_ny"].date(),
                source=row["source"],
                source_version=row["source_version"] + "+" + VIX_VIEW_VERSION,
                source_url="https://finance.yahoo.com/quote/%5EVIX/",
                fetched_at_utc=row["fetched_at_utc"].to_pydatetime().astimezone(UTC),
                available_at_utc=max(row["fetched_at_utc"], row["available_at_utc"])
                .to_pydatetime()
                .astimezone(UTC),
                ingestion_run_id=row["ingestion_run_id"],
                is_stale=bool(row["is_stale"]),
                quality_flags=tuple(row["quality_flags"]),
                input_reference=json.dumps(origin, sort_keys=True),
            )
    result = {
        name: _digest_value(
            record, session=session, stale_after_sessions=config.stale_after_sessions
        )
        for name, record in (("cnn_fear_greed", cnn), ("vix", vix))
    }
    if vix_reason:
        result["vix"]["reason"] = vix_reason
    return result
