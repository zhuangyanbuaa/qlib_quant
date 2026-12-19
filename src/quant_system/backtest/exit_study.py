"""R1.2 exit study (dev period only): E1 entry x exit rules vs buy-and-hold.

Decisions are made on the close of t and filled at the open of t+1. Raw bars are first aligned
to the complete NYSE session calendar (a missing or quality-failing bar stays NaN, never filled)
via ``features.session_bars``, and only then turned into features, so that row position equals
session index and no rolling window spans a gap. No bar after ``data_end`` is ever read. A symbol
must have a valid bar at the dev end and warmed-up inputs at the entry start, otherwise it is
reported as ``insufficient_coverage`` and counts against the eligible share.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.levels_validation import bootstrap_diff, by_quarter
from quant_system.backtest.signal_outcomes import buy_fill, sell_fill
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.session_bars import prepare_session_bars
from quant_system.features.technical import build_technical_features
from quant_system.quality.prices import price_quality_mask
from quant_system.settings import PROJECT_ROOT
from quant_system.strategy.config import load_trend_pullback_config
from quant_system.strategy.exits import RULE_UNAVAILABLE, RULES, giveback, scan_exit
from quant_system.strategy.trend_entry import e1_entry_decision, e1_state_series
from quant_system.universe.config import RotationConfig

DEV_ENTRY_START = date(2010, 3, 1)
DEV_ENTRY_END = date(2019, 12, 31)
DEV_DATA_END = date(2020, 12, 31)
TRADING_DAYS_PER_YEAR = 252
BOOTSTRAP_SEED = 20261212
BOOTSTRAP_DRAWS = 5000

CANDIDATES = ("chandelier_3", "chandelier_4", "ma50_break", "profit_lock")
CONTROLS = ("hold_252", "hold_5")
COMPARATOR = "hold_252"
SIMPLICITY_ORDER = ("ma50_break", "chandelier_4", "chandelier_3", "profit_lock")
DECIDING_POPULATIONS = ("etfs", "basket_b")
BUY_HOLD = "buy_hold"
EPISODES: dict[str, tuple[date, date]] = {
    "2011-07..10": (date(2011, 7, 1), date(2011, 10, 31)),
    "2015-08..2016-02": (date(2015, 8, 1), date(2016, 2, 29)),
    "2018-10..12": (date(2018, 10, 1), date(2018, 12, 31)),
}
TRADE_COST_CONFIG = PROJECT_ROOT / "configs/strategy/trend_pullback.yaml"
FEATURE_COLUMNS = ("open", "high", "low", "close", "volume", "ma50", "ma50_slope20", "atr20")


@dataclass(frozen=True)
class StudyParams:
    cooldown_sessions: int
    max_hold: int
    slippage: float
    commission: float
    entry_start: date = DEV_ENTRY_START
    entry_end: date = DEV_ENTRY_END
    data_end: date = DEV_DATA_END
    min_round_trips: int = 3
    min_eligible_share: float = 0.8
    max_dd_ratio: float = 0.75
    max_cagr_gap_pp: float = 2.0
    tie_margin: float = 0.05
    n_boot: int = BOOTSTRAP_DRAWS
    seed: int = BOOTSTRAP_SEED

    @classmethod
    def from_config(cls, rotation: RotationConfig, cost_path: Path = TRADE_COST_CONFIG):
        costs = load_trend_pullback_config(cost_path)
        return cls(
            cooldown_sessions=rotation.e1.cooldown_sessions,
            max_hold=rotation.exits.max_hold_sessions,
            slippage=costs.slippage_bps / 1e4,
            commission=costs.commission_bps / 1e4,
        )


@dataclass
class SymbolSeries:
    """Daily return series over the study window for one symbol (cash earns 0%)."""

    symbol: str
    dates: pd.DatetimeIndex
    returns: dict[str, np.ndarray]
    round_trips: dict[str, int]
    in_market: dict[str, float] = field(default_factory=dict)
    input_unavailable_days: dict[str, int] = field(default_factory=dict)
    rule_unavailable_trades: dict[str, int] = field(default_factory=dict)


def _calendar(first: date, last: date) -> pd.DatetimeIndex:
    index = pd.DatetimeIndex(NyseSessionClock().calendar.sessions_in_range(first, last))
    return index.tz_localize(None) if index.tz is not None else index


def align_to_sessions(frame: pd.DataFrame, sessions: pd.DatetimeIndex) -> pd.DataFrame:
    """One row per NYSE session; missing, stale or quality-failing bars become all-NaN rows."""
    dates = pd.to_datetime(frame["session_date_ny"])
    if dates.duplicated().any():
        raise ValueError("duplicate session rows in symbol frame")
    usable = price_quality_mask(frame)
    if "critical_prices_available" in frame:
        usable &= frame["critical_prices_available"].fillna(False).astype(bool)
    values = frame[list(FEATURE_COLUMNS)].apply(pd.to_numeric, errors="coerce")
    values[~usable.to_numpy(bool)] = np.nan
    values.index = pd.DatetimeIndex(dates)
    aligned = values.reindex(sessions)
    aligned.insert(0, "session_date_ny", sessions)
    return aligned.reset_index(drop=True)


def coverage_gap(frame: pd.DataFrame, params: StudyParams) -> str | None:
    """Reason a session-aligned frame cannot serve the dev study, or None when it covers it.

    ``frame`` must end at the dev data end. ``early_end``: no valid bar there (the series ended
    or went stale before the dev end). ``late_start``: E1 / atr20 inputs are not available on the
    signal session before the entry start.
    """
    sessions = pd.DatetimeIndex(frame["session_date_ny"])
    usable = np.isfinite(frame[["open", "close"]].to_numpy(float)).all(axis=1)
    inputs = np.isfinite(frame[["ma50", "ma50_slope20", "atr20"]].to_numpy(float)).all(axis=1)
    entry = int(sessions.searchsorted(pd.Timestamp(params.entry_start)))
    if entry == 0 or entry >= len(frame) or not (usable[entry - 1] and inputs[entry - 1]):
        return "late_start"
    if not usable[-1]:
        return "early_end"
    return None


def _chain(
    ret: np.ndarray,
    close: np.ndarray,
    fill: int,
    exit_fill: int,
    entry_cost: float,
    exit_net: float,
) -> None:
    """Daily returns of one position held from the fill-session open to the exit fill."""
    ref = entry_cost
    for day in range(fill, exit_fill + 1):
        price = exit_net if day == exit_fill else close[day]
        if np.isfinite(price):
            ret[day] = price / ref - 1.0
            if day < exit_fill:
                ref = close[day]


def _highest_close(close: np.ndarray, fill: int, last: int) -> float:
    window = close[fill : last + 1]
    window = window[np.isfinite(window)]
    return float(window.max()) if len(window) else float("nan")


def _rule_function(rule: str, params: StudyParams):
    return partial(RULES[rule], max_hold=params.max_hold)


def simulate_rule(
    symbol: str,
    frame: pd.DataFrame,
    rule: str,
    params: StudyParams,
    snapshot_run_id: str,
    window: tuple[int, int],
) -> tuple[list[dict], np.ndarray, dict[str, int]]:
    """E1 entry plus `rule` exit; returns trade rows, daily returns over `frame` and counts.

    Counts: ``input_unavailable_days`` (held days the rule lacked inputs) and
    ``rule_unavailable_trades`` (entries skipped because the rule cannot be evaluated for them,
    e.g. a missing signal-session ATR for profit_lock; the entry is not taken and t advances).
    """
    w0, w1 = window
    sessions = pd.DatetimeIndex(frame["session_date_ny"])
    open_ = frame["open"].to_numpy(float)
    close = frame["close"].to_numpy(float)
    state = e1_state_series(frame).to_numpy(bool)
    # Unavailable rows are all-NaN after alignment, so these columns carry every rule input.
    rule_frame = frame[["session_date_ny", "close", "ma50", "atr20"]]
    function = _rule_function(rule, params)
    comm, slip = params.commission, params.slippage
    returns = np.zeros(len(frame))
    trades: list[dict] = []
    counts = {"input_unavailable_days": 0, "rule_unavailable_trades": 0}
    last_exit_fill: pd.Timestamp | None = None
    t = max(w0 - 1, 0)
    while t + 1 <= w1 and sessions[t + 1].date() <= params.entry_end:
        fill = t + 1
        valid_open = np.isfinite(open_[fill]) and open_[fill] > 0
        if not (state[t] and valid_open) or not e1_entry_decision(
            frame,
            sessions[t],
            is_flat=True,
            last_exit_fill_session=last_exit_fill,
            cooldown_sessions=params.cooldown_sessions,
        ):
            t += 1
            continue
        entry_price = buy_fill(open_[fill], slip)
        # Rules read only rows from the signal session on; the slice keeps them identical.
        stop = min(w1, fill + params.max_hold)
        found, missing = scan_exit(
            function, entry_price, sessions[t], sessions[fill], rule_frame.iloc[t : stop + 1]
        )
        if found is not None and found.reason == RULE_UNAVAILABLE:
            counts["rule_unavailable_trades"] += 1
            t += 1
            continue
        counts["input_unavailable_days"] += missing
        exit_signal = w1 if found is None else int(sessions.get_loc(found.t))
        exit_fill = None
        if found is not None and exit_signal < w1:
            later = np.flatnonzero(np.isfinite(open_[exit_signal + 1 : w1 + 1]))
            exit_fill = exit_signal + 1 + int(later[0]) if len(later) else None
        forced = exit_fill is None
        if forced:
            exit_signal = exit_fill = w1
            exit_price = sell_fill(close[w1], slip)
            reason = "forced_dev_end"
        else:
            exit_price = sell_fill(open_[exit_fill], slip)
            reason = found.reason
        entry_cost, exit_net = entry_price * (1 + comm), exit_price * (1 - comm)
        _chain(returns, close, fill, exit_fill, entry_cost, exit_net)
        peak = _highest_close(close, fill, exit_signal)
        mfe_value = peak / entry_price - 1.0
        realized = exit_net / entry_cost - 1.0
        trades.append(
            {
                "symbol": symbol,
                "rule": rule,
                "snapshot_run_id": snapshot_run_id,
                "signal_session": sessions[t].date().isoformat(),
                "earliest_order_session": sessions[t + 1].date().isoformat(),
                "fill_session": sessions[fill].date().isoformat(),
                "exit_signal_session": sessions[exit_signal].date().isoformat(),
                "exit_fill_session": sessions[exit_fill].date().isoformat(),
                "entry_fill_price": entry_price,
                "exit_fill_price": exit_price,
                "reason": reason,
                "forced_dev_end": forced,
                "mfe": mfe_value,
                "realized": realized,
                "giveback": giveback(mfe_value, realized),
                "held_sessions": exit_fill - fill,
            }
        )
        if forced:
            break
        last_exit_fill = sessions[exit_fill]
        t = exit_fill
    return trades, returns, counts


def buy_and_hold_returns(frame: pd.DataFrame, window: tuple[int, int], params: StudyParams):
    w0, w1 = window
    open_, close = frame["open"].to_numpy(float), frame["close"].to_numpy(float)
    returns = np.zeros(len(frame))
    entry = buy_fill(open_[w0], params.slippage) * (1 + params.commission)
    exit_net = sell_fill(close[w1], params.slippage) * (1 - params.commission)
    _chain(returns, close, w0, w1, entry, exit_net)
    return returns


def study_window(frame: pd.DataFrame, params: StudyParams) -> tuple[int, int] | None:
    """(first fill-capable session, last usable session) or None without enough data."""
    sessions = pd.DatetimeIndex(frame["session_date_ny"])
    usable = np.isfinite(frame[["open", "close"]].to_numpy(float)).all(axis=1)
    inputs = frame[["ma50", "ma50_slope20", "atr20"]].to_numpy(float)
    warm = usable & np.isfinite(inputs).all(axis=1)
    last = np.flatnonzero(usable & (sessions.date <= params.data_end))
    if len(last) == 0:
        return None
    first = [
        i
        for i in range(1, len(frame))
        if sessions[i].date() >= params.entry_start and usable[i] and warm[i - 1]
    ]
    if not first or first[0] >= last[-1]:
        return None
    return first[0], int(last[-1])


def study_symbol(
    symbol: str, frame: pd.DataFrame, params: StudyParams, snapshot_run_id: str
) -> tuple[SymbolSeries, list[dict]] | None:
    """Simulate every candidate and control rule plus buy-and-hold for one aligned frame."""
    window = study_window(frame, params)
    if window is None:
        return None
    w0, w1 = window
    sl = slice(w0, w1 + 1)
    dates = pd.DatetimeIndex(frame["session_date_ny"])[sl]
    returns: dict[str, np.ndarray] = {BUY_HOLD: buy_and_hold_returns(frame, window, params)[sl]}
    trips: dict[str, int] = {}
    held: dict[str, float] = {}
    missing_days: dict[str, int] = {}
    unavailable: dict[str, int] = {}
    rows: list[dict] = []
    for rule in (*CANDIDATES, *CONTROLS):
        trades, ret, counts = simulate_rule(symbol, frame, rule, params, snapshot_run_id, window)
        missing_days[rule] = counts["input_unavailable_days"]
        unavailable[rule] = counts["rule_unavailable_trades"]
        returns[rule] = ret[sl]
        trips[rule] = len(trades)
        held[rule] = sum(t["held_sessions"] + 1 for t in trades) / len(dates)
        rows.extend(trades)
    return SymbolSeries(symbol, dates, returns, trips, held, missing_days, unavailable), rows


# --- statistics ----------------------------------------------------------------------------


def compute_metrics(returns: np.ndarray) -> dict:
    nan = float("nan")
    if len(returns) == 0:
        return {"cagr": nan, "max_dd": nan, "mar": nan, "total_return": nan, "sessions": 0}
    equity = np.cumprod(1.0 + returns)
    peak = np.maximum.accumulate(np.concatenate(([1.0], equity)))[1:]
    max_dd = float(np.max(1.0 - equity / peak))
    cagr = float(equity[-1] ** (TRADING_DAYS_PER_YEAR / len(returns)) - 1.0)
    mar = cagr / max_dd if max_dd > 0 else nan
    return {
        "cagr": cagr,
        "max_dd": max_dd,
        "mar": mar,
        "total_return": float(equity[-1] - 1.0),
        "sessions": len(returns),
    }


def _keep_mask(dates: pd.DatetimeIndex, drop: tuple[date, date] | None) -> np.ndarray:
    if drop is None:
        return np.ones(len(dates), dtype=bool)
    lo, hi = pd.Timestamp(drop[0]), pd.Timestamp(drop[1])
    return ~((dates >= lo) & (dates <= hi))


def _median(values: Sequence[float]) -> float:
    finite = [v for v in values if v is not None and math.isfinite(v)]
    return float(np.median(finite)) if finite else float("nan")


def compare_population(
    members: Sequence[str],
    series: Mapping[str, SymbolSeries],
    rule: str,
    params: StudyParams,
    *,
    control: str = COMPARATOR,
    drop: tuple[date, date] | None = None,
) -> dict:
    """The three numeric R1 comparisons for one rule over one population."""
    ratios, gaps, mars, control_mars, eligible, excluded = [], [], [], [], [], []
    for symbol in members:
        item = series.get(symbol)
        if item is None:
            excluded.append({"symbol": symbol, "reason": "no_data"})
            continue
        if item.round_trips[rule] < params.min_round_trips:
            trips = item.round_trips[rule]
            excluded.append({"symbol": symbol, "reason": "few_round_trips", "round_trips": trips})
            continue
        keep = _keep_mask(item.dates, drop)
        mine = compute_metrics(item.returns[rule][keep])
        hold = compute_metrics(item.returns[BUY_HOLD][keep])
        ctl = compute_metrics(item.returns[control][keep])
        eligible.append(symbol)
        ratios.append(mine["max_dd"] / hold["max_dd"] if hold["max_dd"] > 0 else float("nan"))
        gaps.append((hold["cagr"] - mine["cagr"]) * 100.0)
        mars.append(mine["mar"])
        control_mars.append(ctl["mar"])
    share = len(eligible) / len(members) if members else 0.0
    median_ratio, median_gap = _median(ratios), _median(gaps)
    median_mar, median_control = _median(mars), _median(control_mars)
    checks = {
        "max_dd_ratio": bool(median_ratio <= params.max_dd_ratio),
        "cagr_gap_pp": bool(median_gap <= params.max_cagr_gap_pp),
        "mar_vs_control": bool(median_mar >= median_control),
    }
    return {
        "eligible": eligible,
        "excluded": excluded,
        "eligible_share": share,
        "eligible_ok": bool(share >= params.min_eligible_share),
        "median_max_dd_ratio": median_ratio,
        "median_cagr_gap_pp": median_gap,
        "median_mar": median_mar,
        "median_control_mar": median_control,
        "checks": checks,
    }


def evaluate_population(
    members: Sequence[str],
    series: Mapping[str, SymbolSeries],
    rule: str,
    params: StudyParams,
    episodes: Mapping[str, tuple[date, date]] = EPISODES,
) -> dict:
    full = compare_population(members, series, rule, params)
    robustness = {}
    for name, window in episodes.items():
        part = compare_population(members, series, rule, params, drop=window)
        reversed_checks = [k for k, v in full["checks"].items() if part["checks"][k] != v]
        robustness[name] = {
            "checks": part["checks"],
            "median_max_dd_ratio": part["median_max_dd_ratio"],
            "median_cagr_gap_pp": part["median_cagr_gap_pp"],
            "median_mar": part["median_mar"],
            "median_control_mar": part["median_control_mar"],
            "reversed": reversed_checks,
        }
    robust = all(not item["reversed"] for item in robustness.values())
    passed = full["eligible_ok"] and all(full["checks"].values()) and robust
    return {**full, "episode_robust": robust, "episode_removal": robustness, "passed": passed}


def select_rule(
    evaluation: Mapping[str, Mapping[str, dict]],
    params: StudyParams,
    populations: Sequence[str] = DECIDING_POPULATIONS,
) -> dict:
    """Best mean of population median MARs among rules passing everywhere; ties -> simpler."""
    scores, passers = {}, []
    for rule in CANDIDATES:
        cells = [evaluation[p][rule] for p in populations]
        scores[rule] = float(np.mean([c["median_mar"] for c in cells]))
        if all(c["passed"] for c in cells):
            passers.append(rule)
    if not passers:
        return {"chosen": None, "passers": [], "scores": scores, "tied": []}
    best = max(scores[r] for r in passers)
    tied = [r for r in passers if best - scores[r] <= params.tie_margin]
    chosen = min(tied, key=SIMPLICITY_ORDER.index)
    return {"chosen": chosen, "passers": passers, "scores": scores, "tied": tied}


# --- tables ----------------------------------------------------------------------------------


def mean_overlap(trades: pd.DataFrame, sessions: pd.DatetimeIndex) -> float:
    """Average number of concurrently open trades over sessions with at least one open trade."""
    if trades.empty:
        return float("nan")
    delta = np.zeros(len(sessions) + 1)
    start = sessions.searchsorted(pd.to_datetime(trades["fill_session"]))
    end = sessions.searchsorted(pd.to_datetime(trades["exit_fill_session"]), side="right")
    np.add.at(delta, start, 1)
    np.add.at(delta, end, -1)
    open_count = np.cumsum(delta)[:-1]
    busy = open_count[open_count > 0]
    return float(busy.mean()) if len(busy) else float("nan")


def metric_rows(series: Mapping[str, SymbolSeries]) -> list[dict]:
    rows = []
    for symbol, item in sorted(series.items()):
        bh = compute_metrics(item.returns[BUY_HOLD])
        for rule in (*CANDIDATES, *CONTROLS):
            mine = compute_metrics(item.returns[rule])
            rows.append(
                {
                    "symbol": symbol,
                    "rule": rule,
                    "cagr": mine["cagr"],
                    "max_dd": mine["max_dd"],
                    "mar": mine["mar"],
                    "time_in_market": item.in_market[rule],
                    "round_trips": item.round_trips[rule],
                    "bh_cagr": bh["cagr"],
                    "bh_max_dd": bh["max_dd"],
                    "bh_mar": bh["mar"],
                }
            )
    return rows


def availability_rows(series: Mapping[str, SymbolSeries]) -> list[dict]:
    rows = []
    for rule in (*CANDIDATES, *CONTROLS):
        mine = {s: item for s, item in sorted(series.items())}
        skipped = {s: i.rule_unavailable_trades.get(rule, 0) for s, i in mine.items()}
        rows.append(
            {
                "rule": rule,
                "input_unavailable_days": sum(
                    i.input_unavailable_days.get(rule, 0) for i in mine.values()
                ),
                "rule_unavailable_trades": sum(skipped.values()),
                "rule_unavailable_symbols": [s for s, n in skipped.items() if n],
            }
        )
    return rows


def mfe_rows(trades: pd.DataFrame, populations: Mapping[str, Sequence[str]]) -> list[dict]:
    rows = []
    for name, members in populations.items():
        for rule in (*CANDIDATES, *CONTROLS):
            part = trades[(trades["rule"] == rule) & trades["symbol"].isin(members)]
            positive = part[part["mfe"] > 0]
            rows.append(
                {
                    "population": name,
                    "rule": rule,
                    "trades": len(part),
                    "median_mfe": _median(part["mfe"].tolist()),
                    "median_realized": _median(part["realized"].tolist()),
                    "median_giveback": _median(positive["giveback"].tolist()),
                    "mfe_nonpositive": int((part["mfe"] <= 0).sum()),
                    "forced_dev_end": int(part["forced_dev_end"].sum()),
                }
            )
    return rows


def episode_rows(
    series: Mapping[str, SymbolSeries], populations: Mapping[str, Sequence[str]]
) -> list[dict]:
    rows = []
    for name, members in populations.items():
        for episode, window in EPISODES.items():
            for rule in (BUY_HOLD, *CANDIDATES, *CONTROLS):
                stats = []
                for symbol in members:
                    item = series.get(symbol)
                    if item is None:
                        continue
                    inside = ~_keep_mask(item.dates, window)
                    if inside.any():
                        stats.append(compute_metrics(item.returns[rule][inside]))
                rows.append(
                    {
                        "population": name,
                        "episode": episode,
                        "rule": rule,
                        "symbols": len(stats),
                        "median_return": _median([s["total_return"] for s in stats]),
                        "median_max_dd": _median([s["max_dd"] for s in stats]),
                    }
                )
    return rows


def bootstrap_rows(
    trades: pd.DataFrame,
    populations: Mapping[str, Sequence[str]],
    sessions: pd.DatetimeIndex,
    params: StudyParams,
) -> list[dict]:
    """Display only: per-trade return minus the hold_252 control, entry-quarter blocks."""
    rows = []

    def blocks(part: pd.DataFrame):
        return by_quarter(pd.to_datetime(part["fill_session"]), part["realized"])

    for name in DECIDING_POPULATIONS:
        pool = trades[trades["symbol"].isin(populations[name])]
        control = pool[pool["rule"] == COMPARATOR]
        for rule in CANDIDATES:
            mine = pool[pool["rule"] == rule]
            a, b = blocks(mine), blocks(control)
            result = bootstrap_diff(a, b, n_boot=params.n_boot, seed=params.seed)
            rows.append(
                {
                    "population": name,
                    "rule": rule,
                    "quarters": len(set(a) | set(b)),
                    "mean_overlap": mean_overlap(mine, sessions),
                    "median_realized": _median(mine["realized"].tolist()),
                    "median_control_realized": _median(control["realized"].tolist()),
                    **result,
                }
            )
    return rows


# --- orchestration ---------------------------------------------------------------------------


def run_exit_study(
    features: pd.DataFrame,
    populations: Mapping[str, Sequence[str]],
    params: StudyParams,
    snapshot_run_id: str,
    meta: Mapping[str, object] | None = None,
    progress: Callable[[str], None] = lambda message: None,
) -> tuple[dict, pd.DataFrame]:
    """Run the dev study; bars after ``params.data_end`` are dropped before anything else."""
    frame = features[pd.to_datetime(features["session_date_ny"]).dt.date <= params.data_end]
    frame = frame.assign(symbol=frame["symbol"].astype(str).str.upper())
    needed = sorted({s for members in populations.values() for s in members})
    series: dict[str, SymbolSeries] = {}
    insufficient: list[dict] = []
    all_trades: list[dict] = []
    for symbol in needed:
        part = frame[frame["symbol"] == symbol].sort_values("session_date_ny")
        if part.empty:
            continue
        first = pd.to_datetime(part["session_date_ny"]).min().date()
        sessions = _calendar(first, params.data_end)
        bars = prepare_session_bars(part, sessions)
        features_ = build_technical_features(bars, benchmark_symbol=symbol)
        aligned = features_[["session_date_ny", *FEATURE_COLUMNS]].reset_index(drop=True)
        reason = coverage_gap(aligned, params)
        if reason is not None:
            insufficient.append({"symbol": symbol, "reason": reason})
            progress(f"{symbol}: insufficient coverage ({reason})")
            continue
        result = study_symbol(symbol, aligned, params, snapshot_run_id)
        if result is None:
            insufficient.append({"symbol": symbol, "reason": "late_start"})
            continue
        series[symbol], rows = result
        all_trades.extend(rows)
        progress(f"{symbol}: {len(rows)} trades across {len(CANDIDATES) + len(CONTROLS)} rules")
    trades = pd.DataFrame(all_trades)
    if trades.empty:
        trades = pd.DataFrame(columns=_TRADE_COLUMNS)
    trades = trades.sort_values(
        ["rule", "symbol", "fill_session"], ignore_index=True, kind="stable"
    )

    evaluation = {
        name: {rule: evaluate_population(members, series, rule, params) for rule in CANDIDATES}
        for name, members in populations.items()
    }
    selection = select_rule(evaluation, params)
    calendar = _calendar(date(2008, 1, 1), params.data_end)
    multiplicity = len(CANDIDATES) * len(DECIDING_POPULATIONS)
    report = {
        "meta": {
            **(meta or {}),
            "snapshot_run_id": snapshot_run_id,
            "period": "dev",
            "entry_start": params.entry_start.isoformat(),
            "entry_end": params.entry_end.isoformat(),
            "data_end": params.data_end.isoformat(),
            "cooldown_sessions": params.cooldown_sessions,
            "max_hold_sessions": params.max_hold,
            "slippage": params.slippage,
            "commission": params.commission,
            "candidates": list(CANDIDATES),
            "controls": list(CONTROLS),
            "comparator": COMPARATOR,
            "multiple_comparisons": multiplicity,
            "bootstrap": {"draws": params.n_boot, "seed": params.seed, "block": "entry quarter"},
            "cash_return": 0.0,
        },
        "populations": {
            name: {
                "members": list(members),
                "decides": name in DECIDING_POPULATIONS,
                "missing": [s for s in members if s not in series],
                "insufficient_coverage": [
                    item for item in insufficient if item["symbol"] in members
                ],
            }
            for name, members in populations.items()
        },
        "insufficient_coverage": insufficient,
        "metrics": metric_rows(series),
        "availability": availability_rows(series),
        "mfe_giveback": mfe_rows(trades, populations),
        "episodes": episode_rows(series, populations),
        "evaluation": evaluation,
        "selection": selection,
        "bootstrap": bootstrap_rows(trades, populations, calendar, params),
        "trade_count": len(trades),
    }
    return report, trades


_TRADE_COLUMNS = [
    "symbol", "rule", "snapshot_run_id", "signal_session", "earliest_order_session",
    "fill_session", "exit_signal_session", "exit_fill_session", "entry_fill_price",
    "exit_fill_price", "reason", "forced_dev_end", "mfe", "realized", "giveback",
    "held_sessions",
]  # fmt: skip


def _clean(value):
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_clean(v) for v in value]
    if isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, pd.Timestamp | date):
        return value.isoformat()
    return value


def to_json(payload) -> str:
    return json.dumps(_clean(payload), indent=2, ensure_ascii=False, allow_nan=False)


def trades_payload(trades: pd.DataFrame) -> list[dict]:
    return trades.astype(object).where(trades.notna(), None).to_dict("records")


def _fmt(value, spec: str = ".3f") -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "n/a"
    return format(value, spec)


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    lines = [
        "# R1.2 exit study (dev)",
        "",
        f"- snapshot_run_id: {meta['snapshot_run_id']}",
        f"- entries {meta['entry_start']}..{meta['entry_end']}; no bars after {meta['data_end']}"
        " (open trades force-closed, flagged forced_dev_end)",
        f"- cooldown {meta['cooldown_sessions']} sessions, max hold {meta['max_hold_sessions']},"
        f" slippage {meta['slippage']:.4%}, commission {meta['commission']:.4%}, cash 0%",
        f"- multiple comparisons: {meta['multiple_comparisons']}"
        f" ({len(meta['candidates'])} rules x {len(DECIDING_POPULATIONS)} populations)",
        "",
        "## Pass table (ETFs and basket B decide; basket A and semiconductors are display only)",
        "",
        "| population | rule | eligible | DD ratio med | CAGR gap pp med | MAR med | "
        "MAR E1+hold_252 | episode robust | pass |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, rules in report["evaluation"].items():
        for rule, e in rules.items():
            total = len(e["eligible"]) + len(e["excluded"])
            lines.append(
                f"| {name} | {rule} | {len(e['eligible'])}/{total}"
                f" | {_fmt(e['median_max_dd_ratio'])} | {_fmt(e['median_cagr_gap_pp'], '.2f')}"
                f" | {_fmt(e['median_mar'])} | {_fmt(e['median_control_mar'])}"
                f" | {'yes' if e['episode_robust'] else 'NO'}"
                f" | {'PASS' if e['passed'] else 'fail'} |"
            )
    lines += ["", "## Excluded symbols", ""]
    for name, rules in report["evaluation"].items():
        for rule, e in rules.items():
            if e["excluded"]:
                text = ", ".join(f"{x['symbol']} ({x['reason']})" for x in e["excluded"])
                lines.append(f"- {name} / {rule}: {text}")
    selection = report["selection"]
    lines += [
        "",
        "## Selection",
        "",
        f"- chosen: {selection['chosen'] or 'none (Track A stops; positions keep today exits)'}",
        f"- passers: {', '.join(selection['passers']) or 'none'};"
        f" within tie margin: {', '.join(selection['tied']) or 'none'}",
        "- mean of population median MAR: "
        + ", ".join(f"{k} {_fmt(v)}" for k, v in selection["scores"].items()),
        "",
        "## MFE / giveback (median over trades; MFE <= 0 counted separately)",
        "",
        "| population | rule | trades | MFE | realized | giveback | MFE<=0 | forced |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in report["mfe_giveback"]:
        lines.append(
            f"| {r['population']} | {r['rule']} | {r['trades']} | {_fmt(r['median_mfe'])}"
            f" | {_fmt(r['median_realized'])} | {_fmt(r['median_giveback'])}"
            f" | {r['mfe_nonpositive']} | {r['forced_dev_end']} |"
        )
    lines += [
        "",
        "## Episodes (median over symbols)",
        "",
        "| population | episode | rule | symbols | return | max DD |",
        "|---|---|---|---|---|---|",
    ]
    for r in report["episodes"]:
        lines.append(
            f"| {r['population']} | {r['episode']} | {r['rule']} | {r['symbols']}"
            f" | {_fmt(r['median_return'])} | {_fmt(r['median_max_dd'])} |"
        )
    boot = meta["bootstrap"]
    lines += [
        "",
        f"## Bootstrap vs hold_252 (display only; {boot['draws']} draws, seed {boot['seed']},"
        " entry-quarter blocks, 95% interval)",
        "",
        "| population | rule | quarters | mean overlap | diff | lo | hi |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in report["bootstrap"]:
        lines.append(
            f"| {r['population']} | {r['rule']} | {r['quarters']}"
            f" | {_fmt(r['mean_overlap'], '.2f')}"
            f" | {_fmt(r['point'], '.4f')} | {_fmt(r['lo'], '.4f')} | {_fmt(r['hi'], '.4f')} |"
        )
    lines += [
        "",
        "## Rule input availability",
        "",
        "| rule | input_unavailable days | rule_unavailable trades (not entered) | symbols |",
        "|---|---|---|---|",
    ]
    for r in report["availability"]:
        symbols = ", ".join(r["rule_unavailable_symbols"]) or "-"
        lines.append(
            f"| {r['rule']} | {r['input_unavailable_days']} | {r['rule_unavailable_trades']}"
            f" | {symbols} |"
        )
    missing = {n: p["missing"] for n, p in report["populations"].items() if p["missing"]}
    if missing:
        lines += ["", "## Symbols without usable data", ""]
        lines += [f"- {n}: {', '.join(m)}" for n, m in missing.items()]
    if report["insufficient_coverage"]:
        lines += ["", "## Insufficient coverage (excluded, counted in the eligible share)", ""]
        lines += [f"- {i['symbol']}: {i['reason']}" for i in report["insufficient_coverage"]]
    return "\n".join(lines) + "\n"


def write_report(report: dict, trades: pd.DataFrame, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(to_json(report), encoding="utf-8")
    (out_dir / "trades.json").write_text(to_json(trades_payload(trades)), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")


def study_populations(
    rotation: RotationConfig, core_members: Sequence[tuple[str, str, str]]
) -> dict[str, tuple[str, ...]]:
    """core_members: (symbol, sector, basket). ETFs = 12 sector ETFs + SPY + QQQ."""
    etfs = tuple(dict.fromkeys((*rotation.sector_etfs, "SPY", "QQQ")))
    semis = tuple(
        dict.fromkeys(("SOXX", *(s for s, sector, _ in core_members if sector == "semiconductors")))
    )
    return {
        "etfs": etfs,
        "basket_b": tuple(s for s, _, basket in core_members if basket == "B"),
        "basket_a": tuple(s for s, _, basket in core_members if basket == "A"),
        "semiconductors": semis,
    }

