"""Phase 3.8 comparison backtest: trend_pullback vs buy_the_dip on one signal-outcome basis.

Both strategies produce deduplicated single-entry signals that are filled and exited by
`signal_outcomes.simulate_trade`. In `common` mode both use only Buy-the-Dip's execution
parameters (slippage, commission, gap limits, holding, stop / target ATR multiples).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import (
    BUY_THE_DIP_CONFIG,
    SKIPPED,
    Exits,
    default_corporate_actions,
    evaluate_signal_outcomes,
    fill_params,
)
from quant_system.domain.clocks import NyseSessionClock
from quant_system.strategy.buy_the_dip import BuyTheDipStrategy
from quant_system.strategy.config import TrendPullbackConfig, load_buy_the_dip_config
from quant_system.strategy.daily_loop import (
    SCAN_REPLAY_SESSIONS,
    replay_consistency,
    run,
)
from quant_system.universe.config import BacktestCoreConfig, SectorSignalMapConfig

SEED = 20261204
CONSISTENCY_SAMPLES = 20
STRATEGIES = ("trend_pullback", "buy_the_dip")
EVENT_COLUMNS = [
    "symbol", "signal_session", "trigger", "decision", "filter_reason", "entry_status",
    "exit_reason", "return_pct", "r_multiple", "r_structural", "r_floor",
    "fwd_5", "fwd_20", "fwd_60", "open", "truncated",
]  # fmt: skip


def _num(x):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else float(x)


def r_stats(values: pd.Series) -> dict:
    x = pd.to_numeric(values, errors="coerce").dropna()
    if x.empty:
        return {"n": 0, "mean": None, "median": None, "winsorized_mean": None}
    lo, hi = x.quantile([0.01, 0.99])
    return {
        "n": len(x),
        "mean": _num(x.mean()),
        "median": _num(x.median()),
        "winsorized_mean": _num(x.clip(lo, hi).mean()),
    }


def trend_pullback_events(
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    *,
    symbols: tuple[str, ...],
    exits: Exits,
    start: date,
    end: date,
    sector_map: SectorSignalMapConfig,
    core: BacktestCoreConfig,
    suppress_open: bool = True,
) -> pd.DataFrame:
    result = run(
        features, cfg, start=start, end=end, exits=exits, symbols=symbols,
        sector_map=sector_map, core=core, suppress_open=suppress_open,
    )  # fmt: skip
    return result.events


def buy_the_dip_signal_rows(
    features: pd.DataFrame, *, symbols: tuple[str, ...], start: date, end: date
) -> pd.DataFrame:
    """Raw rule signals (before routing and dedup) inside [start, end]."""
    config = load_buy_the_dip_config(BUY_THE_DIP_CONFIG)
    signals = BuyTheDipStrategy(config.strategy).generate_signals(features)  # needs the benchmark
    return pd.DataFrame(
        [
            {"symbol": s.symbol, "signal_session": s.signal_session, "atr20": s.atr20}
            for s in signals
            if s.symbol in symbols and start <= s.signal_session <= end
        ],
        columns=["symbol", "signal_session", "atr20"],
    )


def buy_the_dip_events(
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    *,
    symbols: tuple[str, ...],
    start: date,
    end: date,
    rows: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Rule signals -> the shared entry/exit simulation (dedup: one open signal per symbol).

    `rows` lets the router pass an already filtered subset of `buy_the_dip_signal_rows`.
    """
    config = load_buy_the_dip_config(BUY_THE_DIP_CONFIG)
    frame = features[features["symbol"].isin(symbols)]
    if rows is None:
        rows = buy_the_dip_signal_rows(features, symbols=symbols, start=start, end=end)
    if rows.empty:
        return pd.DataFrame(columns=EVENT_COLUMNS)
    out = evaluate_signal_outcomes(
        rows, frame, cfg, "common", common=config.execution,
        corporate_actions=default_corporate_actions(),
    )  # fmt: skip
    out["trigger"] = "dip_confirmation"
    out["decision"] = np.where(out["entry_status"].isin(SKIPPED), out["entry_status"], "accepted")
    return out


def _group(fills: pd.DataFrame, by: str) -> dict:
    out = {}
    for name, g in fills.groupby(by):
        done = g[~g["open"]]
        out[str(name)] = {
            "signals": len(g),
            "win_rate": _num((done["return_pct"] > 0).mean()) if len(done) else None,
            "r": r_stats(done["r_multiple"]),
        }
    return out


def _period(fills: pd.DataFrame, mask: pd.Series) -> dict:
    g = fills.loc[np.asarray(mask, dtype=bool)]
    done = g[~g["open"]]
    return {
        "signals": len(g),
        "win_rate": _num((done["return_pct"] > 0).mean()) if len(done) else None,
        "r": r_stats(done["r_multiple"]),
    }


def summarize(events: pd.DataFrame, sector_of: dict[str, str], start: date, end: date) -> dict:
    ev = events.reindex(columns=EVENT_COLUMNS).copy()
    ev["open"] = ev["open"].fillna(False).astype(bool)  # empty frames come in as object
    ev["session"] = pd.to_datetime(ev["signal_session"])
    ev["sector"] = ev["symbol"].map(sector_of)
    fills = ev[ev["entry_status"] == "entered"].copy()
    done = fills[~fills["open"]]
    sessions = NyseSessionClock().calendar.sessions_in_range(start, end)
    months = pd.period_range(start, end, freq="M")
    per_month = (
        fills.groupby(fills["session"].dt.to_period("M")).size().reindex(months, fill_value=0)
    )
    ranked = per_month.sort_values(kind="stable", ascending=False)
    ranked_low = per_month[per_month > 0].sort_values(kind="stable", ascending=True)
    decisions = ev["decision"].value_counts()
    other = fills[~fills["sector"].isin(["semiconductors", "technology"])]
    other_done = other[~other["open"]]
    return {
        "signals": len(fills),
        "signals_per_year": {
            str(y): int(n) for y, n in fills.groupby(fills["session"].dt.year).size().items()
        },
        "signal_day_share": _num(fills["session"].nunique() / len(sessions)),
        "win_rate": _num((done["return_pct"] > 0).mean()) if len(done) else None,
        "open_trades": int(fills["open"].sum()),
        "r": r_stats(done["r_multiple"]),
        "r_floor": r_stats(done["r_floor"]),
        "r_structural": r_stats(done["r_structural"]),
        "exit_reason_share": {
            k: _num(v) for k, v in done["exit_reason"].value_counts(normalize=True).items()
        },
        "forward_return_mean": {
            k: _num(fills[f"fwd_{k}"].mean()) for k in (5, 20, 60)
        },
        "forward_return_n": {k: int(fills[f"fwd_{k}"].notna().sum()) for k in (5, 20, 60)},
        "decisions": {k: int(v) for k, v in decisions.items()},
        "chased": int(decisions.get("chased", 0)),
        "gap_skip": int(decisions.get("gap_skip", 0)),
        "stop_void": int(decisions.get("stop_void", 0)),
        "entry_invalid": int(decisions.get("entry_invalid", 0)),
        "filter_reasons": {
            k: int(v) for k, v in ev["filter_reason"].dropna().value_counts().items()
        },
        "by_sector": _group(fills, "sector"),
        "by_trigger": _group(fills, "trigger"),
        "non_semiconductor_technology": {
            "signals": len(other),
            "sectors": sorted(other["sector"].dropna().unique().tolist()),
            "r": r_stats(other_done["r_multiple"]),
        },
        "top_5_months": {str(m): int(n) for m, n in ranked.head(5).items()},
        "zero_signal_months": int((per_month == 0).sum()),
        "bottom_5_months": {str(m): int(n) for m, n in ranked_low.head(5).items()},
        "year_2022": _period(fills, fills["session"].dt.year == 2022),
        "month_2026_11": _period(fills, fills["session"].dt.to_period("M") == "2026-11"),
    }


def execution_params(cfg: TrendPullbackConfig, exits: Exits, common) -> dict:
    slip, comm, gap_up, gap_down = fill_params(cfg, exits, common)
    out = {
        "slippage_bps": slip * 1e4,
        "commission_bps": comm * 1e4,
        "max_gap_up": gap_up,
        "max_gap_down": None if gap_down == float("inf") else gap_down,
    }
    if exits == "common":
        out["holding_sessions"] = common.holding_sessions
        out["stop_atr_multiple"] = common.stop_atr_multiple
        out["target_atr_multiple"] = common.target_atr_multiple
        out["r_definition"] = f"{common.stop_atr_multiple} x atr20"
    else:
        out.update(trail_atr=cfg.trail_atr, max_hold=cfg.max_hold, r_definition="entry - S")
    return out


def sample_sessions(
    start: date, end: date, n: int, window: int, trigger_days: tuple[date, ...] = ()
) -> list[date]:
    """n random sessions with `window` sessions of history; half come from `trigger_days`."""
    sessions = NyseSessionClock().calendar.sessions_in_range(start, end)
    pool = [s.date() for s in sessions[window:]]
    rng = np.random.default_rng(SEED)
    hot = sorted(set(trigger_days) & set(pool))
    first = [hot[i] for i in rng.choice(len(hot), size=min(n // 2, len(hot)), replace=False)]
    rest = [d for d in pool if d not in set(first)]
    more = rng.choice(len(rest), size=min(n - len(first), len(rest)), replace=False)
    return sorted([*first, *(rest[i] for i in more)])


def run_signal_comparison(
    *,
    strategy: str,
    exits: Exits,
    basket: str,
    snapshot_run_id: str,
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    core: BacktestCoreConfig,
    sector_map: SectorSignalMapConfig,
    data_dir: Path,
    start: date,
    end: date,
    run_id: str | None = None,
    consistency_samples: int = CONSISTENCY_SAMPLES,
    progress: Callable[[str], None] = lambda message: None,
    suppress_open: bool = True,
) -> tuple[dict, Path]:
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown strategy: {strategy}")
    if strategy == "buy_the_dip" and exits != "common":
        raise ValueError("buy_the_dip has only the common exit mode")
    members = [m for m in core.symbols if m.basket == basket]
    symbols = tuple(m.symbol for m in members)
    sector_of = {m.symbol: m.sector for m in members}
    common = load_buy_the_dip_config(BUY_THE_DIP_CONFIG).execution if exits == "common" else None
    progress(f"{strategy} {exits} basket {basket}: {len(symbols)} symbols")
    consistency = None
    if strategy == "trend_pullback":
        events = trend_pullback_events(
            features, cfg, symbols=symbols, exits=exits, start=start, end=end,
            sector_map=sector_map, core=core, suppress_open=suppress_open,
        )  # fmt: skip
        trigger_days = tuple(pd.to_datetime(events["signal_session"]).dt.date.unique())
        days = sample_sessions(
            start, end, consistency_samples, SCAN_REPLAY_SESSIONS, trigger_days
        )
        progress(f"replay consistency on {len(days)} sessions")
        consistency = {
            "window_sessions": SCAN_REPLAY_SESSIONS,
            "sampled_sessions": [d.isoformat() for d in days],
            "inconsistent_share": replay_consistency(
                features, cfg, days, exits=exits, symbols=symbols,
                sector_map=sector_map, core=core, suppress_open=suppress_open,
            ) if days else None,
        }  # fmt: skip
    else:
        events = buy_the_dip_events(features, cfg, symbols=symbols, start=start, end=end)
    report = {
        "run_id": run_id
        or f"{strategy}-{exits}-{basket}-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        "strategy": strategy,
        "exits": exits,
        "basket": basket,
        "snapshot_run_id": snapshot_run_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "symbols": list(symbols),
        "execution": execution_params(cfg, exits, common),
        # only for non-default rules, so default reports keep their shape
        **({"trail_ratchet": True} if cfg.trail_ratchet else {}),
        **({} if suppress_open else {"suppress_open": False}),
        "replay_consistency": consistency,
        **summarize(events, sector_of, start, end),
    }
    out_dir = data_dir / "reports" / "signals" / report["run_id"]
    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out_dir


def _fmt(x, digits=3) -> str:
    return "-" if x is None else f"{x:.{digits}f}"


def _table(header: list[str], rows: list[list]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "---|" * len(header),
        *("| " + " | ".join(str(c) for c in row) + " |" for row in rows),
        "",
    ]


def render_markdown(r: dict) -> str:
    rs, fl = r["r"], r["r_floor"]
    lines = [
        f"# {r['strategy']} / {r['exits']} / basket {r['basket']}",
        "",
        f"- run_id: {r['run_id']}",
        f"- snapshot_run_id: {r['snapshot_run_id']}",
        f"- range: {r['start']} .. {r['end']}",
        "- scope: basket members only; index and sector ETFs are not traded symbols here",
        f"- execution: {json.dumps(r['execution'])}",
        "",
        "## Headline",
        "",
        *_table(
            ["signals", "signal-day share", "win rate", "open", "chased", "gap_skip",
             "stop_void", "entry_invalid"],
            [[r["signals"], _fmt(r["signal_day_share"], 4), _fmt(r["win_rate"]),
              r["open_trades"], r["chased"], r["gap_skip"], r["stop_void"],
              r["entry_invalid"]]],
        ),
        *_table(
            ["R", "n", "mean", "median", "winsorized mean (1/99)"],
            [["r_multiple", rs["n"], _fmt(rs["mean"]), _fmt(rs["median"]),
              _fmt(rs["winsorized_mean"])],
             ["r_floor", fl["n"], _fmt(fl["mean"]), _fmt(fl["median"]),
              _fmt(fl["winsorized_mean"])]],
        ),
        "## Signals per year",
        "",
        *_table(["year", "signals"], [[y, n] for y, n in r["signals_per_year"].items()]),
        "## Exit reasons and forward returns",
        "",
        *_table(
            ["exit reason", "share"], [[k, _fmt(v)] for k, v in r["exit_reason_share"].items()]
        ),
        *_table(
            ["horizon", "mean return", "n"],
            [
                [k, _fmt(v, 4), r["forward_return_n"][k]]
                for k, v in r["forward_return_mean"].items()
            ],
        ),
    ]
    for title, key in (("sector", "by_sector"), ("trigger", "by_trigger")):
        lines += [f"## By {title}", ""]
        lines += _table(
            [title, "signals", "win rate", "R mean", "R median", "R winsorized"],
            [[k, v["signals"], _fmt(v["win_rate"]), _fmt(v["r"]["mean"]),
              _fmt(v["r"]["median"]), _fmt(v["r"]["winsorized_mean"])]
             for k, v in r[key].items()],
        )  # fmt: skip
    lines += [
        "## Busiest and quietest months",
        "",
        f"- top 5: {json.dumps(r['top_5_months'])}",
        f"- bottom 5 (months with signals): {json.dumps(r['bottom_5_months'])}",
        f"- months with zero signals: {r['zero_signal_months']}",
        f"- 2022: {json.dumps(r['year_2022'])}",
        f"- 2026-11: {json.dumps(r['month_2026_11'])}",
        "",
    ]
    if r["replay_consistency"]:
        c = r["replay_consistency"]
        lines += [
            "## Replay consistency",
            "",
            f"- window {c['window_sessions']} sessions, {len(c['sampled_sessions'])} sampled days, "
            f"inconsistent share {_fmt(c['inconsistent_share'])}",
            "",
        ]
    return "\n".join(lines)
