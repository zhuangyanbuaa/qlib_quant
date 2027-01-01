"""Daily trend_pullback entry scan: today's triggers from the canonical daily loop.

The scan only says which rules a trigger passed; it never means "buy this".
"""

from __future__ import annotations

import hashlib
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.backtest.workflow import load_feature_history
from quant_system.decision.labels import INDEX_PRODUCTS
from quant_system.decision.panic_scan import _mixed_basis, _num, _valid_today, daily_stock_themes
from quant_system.decision.portfolio_risk import leverage_map, load_risk_limits
from quant_system.decision.watchlist import latest_price_break
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import PriceDataBlocked, critical_symbols, price_quality_mask
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy import daily_loop
from quant_system.strategy.config import (
    RiskTiersConfig,
    TrendPullbackConfig,
    load_loose_trend_pullback_config,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)
from quant_system.strategy.leverage_overlay import load_leverage_overlay_universe_config
from quant_system.strategy.trend_pullback import etf_symbols, filter_masks
from quant_system.universe.config import (
    load_backtest_core_config,
    load_daily_digest_config,
    load_sector_signal_map,
    resolve_signal_etf,
)
from quant_system.universe.lifecycle import LifecycleResolver

SCHEMA_VERSION = "1"
STRATEGY = "trend_pullback"
INDEX_SYMBOLS = tuple(INDEX_PRODUCTS)  # listed apart, under the product bought on them
INDEX_NOTE = "这两行的价格是 QQQ、SOXX 的；最多持有 5 个交易日；历史检验没有好过随机日期"  # noqa: RUF001
_PAYLOAD = ("decision", "signal_close", "S", "abandon_above", "atr14")
_clock = NyseSessionClock()
log = logging.getLogger(__name__)


def rule_version(cfg: TrendPullbackConfig | None = None) -> str:
    cfg = cfg or load_ratchet_trend_pullback_config()
    # the default is left out so signal records written before allow_red keep their version
    payload = cfg.model_dump_json(exclude=None if cfg.allow_red else {"allow_red"})
    return hashlib.sha256(payload.encode()).hexdigest()


def default_symbols(themes: dict, mapping: dict) -> tuple[str, ...]:
    """A full scan: the daily watchlists plus the underlyings of leveraged products."""
    return (*themes, *(underlying for underlying, _ in mapping.values()))


def scan_universe(repository, universe_paths, *, as_of: date, mapping: dict) -> set[str]:
    themes = daily_stock_themes(
        universe_paths, as_of=as_of, resolver=LifecycleResolver.from_repository(repository)
    )
    return {symbol.upper() for symbol in default_symbols(themes, mapping)}


def run_trend_scan(
    *,
    repository,
    database_path: Path,
    as_of: date,
    universe_paths,
    symbols: tuple[str, ...] | None = None,
    now_utc: datetime | None = None,
    tiers: RiskTiersConfig | None = None,
) -> dict[str, Any]:
    """Scan the session `as_of`; `symbols` narrows the universe without changing any row.

    With an active risk tier every entry row says which `gate` accepted or blocked it.
    """
    tiers = tiers or load_risk_tiers()
    tier = getattr(tiers.tiers, tiers.active_tier) if tiers.active_tier else None
    cfg = load_ratchet_trend_pullback_config()
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    themes = daily_stock_themes(
        universe_paths, as_of=as_of, resolver=LifecycleResolver.from_repository(repository)
    )
    mapping, _known = leverage_map(
        load_leverage_overlay_universe_config(
            PROJECT_ROOT / "configs/universe/leverage_overlay_universe.yaml"
        ),
        load_risk_limits(PROJECT_ROOT / "configs/portfolio/risk_limits.yaml"),
    )
    if symbols is None:
        symbols = default_symbols(themes, mapping)
    # a leveraged product is judged on its underlying, never on its own chart
    universe = sorted({s.upper() for s in symbols} - set(mapping))
    signal_etf = {
        s: resolve_signal_etf(s, themes.get(s), sector_map=sector_map, core=core)
        for s in universe
    }
    critical = critical_symbols(cfg.benchmark_symbol)
    replay_start = daily_loop.replay_start_for_scan(as_of)
    next_session = _clock.next_session(as_of)
    scan: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "BLOCKED",
        "as_of": as_of.isoformat(),
        "data_cutoff_utc": _clock.available_at_utc(as_of).isoformat(),
        "earliest_order_session": next_session.isoformat(),
        "earliest_order_time_utc": _clock.session_open_utc(next_session).isoformat(),
        "rule_version": rule_version(cfg),
        "blocked_reasons": [],
        "entries": [],
        "research": [],
        "index": {"note": INDEX_NOTE, "entries": []},
        "dropped": {},
    }
    if tier:
        scan["active_tier"] = tiers.active_tier
    try:
        features = load_feature_history(
            repository=repository,
            database_path=database_path,
            symbols=tuple(dict.fromkeys((*universe, *signal_etf.values(), *critical))),
            benchmark_symbol=cfg.benchmark_symbol,
            start=replay_start,
            end=as_of,
            critical_gap_policy="block_historical",
        )
    except PriceDataBlocked as error:
        scan["blocked_reasons"] = list(error.report.get("blocked_reasons", ["blocked"]))
        return scan
    ok_today = _valid_today(features, as_of)
    # the whole loaded window (warmup included) feeds the indicators, so all of it must agree
    loaded = _clock.calendar.sessions_in_range(features["session_date_ny"].min(), as_of)
    mixed = _mixed_basis(features, as_of, lookback_sessions=len(loaded))
    # shortcut: only an overnight 1.8x step in the last 252 rows is seen (not a 3:2 split), and a
    # real one blocks the symbol until it leaves them; corporate-action data would be the upgrade.
    usable = features[price_quality_mask(features)]  # loaded up to as_of only
    breaks = {
        symbol: f"price_break:{symbol}:{day}"
        for symbol, rows in usable.sort_values("session_date_ny").groupby("symbol")
        if (day := latest_price_break(rows))
    }
    reasons = [f"critical_price_unavailable:{s}" for s in critical if not ok_today.get(s)]
    reasons += [found[s] for found in (mixed, breaks) for s in critical if s in found]
    if reasons:
        scan["blocked_reasons"] = reasons
        return scan
    live = []
    for symbol in universe:
        names = dict.fromkeys((symbol, signal_etf[symbol]))
        why = [f"price_unavailable:{n}" for n in names if not ok_today.get(n)]
        why += [found[n] for found in (mixed, breaks) for n in names if n in found]
        if why:
            scan["dropped"][symbol] = why
        else:
            live.append(symbol)
    stocks = set(universe) - set(INDEX_SYMBOLS)  # QQQ is critical, so it is always live
    if stocks and not stocks & set(live):  # nothing checked, which is not the same as no entry
        scan["blocked_reasons"] = ["no_stock_checked"]
        return scan
    scan["status"] = "COMPLETED"
    loose_cfg = load_loose_trend_pullback_config()
    run_loose = bool(tier and tier.loose_total_cap is not None)
    # allowed loose rules with no single stock to run on still count as run
    scan["scanned_rule_versions"] = [scan["rule_version"]]
    if run_loose:
        scan["scanned_rule_versions"].append(rule_version(loose_cfg))
    if not live:  # daily_loop.run reads an empty symbol list as "all"
        return scan
    keep = {*live, *(signal_etf[s] for s in live), *critical}
    frame = daily_loop.prepare_frame(features[features["symbol"].isin(keep)], cfg)
    replay = {
        "start": as_of, "end": as_of, "replay_start": replay_start, "suppress_open": False,
        "sector_map": sector_map, "core": core, "themes": themes,
    }  # fmt: skip
    result = daily_loop.run(frame, cfg, symbols=tuple(live), **replay)
    events = [(event, "strict", cfg) for event in result.events.to_dict("records")]
    # single stocks only; the index rows are ETFs too
    etfs = etf_symbols(sector_map, loose_cfg) | set(INDEX_SYMBOLS)
    loose_symbols = tuple(s for s in live if s not in etfs)
    # daily_loop.run reads an empty symbol list as "all"
    if run_loose and loose_symbols:
        strict = {e["symbol"] for e, *_ in events if e["decision"] == "accepted"}
        loose = daily_loop.run(frame, loose_cfg, symbols=loose_symbols, **replay).events
        events += [
            (event, "loose", loose_cfg)
            for event in loose.to_dict("records")
            if event["decision"] == "accepted" and event["symbol"] not in strict
        ]
    latest = as_of == _clock.latest_completed_session(now_utc or datetime.now(UTC))
    # sector strength is display only: added after the rules have decided
    returns = features.loc[
        features["session_date_ny"] == pd.Timestamp(as_of), ["symbol", "return60"]
    ].set_index("symbol")["return60"]
    names = {p.symbol: p.name for p in load_daily_digest_config().proxies}
    sectors = {
        s: _sector_fields(signal_etf[s], sector_map.default, returns, names) for s in live
    }
    for event, gate, gate_cfg in events:
        row = _entry(event, gate_cfg, latest=latest)
        row |= sectors[row["symbol"]]
        if tier:
            row |= {"gate": gate, "rule_version": rule_version(gate_cfg)}
        if row["symbol"] not in INDEX_SYMBOLS:
            # a loose entry never suggests a leveraged product
            row["products"] = (
                [] if gate == "loose"
                else [p for p, (on, _) in mapping.items() if on == row["symbol"]]
            )  # fmt: skip
        target = scan["index"] if row["symbol"] in INDEX_SYMBOLS else scan
        target["entries"].append(row)
    ok = filter_masks(frame, cfg, sector_map=sector_map, core=core, themes=themes)[1]
    passed = set(frame.loc[ok & (frame["session_date_ny"] == pd.Timestamp(as_of)), "symbol"])
    researched = sorted(passed & set(live) - etf_symbols(sector_map, cfg))
    scan["research"] = _group_by_sector({s: sectors[s] for s in researched})
    return scan


def _sector_fields(etf, default_etf, returns, names) -> dict[str, Any]:
    """Sector ETF and its 60-session return minus SPY's, in percentage points."""
    if etf == default_etf:
        return {"sector_etf": None, "sector_name": "无对应板块", "strength": None}
    own, base = _num(returns.get(etf)), _num(returns.get("SPY"))
    return {
        "sector_etf": etf,
        "sector_name": names.get(etf, etf),
        "strength": None if own is None or base is None else (own - base) * 100,
    }


def _group_by_sector(sectors: dict[str, dict]) -> list[dict[str, Any]]:
    """Strongest sector first, unknown strength after, stocks without a sector last."""
    groups: dict[str | None, dict] = {}
    for symbol, fields in sorted(sectors.items()):
        groups.setdefault(fields["sector_etf"], {**fields, "symbols": []})["symbols"].append(symbol)

    def order(group):
        etf, strength = group["sector_etf"], group["strength"]
        return (etf is None, strength is None, -(strength or 0), etf or "")

    return sorted(groups.values(), key=order)


def _entry(event: dict, cfg: TrendPullbackConfig, *, latest: bool) -> dict[str, Any]:
    decision = str(event["decision"])
    close, stop = float(event["signal_close"]), _num(event["S"])
    actionable = latest and decision == "accepted" and event.get("entry_status") == "pending"
    if actionable:
        reason = ""
    elif decision == "filtered":
        reason = f"filtered:{event['filter_reason']}"
    elif decision == "accepted":
        reason = "not_latest_completed_session"
    else:
        reason = decision
    return {
        "symbol": str(event["symbol"]),
        "trigger": str(event["trigger"]),
        "decision": decision,
        "status": "ACTIONABLE" if actionable else "BLOCKED",
        "reason": reason,
        "signal_close": close,
        "S": stop,
        "atr14": _num(event["atr14"]),
        "stop_distance_pct": None if stop is None else (close - stop) / close,
        "abandon_above": close * (1 + cfg.max_gap_up),
    }


def log_trend_signals(scan: dict[str, Any], *, operations_database_path: Path) -> None:
    """Append today's triggers, blocked ones included; a same-day rerun keeps the first record."""
    as_of = date.fromisoformat(scan["as_of"])
    cutoff = datetime.fromisoformat(scan["data_cutoff_utc"])
    with OperationsRegistry(operations_database_path) as registry:
        for row in (*scan["entries"], *scan["index"]["entries"]):
            registry.append_signal_log(
                strategy=STRATEGY,
                symbol=row["symbol"],
                signal_kind="entry",
                event_code=row["trigger"],
                signal_session=as_of,
                available_at_utc=cutoff,
                data_cutoff_utc=cutoff,
                earliest_order_session=date.fromisoformat(scan["earliest_order_session"]),
                rule_version=row.get("rule_version", scan["rule_version"]),
                payload={name: row[name] for name in _PAYLOAD}
                | ({"gate": row["gate"]} if "gate" in row else {}),
            )
        # written last: without it, a day with no entry row cannot be told from a day not scanned
        # shortcut: by date only; a stock dropped for missing prices still counts as scanned.
        for version in scan.get("scanned_rule_versions", ()):
            registry.append_signal_log(
                strategy=STRATEGY,
                symbol="*",
                signal_kind="alert",
                event_code="scan_completed",
                signal_session=as_of,
                available_at_utc=cutoff,
                data_cutoff_utc=cutoff,
                rule_version=version,
            )


def unavailable_trend_summary(as_of: date, error: BaseException) -> dict[str, Any]:
    log.warning("trend scan unavailable: %s: %s", type(error).__name__, error, exc_info=error)
    return {
        "status": "UNAVAILABLE",
        "as_of": as_of.isoformat(),
        "error_type": type(error).__name__,
        "error": str(error),
    }
