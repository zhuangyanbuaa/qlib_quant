"""Market-gate check (dev only): hold while the gate is UP, else cash, vs buy-and-hold.

Criteria are fixed in docs/plans/2026-12-25-gate-check.md. Decisions are made on the close of t
and filled at the open of t+1. No bar after ``DEV_ENTRY_END`` is read, and a position still open
there is valued at that close without exit costs, for the gate and for buy-and-hold alike.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.data_gate import RISK_SYMBOLS_REQUIRED, SEMIS_SYMBOL, _side, _table
from quant_system.backtest.exit_study import (
    DEV_ENTRY_END,
    DEV_ENTRY_START,
    EPISODES,
    StudyParams,
    _calendar,
    _chain,
    _keep_mask,
    compute_metrics,
    to_json,
)
from quant_system.backtest.signal_outcomes import buy_fill, sell_fill
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.session_bars import prepare_session_bars
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import read_price_snapshot, snapshot_directory
from quant_system.strategy.trend_gate import VARIANTS, gate_states
from quant_system.universe.config import RotationConfig

PERIODS = {
    "2010-2014": (DEV_ENTRY_START, date(2014, 12, 31)),
    "2015-2019": (date(2015, 1, 1), DEV_ENTRY_END),
}
SYSTEMS = {"SPY": "market", "QQQ": "market", SEMIS_SYMBOL: "semis"}
DECIDING_VARIANT = "G1"
PRIOR_DECIDING_COMPARISONS = 8  # R1: 4 exit rules x 2 populations
STATES = ("UP", "UNCLEAR", "DOWN")


def positions(state: pd.Series, available: pd.Series, first: int) -> np.ndarray:
    """Held at the close of each session; ``first`` is the first fill-capable row.

    UP with inputs buys at the next open, any other state sells at the next open, and an UP state
    carried over missing inputs changes nothing.
    """
    up = state.eq("UP").fillna(False).to_numpy(bool)
    ok = available.to_numpy(bool)
    held = np.zeros(len(up), dtype=bool)
    holding = False
    for t in range(max(first - 1, 0), len(up) - 1):
        if not up[t]:
            holding = False
        elif ok[t]:
            holding = True
        held[t + 1] = holding
    return held


def daily_returns(
    open_: np.ndarray,
    close: np.ndarray,
    sessions: pd.DatetimeIndex,
    held: np.ndarray,
    params: StudyParams,
) -> tuple[np.ndarray, list[dict]]:
    """One continuous daily return series and its trades; the last row ends the study."""
    returns = np.zeros(len(sessions))
    trades = []
    edges = np.diff(np.concatenate(([0], held.astype(int), [0])))
    for fill, stop in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1), strict=True):
        is_open = stop == len(sessions)
        last = stop - 1 if is_open else stop
        entry = buy_fill(open_[fill], params.slippage) * (1 + params.commission)
        exit_net = (
            close[last]
            if is_open
            else sell_fill(open_[last], params.slippage) * (1 - params.commission)
        )
        _chain(returns, close, fill, last, entry, exit_net)
        day = [d.date().isoformat() for d in sessions[[fill - 1, fill, last - 1, last]]]
        trades.append(
            {
                "signal_session": day[0],
                "earliest_order_session": day[1],
                "fill_session": day[1],
                "exit_signal_session": None if is_open else day[2],
                "exit_fill_session": None if is_open else day[3],
                "open": bool(is_open),
            }
        )
    return returns, trades


def compare(dates: pd.DatetimeIndex, system: np.ndarray, hold: np.ndarray) -> list[dict]:
    """The deciding cells: each sub-period, whole and with each of its episodes removed."""
    cells = []
    for period, (start, end) in PERIODS.items():
        inside = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
        removals = [None, *(n for n, (lo, _) in EPISODES.items() if start <= lo <= end)]
        for name in removals:
            keep = inside & _keep_mask(dates, EPISODES.get(name))
            mine, other = compute_metrics(system[keep]), compute_metrics(hold[keep])
            cells.append(
                {
                    "period": period,
                    "removed_episode": name,
                    "mar": mine["mar"],
                    "hold_mar": other["mar"],
                    # NaN on either side compares False.
                    "passed": bool(mine["mar"] >= other["mar"]),
                }
            )
    return cells


def verdict(systems: dict) -> dict:
    """G1 only; a gate passes when every system that uses it passes."""
    return {
        gate: all(
            systems[DECIDING_VARIANT][symbol]["passed"]
            for symbol, used in SYSTEMS.items()
            if used == gate
        )
        for gate in dict.fromkeys(SYSTEMS.values())
    }


def _metrics(dates: pd.DatetimeIndex, returns: np.ndarray, held: np.ndarray) -> dict:
    out = {}
    for name, (start, end) in {"full": (DEV_ENTRY_START, DEV_ENTRY_END), **PERIODS}.items():
        inside = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
        values = compute_metrics(returns[inside])
        out[name] = {k: values[k] for k in ("cagr", "max_dd", "mar", "sessions")}
        out[name]["time_in_market"] = float(held[inside].mean())
    for name, (start, end) in EPISODES.items():
        inside = (dates >= pd.Timestamp(start)) & (dates <= pd.Timestamp(end))
        values = compute_metrics(returns[inside])
        out[name] = {k: values[k] for k in ("total_return", "max_dd", "sessions")}
    return out


def _state_stats(state: pd.Series, first: int) -> dict:
    changed = state.ne(state.shift()).fillna(False) & state.shift().notna()
    window = state.iloc[first:]
    by_year = changed.iloc[first:].astype(int).groupby(window.index.year).sum()
    return {
        "switches_by_year": {int(year): int(n) for year, n in by_year.items()},
        "state_days": {name: int((window == name).sum()) for name in STATES},
    }


def evaluate(bars: pd.DataFrame, gates: dict, snapshot_run_id: str, params: StudyParams) -> dict:
    """``bars``: session-aligned SPY/QQQ/SOXX bars ending at the last study session."""
    sessions = pd.DatetimeIndex(bars["session_date_ny"].unique())
    first = int(sessions.searchsorted(pd.Timestamp(DEV_ENTRY_START)))
    dates = sessions[first:]
    prices = {}
    for symbol in SYSTEMS:
        own = bars[bars["symbol"] == symbol].set_index("session_date_ny")
        values = own[["open", "close"]].reindex(sessions).to_numpy(float)
        gaps = dates[~np.isfinite(values[first:]).all(axis=1)]
        if len(gaps):
            raise ValueError(
                f"{symbol} lacks a usable bar on {len(gaps)} sessions, first {gaps[0].date()}"
            )
        prices[symbol] = values[:, 0], values[:, 1]

    states = {
        name: gate_states(frame.reset_index()).set_index("session_date_ny")
        for name, frame in gates.items()
    }
    systems: dict = {variant: {} for variant in VARIANTS}
    for symbol, gate in SYSTEMS.items():
        open_, close = prices[symbol]
        always = np.arange(len(sessions)) >= first
        hold, _ = daily_returns(open_, close, sessions, always, params)
        for variant in VARIANTS:
            frame = states[f"{gate}_{variant}"].reindex(sessions)
            available = frame["inputs_available"].fillna(False)
            held = positions(frame["state"], available, first)
            returns, trades = daily_returns(open_, close, sessions, held, params)
            cells = compare(dates, returns[first:], hold[first:])
            systems[variant][symbol] = {
                "gate": gate,
                "deciding": variant == DECIDING_VARIANT,
                "passed": all(c["passed"] for c in cells),
                "comparisons": cells,
                "metrics": _metrics(dates, returns[first:], held[first:]),
                "hold_metrics": _metrics(dates, hold[first:], always[first:]),
                "trades": [{**t, "snapshot_run_id": snapshot_run_id} for t in trades],
            }

    deciding = len(SYSTEMS) * len(PERIODS)
    return {
        "meta": {
            "snapshot_run_id": snapshot_run_id,
            "entry_start": DEV_ENTRY_START.isoformat(),
            "data_end": DEV_ENTRY_END.isoformat(),
            "slippage": params.slippage,
            "commission": params.commission,
            "deciding_variant": DECIDING_VARIANT,
            "deciding_comparisons": deciding,
            "reference_comparisons": deciding * (len(VARIANTS) - 1),
            "cumulative_deciding_comparisons": PRIOR_DECIDING_COMPARISONS + deciding,
        },
        "passed": verdict(systems),
        "systems": systems,
        "gates": {name: _state_stats(f["state"], first) for name, f in states.items()},
    }


def run_gate_check(
    repository: ParquetRepository,
    snapshot_run_id: str,
    rotation: RotationConfig,
    params: StudyParams,
) -> dict:
    directory = snapshot_directory(repository.data_root, snapshot_run_id)
    if not (directory / "manifest.json").is_file():
        raise FileNotFoundError(f"price snapshot not found: {snapshot_run_id}")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    start = date.fromisoformat(manifest["start"])
    prices = read_price_snapshot(
        repository.data_root,
        snapshot_run_id,
        tuple(manifest["symbols"]),
        start_date=start,
        end_date=DEV_ENTRY_END,
        cutoff_utc=NyseSessionClock().available_at_utc(DEV_ENTRY_END),
    )
    required = {*rotation.sector_etfs, rotation.benchmark, *SYSTEMS, *RISK_SYMBOLS_REQUIRED}
    if missing := sorted(required - set(prices["symbol"])):
        raise ValueError(f"snapshot lacks required symbols: {', '.join(missing)}")
    sessions = _calendar(min(start, DEV_ENTRY_START), DEV_ENTRY_END)
    gates = _side(prices, sessions, tuple(manifest["symbols"]), rotation)["gates"]
    bars = prepare_session_bars(prices, sessions, symbols=tuple(SYSTEMS))
    report = evaluate(bars, gates, snapshot_run_id, params)
    report["meta"]["rotation_version"] = rotation.version
    return report


def render_markdown(report: dict) -> str:
    meta = report["meta"]
    lines = [
        "# Market gate check (dev)",
        "",
        f"- snapshot_run_id: {meta['snapshot_run_id']}",
        f"- fills {meta['entry_start']}..{meta['data_end']}; no later bars; slippage"
        f" {meta['slippage']:.4%}, commission {meta['commission']:.4%}, cash 0%",
        f"- comparisons: {meta['deciding_comparisons']} deciding,"
        f" {meta['reference_comparisons']} reference (G2),"
        f" {meta['cumulative_deciding_comparisons']} deciding in total with R1",
        "",
        "## Verdict (G1 only)",
        "",
        *(f"- {gate}: {'PASS' if ok else 'FAIL'}" for gate, ok in report["passed"].items()),
        "",
        "## Comparisons",
        "",
        "G2 rows are for reference only (ref) and do not decide the verdict.",
        "",
    ]
    lines += _table(
        ["variant", "system", "period", "removed", "MAR", "hold MAR", "passed"],
        [
            [variant, symbol, *cell.values()]
            if result["deciding"]
            else [variant, symbol, *list(cell.values())[:-1], f"{cell['passed']} (ref)"]
            for variant, systems in report["systems"].items()
            for symbol, result in systems.items()
            for cell in result["comparisons"]
        ],
    )
    lines += ["", "## Reference only", ""]
    columns = ["cagr", "max_dd", "mar", "total_return", "time_in_market"]
    lines += _table(
        ["variant", "system", "side", "window", *columns],
        [
            [variant, symbol, side, window, *(values.get(c) for c in columns)]
            for variant, systems in report["systems"].items()
            for symbol, result in systems.items()
            for side, key in (("gate", "metrics"), ("hold", "hold_metrics"))
            for window, values in result[key].items()
        ],
    )
    lines += ["", "## Gate states", ""]
    for name, stats in report["gates"].items():
        days = ", ".join(f"{k} {v}" for k, v in stats["state_days"].items())
        switches = ", ".join(f"{k}: {v}" for k, v in stats["switches_by_year"].items())
        lines.append(f"- {name}: days {days}; switches {switches}")
    return "\n".join(lines) + "\n"


def write_gate_check(report: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(to_json(report), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
