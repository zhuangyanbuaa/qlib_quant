"""Panic re-entry scan (Phase 6a): a simulated daily replay, never a real position.

The scan replays `replay_panic` from the fixed `FULL_HISTORY_START` to `as_of` (a partial
window is not guaranteed to match the full history) and reports the state on `as_of` only.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from quant_system.backtest.workflow import load_feature_history
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import (
    PriceDataBlocked,
    critical_gap_sessions,
    price_quality_mask,
    split_basis_mismatches,
)
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.events import (
    earnings_blackout,
    load_earnings_events,
    load_manual_earnings,
)
from quant_system.strategy.config import (
    PanicReentryConfig,
    load_buy_the_dip_config,
    load_panic_reentry_config,
)
from quant_system.strategy.market_regime import classify_market_regime
from quant_system.strategy.panic_reentry import FULL_HISTORY_START, replay_panic
from quant_system.strategy.router import route_new_entry
from quant_system.universe.config import (
    load_backtest_core_config,
    load_sector_signal_map,
    load_watchlist_config,
    resolve_signal_route,
)
from quant_system.universe.lifecycle import decision_members

SCHEMA_VERSION = "1"
SIMULATED_NOTE = (
    "Simulated replay state, not a real position; not a basis for placing orders."
)
CRITICAL = ("QQQ", "SPY")
VIX = "^VIX"
_clock = NyseSessionClock()
log = logging.getLogger(__name__)


def etf_trading_symbols() -> dict[str, str]:
    """ETF trading symbols mapped to their signal ETF (same as the panic backtest `etf`)."""
    sector_map = load_sector_signal_map()
    symbols = dict.fromkeys(("SOXX", "QQQ", "SPY", *sector_map.sector_signal_etf.values()))
    return {s: ("QQQ" if s == "SPY" else s) for s in symbols}


def daily_stock_themes(
    universe_paths, *, as_of: date, resolver=None
) -> dict[str, str | None]:
    """Active stock members (benchmarks excluded) of the daily watchlists, with their theme."""
    themes: dict[str, str | None] = {}
    for path in universe_paths:
        config = load_watchlist_config(Path(path))
        for member in decision_members(config, as_of=as_of, resolver=resolver):
            themes.setdefault(member.symbol, member.theme)
    return themes


def workbench_stocks(
    repository, universe_paths, *, as_of: date, resolver=None
) -> dict[str, str | None]:
    """Stocks for the daily sections: none (ETF universe) until a stock has an earnings event
    or any manual earnings record exists.

    Without earnings events every stock is `needs_earnings_date` and not executable, and the
    replay over hundreds of stocks is slow, so the ETF universe is the default.
    """
    etfs = set(etf_trading_symbols())
    events = repository.read_company_events().select(["symbol", "event_type"]).to_pylist()
    has_events = any(e["event_type"] == "EARNINGS" and e["symbol"] not in etfs for e in events)
    if not has_events and repository.read_earnings_schedule().num_rows == 0:
        return {}
    return daily_stock_themes(universe_paths, as_of=as_of, resolver=resolver)


def load_scan_features(
    *, repository, database_path: Path, symbols, as_of: date, history_start: date
) -> pd.DataFrame:
    """Full-history features from the live DuckDB view; old critical gaps only block that day."""
    return load_feature_history(
        repository=repository,
        database_path=database_path,
        symbols=tuple(dict.fromkeys((*symbols, *CRITICAL, VIX))),
        benchmark_symbol="QQQ",
        start=history_start,
        end=as_of,
        critical_gap_policy="block_historical",
    )


def run_panic_scan(
    *,
    repository,
    database_path: Path,
    as_of: date,
    stocks: Mapping[str, str | None] | None = None,
    include_etfs: bool = True,
    history_start: date = FULL_HISTORY_START,
    cfg: PanicReentryConfig | None = None,
) -> dict[str, Any]:
    """Load, replay and summarise. `stocks` maps stock symbol -> theme (None when unknown)."""
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    trading = etf_trading_symbols() if include_etfs else {}
    fallback: list[str] = []
    for symbol, theme in sorted((stocks or {}).items()):
        if symbol in trading:
            continue
        trading[symbol], fell_back = resolve_signal_route(
            symbol, theme, sector_map=sector_map, core=core
        )
        if fell_back:
            fallback.append(symbol)
    try:
        features = load_scan_features(
            repository=repository,
            database_path=database_path,
            symbols=(*trading, *trading.values()),
            as_of=as_of,
            history_start=history_start,
        )
    except PriceDataBlocked as error:
        return _blocked(as_of, history_start, error.report.get("blocked_reasons", ["blocked"]))
    # read before any frame operation: slicing and joins drop attrs
    gaps = list(features.attrs.get("blocked_critical_sessions", []))
    etfs = set(etf_trading_symbols())
    earnings = {s: load_earnings_events(repository, s) for s in trading if s not in etfs}
    manual = {s: load_manual_earnings(repository, s) for s in trading if s not in etfs}
    return scan_panic(
        features,
        as_of=as_of,
        trading=trading,
        earnings=earnings,
        manual=manual,
        fallback_symbols=fallback,
        history_start=history_start,
        cfg=cfg,
        blocked_critical_sessions=gaps,
    )


def scan_panic(
    features: pd.DataFrame,
    *,
    as_of: date,
    trading: Mapping[str, str],
    earnings: Mapping[str, Any] | None = None,
    manual: Mapping[str, Any] | None = None,
    fallback_symbols=(),
    history_start: date = FULL_HISTORY_START,
    cfg: PanicReentryConfig | None = None,
    blocked_critical_sessions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Pure scan over an already loaded feature frame (rows after `as_of` are ignored)."""
    cfg = cfg or load_panic_reentry_config(PROJECT_ROOT / "configs/strategy/panic_reentry.yaml")
    earnings = earnings or {}
    features = features[features["session_date_ny"] <= pd.Timestamp(as_of)]
    ok_today = _valid_today(features, as_of)
    reasons = [f"critical_price_unavailable:{s}" for s in CRITICAL if not ok_today.get(s)]
    if reasons:
        return _blocked(as_of, history_start, reasons, blocked_critical_sessions or [])
    # A gap inside the window that can still shape an open or re-armed episode blocks the scan;
    # older gaps are only listed.
    sessions = [t.date() for t in _clock.calendar.sessions_in_range(history_start, as_of)]
    if blocked_critical_sessions is None:
        gap_days = critical_gap_sessions(features, sessions) - {as_of}
        blocked_critical_sessions = sorted(d.isoformat() for d in gap_days)
    blocked_critical_sessions = list(blocked_critical_sessions)
    mixed = _mixed_basis(features, as_of, lookback_sessions=min(500, len(sessions)))
    reasons = [mixed[s] for s in CRITICAL if s in mixed]
    if reasons:
        return _blocked(as_of, history_start, reasons, blocked_critical_sessions)
    window = [d for d in sessions if d < as_of][-(cfg.entry_window + (cfg.rearm_cooldown or 0)):]
    window_iso = {d.isoformat() for d in window}
    recent = [d for d in blocked_critical_sessions if d in window_iso]
    if recent:
        return _blocked(
            as_of, history_start, [f"recent_critical_gap:{','.join(recent)}"],
            blocked_critical_sessions,
        )  # fmt: skip
    seen = features[features["session_date_ny"].dt.date.isin(set(window))]
    seen = seen[price_quality_mask(seen)]
    have = {
        str(sym): set(days)
        for sym, days in seen["session_date_ny"].dt.date.groupby(seen["symbol"].to_numpy())
    }

    def recent_gap(name: str) -> str | None:
        missing = [d.isoformat() for d in window if d not in have.get(name, ())]
        return f"recent_gap:{name}:{','.join(missing)}" if missing else None
    etfs = set(etf_trading_symbols()) | set(load_sector_signal_map().sector_signal_etf.values())
    etfs.add(load_sector_signal_map().default)
    vix_ok = ok_today.get(VIX, False)
    live: dict[str, str] = {}
    blocked: dict[str, list[str]] = {}
    for symbol, etf in sorted(trading.items()):
        why = [
            f"price_unavailable:{name}"
            for name, good in ((symbol, ok_today.get(symbol)), (etf, ok_today.get(etf)),
                               (VIX, vix_ok))
            if not good
        ]  # fmt: skip
        why += [g for n in (symbol, etf, VIX) if (g := recent_gap(n))]
        why += [mixed[n] for n in (symbol, etf) if n in mixed]
        if why:
            blocked[symbol] = list(dict.fromkeys(why))
        else:
            live[symbol] = etf
    result = None
    if live:
        result = replay_panic(
            features, cfg, symbols=tuple(live), signal_map=live, start=history_start, end=as_of,
            earnings=earnings, etf_symbols=etfs,
        )  # fmt: skip
    regime = _regime(features, as_of)
    as_of_ts = pd.Timestamp(as_of).date()
    next_session = _clock.next_session(as_of)
    earliest = _clock.session_open_utc(next_session).isoformat()
    sig_today = {}
    day_rows: dict[str, list[dict]] = {}
    if result is not None:
        states = result.signal_states
        for _, row in states[states["session_date"] == as_of_ts].iterrows():
            sig_today[row["signal_symbol"]] = row
        daily = result.daily_state
        for row in daily[daily["session_date"] == as_of_ts].to_dict("records"):
            day_rows.setdefault(row["symbol"], []).append(row)
    rows = []
    for symbol, etf in sorted(trading.items()):
        base = {
            "symbol": symbol,
            "signal_etf": etf,
            "signal_etf_fallback_to_default": symbol in set(fallback_symbols),
            "price_gate": {
                "symbol": bool(ok_today.get(symbol)),
                "signal_etf": bool(ok_today.get(etf)),
                "vix": bool(vix_ok),
            },
        }
        if symbol in blocked:
            rows.append({**base, "status": "BLOCKED", "blocked_reasons": blocked[symbol]})
            continue
        sig = sig_today.get(etf)
        state = None if sig is None else str(sig["state"])
        episodes = [
            _episode(r, earliest)
            for r in day_rows.get(symbol, [])
            if r["state"] != "flat" or r["fill"]
        ]
        gate = earnings_blackout(
            symbol, next_session, _clock.available_at_utc(as_of),
            events=earnings.get(symbol, ()), etf_symbols=etfs,
            manual=(manual or {}).get(symbol, ()),
        )  # fmt: skip
        rows.append(
            {
                **base,
                "status": "OK",
                "blocked_reasons": [],
                "signal_state": state,
                "B_sig": None if sig is None else _num(sig["B_sig"]),
                "route_mode": route_new_entry(state, regime),
                "episodes": episodes,
                "earnings_gate": {
                    "status": str(gate.status),
                    "executable": gate.executable,
                    "tags": list(gate.tags),
                },
            }
        )
    stock_rows = [r for r in rows if r["symbol"] not in etfs]
    scan = {
        "schema_version": SCHEMA_VERSION,
        "status": "BLOCKED" if blocked and not live else "COMPLETED",
        "as_of": as_of.isoformat(),
        "history_start": history_start.isoformat(),
        "earliest_order_session": next_session.isoformat(),
        "earliest_order_time_utc": earliest,
        "simulated_state": True,
        "simulated_state_note": SIMULATED_NOTE,
        "earnings_data_available": any(
            len(v) > 0 for v in (*earnings.values(), *(manual or {}).values())
        ),
        "market_regime": regime,
        "rearm_cooldown": cfg.rearm_cooldown,
        "blocked_reasons": sorted({r for rs in blocked.values() for r in rs})
        if blocked and not live
        else [],
        "blocked_critical_sessions": blocked_critical_sessions,
        "recent_gap_window_sessions": len(window),
        "unmapped_fallback_symbols": sorted(fallback_symbols),
        "signal_etf_states": {
            etf: {"state": str(r["state"]), "B_sig": _num(r["B_sig"])}
            for etf, r in sorted(sig_today.items())
        },
        "symbols": rows,
    }
    scan["counts"] = {
        "symbols": len(rows),
        "blocked": sum(r["status"] == "BLOCKED" for r in rows),
        "with_episode": sum(bool(r.get("episodes")) for r in rows),
        "with_trigger": sum(
            any(e["trigger"] for e in r.get("episodes", [])) for r in rows
        ),
        "stocks_without_earnings": sum(
            r["earnings_gate"]["status"] == "earnings_unknown"
            for r in stock_rows if r["status"] == "OK"
        ),
    }  # fmt: skip
    return scan


def summarize_scan(scan: dict[str, Any], *, artifact: str | None = None) -> dict[str, Any]:
    """Compact view for workbench/digest: header plus rows with a trigger, fill, exit or hold."""
    active = [
        r for r in scan.get("symbols", [])
        if any(e["trigger"] or e["decision"] or e["exit_signal"] or e["fill"]
               or e["state"] == "holding" for e in r.get("episodes", []))
    ]  # fmt: skip
    return {
        "status": scan["status"],
        "simulated_state": True,
        "simulated_state_note": SIMULATED_NOTE,
        "as_of": scan["as_of"],
        "earnings_data_available": scan.get("earnings_data_available", False),
        "market_regime": scan.get("market_regime"),
        "blocked_reasons": scan.get("blocked_reasons", []),
        "blocked_critical_sessions": scan.get("blocked_critical_sessions", []),
        "signal_etf_states": scan.get("signal_etf_states", {}),
        "counts": scan.get("counts", {}),
        "unmapped_fallback_symbols": scan.get("unmapped_fallback_symbols", []),
        "active": active[:30],
        "active_total": len(active),
        "artifact": artifact,
    }


def unavailable_summary(as_of: date, error: BaseException) -> dict[str, Any]:
    log.warning("panic scan unavailable: %s: %s", type(error).__name__, error, exc_info=error)
    return {
        "status": "UNAVAILABLE",
        "simulated_state": True,
        "simulated_state_note": SIMULATED_NOTE,
        "as_of": as_of.isoformat(),
        "error_type": type(error).__name__,
        "error": str(error),
        "blocked_reasons": [],
        "blocked_critical_sessions": [],
    }


def _mixed_basis(features: pd.DataFrame, as_of: date, *, lookback_sessions: int) -> dict[str, str]:
    """Blocked reason per symbol whose latest history still mixes pre- and post-split prices."""
    if "split_factor" not in features:
        return {}
    k = features["split_factor"]
    # shortcut: ratios under 1.5 (spin-offs, special payouts) look like daily moves, so a mixed
    # basis from them is not detected. A real one-day move near the ratio before a split blocks
    # the symbol until the split leaves the lookback; revisit if a traded stock is stuck.
    hits = split_basis_mismatches(
        features.assign(split_factor=k.mask(np.maximum(k, 1 / k) < 1.5, 1.0)),
        lookback_sessions=lookback_sessions, as_of=as_of, clock=_clock,
    )  # fmt: skip
    return {symbol: f"split_basis_mismatch:{symbol}:{day}" for symbol, day in hits.items()}


def _blocked(as_of: date, history_start: date, reasons, gaps=()) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "BLOCKED",
        "as_of": as_of.isoformat(),
        "history_start": history_start.isoformat(),
        "simulated_state": True,
        "simulated_state_note": SIMULATED_NOTE,
        "earnings_data_available": False,
        "blocked_reasons": list(reasons),
        "blocked_critical_sessions": list(gaps),
        "symbols": [],
        "counts": {},
        "signal_etf_states": {},
        "unmapped_fallback_symbols": [],
    }


def _valid_today(features: pd.DataFrame, as_of: date) -> dict[str, bool]:
    today = features[features["session_date_ny"] == pd.Timestamp(as_of)]
    if today.empty:
        return {}
    good = price_quality_mask(today)
    return {str(s): bool(g) for s, g in zip(today["symbol"], good, strict=True)}


def _regime(features: pd.DataFrame, as_of: date) -> str:
    cfg = load_buy_the_dip_config(PROJECT_ROOT / "configs/strategy/buy_the_dip.yaml")
    bench = features[features["symbol"] == cfg.strategy.benchmark_symbol].sort_values(
        "session_date_ny"
    )
    regime = classify_market_regime(
        bench, yellow_maximum_ma50_decline=cfg.strategy.yellow_maximum_ma50_decline
    )
    today = regime[bench["session_date_ny"] == pd.Timestamp(as_of)]
    return str(today.iloc[-1]) if len(today) else "RED"


def _num(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _episode(row: dict, earliest: str) -> dict[str, Any]:
    decision = str(row["decision"] or "")
    trigger = str(row["trigger"] or "")
    pending_order = decision == "pending" or bool(row["exit_signal"])
    return {
        "alert_date": row["alert_date"].isoformat(),
        "state": str(row["state"]),
        "B_sym": _num(row["B_sym"]),
        "P": _num(row["P"]),
        "Z": [_num(row["Z_lo"]), _num(row["Z_hi"])],
        "H1": _num(row["H1"]),
        "H0": _num(row["H0"]),
        "S": _num(row["S"]),
        "batches": str(row["batches"] or ""),
        "trigger": trigger,
        "decision": decision,
        "pending": decision == "pending",
        "fill": str(row["fill"] or ""),
        "exit_signal": str(row["exit_signal"] or ""),
        "earliest_order_time_utc": earliest if pending_order else None,
    }
