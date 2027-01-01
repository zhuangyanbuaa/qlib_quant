"""Forward record of the simulated risk-tier accounts. A simulation, never the user's account.

Every live run of the high tier recomputes each variant from the series' first session with
`tier_account.simulate` and appends the sessions not stored yet. Entries are only those the signal
log held at the time.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import hashlib
import itertools
import json
import logging
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.backtest import tier_account
from quant_system.backtest.workflow import load_feature_history
from quant_system.decision.labels import TIER_NAMES
from quant_system.decision.panic_scan import _mixed_basis, daily_stock_themes
from quant_system.decision.portfolio_risk import load_risk_limits
from quant_system.decision.trend_scan import INDEX_SYMBOLS, STRATEGY, rule_version
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import PriceDataBlocked
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy import daily_loop
from quant_system.strategy.config import (
    RiskTiersConfig,
    load_loose_trend_pullback_config,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)
from quant_system.universe.config import (
    load_backtest_core_config,
    load_sector_signal_map,
    resolve_signal_etf,
)
from quant_system.universe.lifecycle import LifecycleResolver

BASES = ("SPY", "QQQ")
CASH = "SGOV"  # the cash part earns its total return
REQUIRED = (*BASES, CASH)
# preset before the first record; a message only, no code changes the config
LOOSE_LAG = -0.02  # high minus high_no_loose, cumulative return
STOCK_LAG = -0.03  # a tier minus its base alone
REVISION_TOLERANCE = 0.001
MIN_RETURN_SESSIONS = 126  # no advice on a shorter record
GATE_LABELS = {"strict": "现行", "loose": "放宽"}
# a logged entry that now recomputes as one of these was looked at and not bought, as usual
NORMAL_DECISIONS = ("accepted", "gap_skip", "stop_void")
LOOSE_MESSAGE = "放宽买点落后超过 2 个百分点，按预定规则应关闭"
STOCK_MESSAGE = "个股部分落后底仓超过 3 个百分点，建议只持有底仓"
NOTE = "模拟结果，不是你的账户；至少 6 个月后才检查，时间短分不出优劣"
_clock = NyseSessionClock()
log = logging.getLogger(__name__)


def total_return_prices(bars: pd.DataFrame) -> pd.DataFrame:
    """One symbol's open/close by session with every dividend in the returns.

    Stored prices are adjusted as of each row's own fetch and a daily update does not rewrite old
    rows, so a row fetched before an ex-date does not carry that dividend and a later one does.
    Each row is taken back to the unadjusted-for-dividends basis it shares with all the others.
    """
    ex = bars["dividend"].fillna(0) > 0
    factor = (1 - bars["dividend"] / bars["close"].shift(1))[ex].fillna(1).cumprod()
    applied_from = [_clock.session_open_utc(d.date()) for d in factor.index]
    seen = pd.to_datetime(applied_from, utc=True).searchsorted(
        pd.to_datetime(bars["fetched_at_utc"], utc=True), side="right"
    )
    basis = pd.Series([1.0, *factor], dtype=float).to_numpy()[seen]
    return bars[["open", "close"]].div(basis, axis=0)


def record_tier_forward(
    *,
    repository,
    database_path: Path,
    operations_database_path: Path,
    session: date,
    universe_paths,
    tiers: RiskTiersConfig | None = None,
) -> dict[str, Any] | None:
    """Append `session` (and any missed before it); None without an active tier. Never raises."""
    try:
        tiers = tiers or load_risk_tiers()
        if tiers.active_tier is None:
            return None
        if tiers.active_tier != "high":  # loose entries are logged only in the high tier
            return {"status": "SKIPPED", "reason": f"active_tier_is_{tiers.active_tier}"}
        with OperationsRegistry(operations_database_path) as registry:
            return _record(
                registry, repository=repository, database_path=database_path,
                session=session, universe_paths=universe_paths, tiers=tiers,
            )  # fmt: skip
    except PriceDataBlocked as error:
        return {"status": "BLOCKED", "reason": ",".join(error.report.get("blocked_reasons", []))}
    except Exception as error:  # the daily flow must not fail because of this
        log.warning("tier forward record unavailable: %s", error, exc_info=error)
        return {"status": "UNAVAILABLE", "reason": f"{type(error).__name__}: {error}"}


def _record(registry, *, repository, database_path, session, universe_paths, tiers) -> dict:
    strict_cfg = load_ratchet_trend_pullback_config()
    configs = {"strict": strict_cfg, "loose": load_loose_trend_pullback_config()}
    versions = {gate: rule_version(cfg) for gate, cfg in configs.items()}
    max_position = load_risk_limits(
        PROJECT_ROOT / "configs/portfolio/risk_limits.yaml"
    ).max_single_position_pct
    if max_position is None:
        raise ValueError("max_single_position_pct is not configured")
    commission = strict_cfg.commission_bps / 1e4
    # everything that defines the simulation: a change starts a new series
    definition = {
        "tiers": tiers.tiers.model_dump(), "rules": versions, "max_position": max_position,
        "costs": [commission, tier_account.BASE_SWITCH_COST],
        "sizing": [tier_account.CASH_BUFFER, tier_account.MIN_ORDER], "cash": CASH,
    }  # fmt: skip
    series_id = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
    stored = registry.tier_forward(series_id)
    first = date.fromisoformat(stored[0]["session"]) if stored else session
    if stored and session.isoformat() < stored[-1]["session"]:
        return {"status": "SKIPPED", "reason": "older_than_stored", "series_id": series_id}

    logged: dict[str, set] = {gate: set() for gate in configs}
    for row in registry.signal_log(strategy=STRATEGY, start_session=first, end_session=session):
        if (
            row["signal_kind"] != "entry"
            or row["symbol"] in INDEX_SYMBOLS
            or json.loads(row["payload_json"]).get("decision") != "accepted"
        ):
            continue
        for gate, version in versions.items():
            if row["rule_version"] == version:
                logged[gate].add((row["symbol"], date.fromisoformat(row["signal_session"])))

    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    themes = daily_stock_themes(
        universe_paths, as_of=session, resolver=LifecycleResolver.from_repository(repository)
    )
    stocks = sorted({symbol for keys in logged.values() for symbol, _ in keys})
    etfs = [
        resolve_signal_etf(s, themes.get(s), sector_map=sector_map, core=core) for s in stocks
    ]
    replay_start = daily_loop.replay_start_for_scan(first)
    features = load_feature_history(
        repository=repository,
        database_path=database_path,
        symbols=tuple(dict.fromkeys((*REQUIRED, *stocks, *etfs))),
        benchmark_symbol=strict_cfg.benchmark_symbol,
        start=replay_start,
        end=session,
        critical_gap_policy="block_historical",
    )
    features = features.assign(session_date_ny=pd.to_datetime(features["session_date_ny"]))
    today = features[features["session_date_ny"] == pd.Timestamp(session)]
    good = set(today.loc[today["price_quality_pass"].fillna(False).astype(bool), "symbol"])
    if missing := [s for s in REQUIRED if s not in good]:
        reason = ",".join(f"critical_price_unavailable:{s}" for s in missing)
        return {"status": "BLOCKED", "reason": reason, "series_id": series_id}

    # a split's new bar can be visible before its revised history: never store a mixed basis
    loaded = _clock.calendar.sessions_in_range(features["session_date_ny"].min(), session)
    mixed = _mixed_basis(features, session, lookback_sessions=len(loaded))
    if reasons := [mixed[s] for s in (*REQUIRED, *stocks) if s in mixed]:
        return {"status": "BLOCKED", "reason": ",".join(reasons), "series_id": series_id}

    days = pd.DatetimeIndex(_clock.calendar.sessions_in_range(first, session))
    opens, closes = (
        features.pivot(index="session_date_ny", columns="symbol", values=k).reindex(days)
        for k in ("open", "close")
    )
    for symbol in REQUIRED:
        bars = features[features["symbol"] == symbol].set_index("session_date_ny").sort_index()
        adjusted = total_return_prices(bars).reindex(days)
        opens[symbol], closes[symbol] = adjusted["open"], adjusted["close"]
    cash_rate = closes[CASH].ffill().pct_change(fill_method=None).fillna(0)

    tables, unmatched = {}, []
    frame = daily_loop.prepare_frame(features, strict_cfg)
    for gate, cfg in configs.items():
        keys = logged[gate]
        rows = pd.DataFrame(columns=["symbol", "entry_session"])
        if keys:
            events = daily_loop.run(
                frame, cfg, start=first, end=session, replay_start=replay_start,
                symbols=tuple(sorted({s for s, _ in keys})), sector_map=sector_map, core=core,
                themes=themes, suppress_open=False,
            ).events  # fmt: skip
            found = set()
            if not events.empty:
                match = [
                    (e.symbol, pd.Timestamp(e.signal_session).date()) for e in events.itertuples()
                ]
                events_decisions = list(events["decision"])
                events = events[[key in keys for key in match]]
                found = {
                    key
                    for key, decision in zip(match, events_decisions, strict=True)
                    if key in keys and decision in NORMAL_DECISIONS
                }
                if "entry_status" in events:
                    rows = events[events["entry_status"] == "entered"]
            unmatched += [f"{gate}:{s}:{d.isoformat()}" for s, d in sorted(keys - found)]
        tables[gate] = rows

    last_stored = stored[-1]["session"] if stored else ""
    open_days = [d for d in days if d.date().isoformat() > last_stored]
    if gaps := _missing_held_bars(features, tables, logged, open_days):
        reason = ",".join(f"held_price_unavailable:{s}:{d}" for s, d in gaps)
        return {"status": "BLOCKED", "reason": reason, "series_id": series_id}

    low, mid, high = tiers.tiers.low, tiers.tiers.mid, tiers.tiers.high
    no_loose = high.model_copy(update={"loose_risk_per_trade": None, "loose_total_cap": None})
    none = pd.DataFrame(columns=["symbol", "entry_session"])
    both = (tables["strict"], tables["loose"])
    variants = {
        "low": (low, *both), "mid": (mid, *both), "high": (high, *both),
        "high_no_loose": (no_loose, *both),
        "high_base": (high, none, none), "low_base": (low, none, none),
        "mid_base": (mid, none, none),
    }  # fmt: skip
    cutoff = _clock.available_at_utc(session).isoformat()
    created = datetime.now(UTC).isoformat()
    appended, warnings = [], []
    for variant, (tier, strict, loose) in variants.items():
        daily, _ = tier_account.simulate(
            tier, opens, closes, cash_rate, strict, loose,
            max_position=max_position, commission=commission, by_symbol=True,
        )  # fmt: skip
        # the first session is the record's starting point: nav 1 at its close
        nav = {d.date().isoformat(): v for d, v in (daily["nav"] / daily["nav"].iloc[0]).items()}
        old = [r for r in stored if r["variant"] == variant]
        # day returns, not levels: one revision is one warning, and a later one still shows
        for before, row in itertools.pairwise(old):
            kept = row["nav"] / before["nav"] - 1
            again = nav[row["session"]] / nav[before["session"]] - 1
            if abs((1 + again) / (1 + kept) - 1) > REVISION_TOLERANCE:
                warnings.append(
                    f"{variant} {row['session']}: 当日收益已存 {kept:+.2%}，"
                    f"按现在的价格重算为 {again:+.2%}；保留已存值"
                )
        last = old[-1] if old else None
        scale = last["nav"] / nav[last["session"]] if last else 1.0
        for day, row in daily.iterrows():
            text = day.date().isoformat()
            if last and text <= last["session"]:
                continue
            appended.append({
                "series_id": series_id, "session": text, "variant": variant,
                "nav": float(nav[text] * scale), "invested": float(row["invested"]),
                "names": int(row["names"]), "data_cutoff_utc": cutoff, "created_at_utc": created,
            })  # fmt: skip
    gaps_found = []
    if appended and stored:
        gaps_found = _scan_gaps(registry, versions, days, since=stored[-1]["session"], to=session)
    note = "\n".join((*warnings, *gaps_found)) or None
    count = registry.append_tier_forward([row | {"revision": note} for row in appended])
    return {
        "status": "RECORDED",
        "series_id": series_id,
        "appended_rows": count,
        "revision_warnings": warnings,
        "scan_gaps": gaps_found,
        "unmatched_entries": unmatched,
    }


def _scan_gaps(registry, versions, days, *, since: str, to: date) -> list[str]:
    """Signal days in [since, to) without a completed scan: their entries are unknown.

    Reported rather than blocked: a missed scan cannot be redone, so blocking would never end.
    """
    # all of the strategy's records: a series' first day can be the missed one
    marked = {
        (row["signal_session"], row["rule_version"])
        for row in registry.signal_log(strategy=STRATEGY)
        if row["signal_kind"] == "alert" and row["event_code"] == "scan_completed"
    }
    if not marked:
        return []
    # shortcut: days before the first marker predate this logging and cannot be judged.
    first = max(since, min(day for day, _ in marked))
    found = []
    for day in (d.date().isoformat() for d in days):
        if not first <= day < to.isoformat():
            continue
        if missed := [GATE_LABELS[g] for g, v in versions.items() if (day, v) not in marked]:
            which = "/".join(missed)
            found.append(f"{day}：没有扫描记录（{which}），这天的买点未知，不是没有买点")
    return found


def _missing_held_bars(features, tables, logged, days) -> list[tuple[str, str]]:
    """(symbol, session) without a good bar where a simulated holding or a due entry needs one.

    Valuing on the previous close would lose that day's return for good in an append-only record.
    shortcut: a delisted or long-halted holding blocks the record until it is handled by hand.
    """
    passed = features[features["price_quality_pass"].fillna(False).astype(bool)]
    good = set(zip(passed["symbol"], passed["session_date_ny"], strict=True))
    due = {
        (symbol, pd.Timestamp(_clock.next_session(signal)))
        for keys in logged.values()
        for symbol, signal in keys
    }
    needed = {(symbol, day) for symbol, day in due if day in days}
    for table in tables.values():
        for row in table.to_dict("records"):
            entry = pd.Timestamp(row["entry_session"])
            exit_ = row["exit_session"]
            needed |= {
                (row["symbol"], day)
                for day in days
                if entry <= day and (pd.isna(exit_) or day <= pd.Timestamp(exit_))
            }
    return [(s, d.date().isoformat()) for s, d in sorted(needed - good)]


def tier_forward_summary(operations_database_path: Path) -> dict[str, Any] | None:
    """The latest written series, read-only; None without one."""
    try:
        uri = Path(operations_database_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            rows = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM tier_forward WHERE series_id = (SELECT series_id FROM "
                    "tier_forward ORDER BY created_at_utc DESC LIMIT 1) ORDER BY session"
                )
            ]
    except sqlite3.Error:  # no database or no table yet
        return None
    if not rows:
        return None
    total = {row["variant"]: row["nav"] - 1 for row in rows}  # the last session wins
    pairs = [("high", "high_no_loose", LOOSE_LAG, LOOSE_MESSAGE)]
    pairs += [(t, f"{t}_base", STOCK_LAG, STOCK_MESSAGE) for t in ("high", "mid", "low")]
    differences = {f"{a}_minus_{b}": total[a] - total[b] for a, b, *_ in pairs}
    sessions = len({row["session"] for row in rows})
    messages = [
        f"{TIER_NAMES[a]}档：{message}"
        for a, b, lag, message in pairs
        # the first session is the starting point, not a return
        if sessions - 1 >= MIN_RETURN_SESSIONS and total[a] - total[b] < lag
    ]
    revisions = dict.fromkeys(
        line for row in rows if row["revision"] for line in row["revision"].split("\n")
    )
    return {
        "series_id": rows[0]["series_id"],
        "series_start": rows[0]["session"],
        "last_session": rows[-1]["session"],
        "sessions": sessions,
        "cumulative_return": total,
        "differences": differences,
        "messages": messages,
        "revision_warnings": list(revisions),
        "note": NOTE,
    }
