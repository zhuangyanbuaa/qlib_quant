"""Phase 3b step 1: development-period diagnostics of trend_pullback vs buy_the_dip.

Only signals with signal day and exit day <= DEV_END enter any statistic. Data after DEV_END
is loaded solely so development signals can be exited; later signals are cut right after the
simulation, before anything is enriched or summarised.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import BUY_THE_DIP_CONFIG, session_positions
from quant_system.backtest.signal_report import (
    _fmt,
    _num,
    _table,
    buy_the_dip_events,
    r_stats,
    trend_pullback_events,
)
from quant_system.strategy.config import TrendPullbackConfig
from quant_system.strategy.daily_loop import prepare_frame
from quant_system.strategy.trend_pullback import regime_by_date
from quant_system.universe.config import (
    BacktestCoreConfig,
    SectorSignalMapConfig,
    resolve_signal_etf,
)

DEV_START = date(2010, 3, 1)
DEV_END = date(2020, 12, 31)
HOLDOUT_START = date(2021, 1, 1)
LOAD_END = date(2021, 12, 31)  # data only to let development signals reach their exit
VARIANTS = ("tp_common", "tp_native", "btd_common")
HOLD_BINS = [0, 5, 20, 60, np.inf]
HOLD_LABELS = ["<=5", "6-20", "21-60", ">60"]
# dimension -> variants it applies to
DIMENSIONS = {
    "trigger": ("tp_common", "tp_native"),
    "pullback_depth": ("tp_common", "tp_native"),
    "relative_strength": VARIANTS,
    "regime": VARIANTS,
    "sector": VARIANTS,
    "entry_atr_dist": ("tp_common", "tp_native"),
    "hold_days": ("tp_native",),
    "ma50_atr_dist": VARIANTS,
}


def dev_fills(events: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Closed fills with signal day and exit day <= DEV_END; everything else is excluded."""
    if events.empty:
        return events.assign(hold_days=[]), {"kept": 0, "truncated": 0}
    ev = events[events["entry_status"] == "entered"]
    sig = pd.to_datetime(ev["signal_session"])
    ex = pd.to_datetime(ev["exit_session"])
    keep = ~ev["open"].astype(bool) & ex.notna() & (sig <= pd.Timestamp(DEV_END)) & (
        ex <= pd.Timestamp(DEV_END)
    )
    out = ev[keep].copy()
    assert (pd.to_datetime(out["signal_session"]) < pd.Timestamp(HOLDOUT_START)).all()
    pos = lambda s: session_positions(pd.DatetimeIndex(pd.to_datetime(s)))  # noqa: E731
    out["hold_days"] = np.maximum(pos(out["exit_session"]) - pos(out["entry_session"]), 1)
    return out, {"kept": int(keep.sum()), "truncated": int((~keep).sum())}


def _pullback_top(frame: pd.DataFrame, symbol: str, pl: float, signal: pd.Timestamp, lookback: int):
    """Swing-high top over `lookback` rows before the pivot low that started the setup."""
    g = frame[frame["symbol"] == symbol].reset_index(drop=True)
    d = pd.DatetimeIndex(g["session_date_ny"])
    hit = g["pivot_high_confirmed"].to_numpy(bool) & g["pivot_high_date"].notna().to_numpy()
    by_date = np.full(len(g), np.nan)
    by_date[d.get_indexer(pd.DatetimeIndex(g["pivot_high_date"])[hit])] = g.loc[
        hit, "pivot_high_value"
    ].to_numpy(float)
    rows = np.flatnonzero(
        g["pivot_low_confirmed"].to_numpy(bool)
        & (g["pivot_low_value"].to_numpy(float) == pl)
        & (d <= signal)
    )
    if not len(rows):
        return np.nan
    p = d.get_loc(pd.Timestamp(g["pivot_low_date"].iloc[rows[-1]]))
    window = by_date[max(0, p - lookback) : p]
    return np.nanmax(window) if np.isfinite(window).any() else np.nan


def enrich(
    fills: pd.DataFrame,
    frame: pd.DataFrame,
    cfg: TrendPullbackConfig,
    *,
    sector_of: dict[str, str],
    signal_etf_of: dict[str, str],
    regime: pd.Series,
    tp: bool,
) -> pd.DataFrame:
    """Add the grouping inputs, all read at the signal day."""
    if fills.empty:
        return fills
    f = fills.copy()
    f["sd"] = pd.to_datetime(f["signal_session"])
    cols = frame.set_index(["symbol", "session_date_ny"])[["return60", "ma50", "atr14", "close"]]
    key = pd.MultiIndex.from_arrays([f["symbol"], f["sd"]])
    at = cols.reindex(key)
    etf_key = pd.MultiIndex.from_arrays([f["symbol"].map(signal_etf_of), f["sd"]])
    etf_ret = cols["return60"].reindex(etf_key).to_numpy()
    f["rel_strength"] = at["return60"].to_numpy() - etf_ret
    f["ma50_atr_dist"] = ((at["close"] - at["ma50"]) / at["atr14"]).to_numpy()
    f["regime"] = f["sd"].map(regime).map(lambda v: str(getattr(v, "value", v)))
    f["sector"] = f["symbol"].map(sector_of)
    if tp:
        f["entry_atr_dist"] = (f["signal_close"] - f["S"]) / f["atr14"]
        top = [
            _pullback_top(frame, r.symbol, r.PL, r.sd, cfg.top_lookback)
            for r in f.itertuples()
        ]
        f["pullback_depth"] = (np.asarray(top) - f["PL"].to_numpy(float)) / np.asarray(top)
    return f.drop(columns="sd")


def group_stats(g: pd.DataFrame) -> dict:
    r = r_stats(g["r_multiple"])
    days = g["hold_days"].sum()
    return {
        **r,
        "win_rate": _num((g["return_pct"] > 0).mean()) if len(g) else None,
        # simple (non-compounded) return per deployed capital day, annualised by 252
        "annual_return": _num(g["return_pct"].sum() / days * 252) if days else None,
    }


def quartile_labels(x: pd.Series) -> tuple[pd.Series, list[float]]:
    q, edges = pd.qcut(x, 4, labels=False, retbins=True, duplicates="drop")
    return q.map(lambda i: None if pd.isna(i) else f"Q{int(i) + 1}"), [float(e) for e in edges]


def _labels(f: pd.DataFrame, dim: str) -> tuple[pd.Series, list[float] | None]:
    if dim == "trigger":
        return f["trigger"], None
    if dim == "regime":
        return f["regime"], None
    if dim == "sector":
        return f["sector"], None
    if dim == "hold_days":
        return pd.cut(f["hold_days"], HOLD_BINS, labels=HOLD_LABELS).astype(object), None
    col = {
        "pullback_depth": "pullback_depth",
        "relative_strength": "rel_strength",
        "entry_atr_dist": "entry_atr_dist",
        "ma50_atr_dist": "ma50_atr_dist",
    }[dim]
    return quartile_labels(f[col])


def diagnose_variant(f: pd.DataFrame, variant: str) -> dict:
    out = {"overall": group_stats(f) if len(f) else None, "by": {}}
    for dim, variants in DIMENSIONS.items():
        if variant not in variants or f.empty:
            continue
        labels, edges = _labels(f, dim)
        out["by"][dim] = {
            "edges": edges,
            "groups": {
                str(k): group_stats(f[labels == k]) for k in sorted(labels.dropna().unique())
            },
        }
    return out


def run_diagnostics(
    *,
    basket: str,
    snapshot_run_id: str,
    features: pd.DataFrame,
    cfg: TrendPullbackConfig,
    core: BacktestCoreConfig,
    sector_map: SectorSignalMapConfig,
    data_dir: Path,
    run_id: str | None = None,
    progress: Callable[[str], None] = lambda message: None,
) -> tuple[dict, Path]:
    members = [m for m in core.symbols if m.basket == basket]
    symbols = tuple(m.symbol for m in members)
    sector_of = {m.symbol: m.sector for m in members}
    signal_etf_of = {
        s: resolve_signal_etf(s, None, sector_map=sector_map, core=core) for s in symbols
    }
    frame = prepare_frame(features, cfg)
    regime = regime_by_date(frame, cfg)
    raw = {}
    for exits in ("common", "native"):
        progress(f"trend_pullback {exits}")
        raw[f"tp_{exits}"] = trend_pullback_events(
            features, cfg, symbols=symbols, exits=exits, start=DEV_START, end=LOAD_END,
            sector_map=sector_map, core=core,
        )  # fmt: skip
    progress("buy_the_dip common")
    raw["btd_common"] = buy_the_dip_events(
        features, cfg, symbols=symbols, start=DEV_START, end=DEV_END
    )
    result, counts = {}, {}
    for variant, events in raw.items():
        fills, counts[variant] = dev_fills(events)  # cut first: nothing later is enriched
        fills = enrich(
            fills, frame, cfg, sector_of=sector_of, signal_etf_of=signal_etf_of,
            regime=regime, tp=variant.startswith("tp"),
        )  # fmt: skip
        result[variant] = diagnose_variant(fills, variant)
    report = {
        "run_id": run_id or f"{basket}-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        "basket": basket,
        "snapshot_run_id": snapshot_run_id,
        "dev_start": DEV_START.isoformat(),
        "dev_end": DEV_END.isoformat(),
        "split_dimensions": len(DIMENSIONS),
        "dimensions": list(DIMENSIONS),
        "fills": counts,
        "buy_the_dip_config": str(BUY_THE_DIP_CONFIG.name),
        "variants": result,
    }
    out_dir = data_dir / "reports" / "tp_diagnostics" / report["run_id"]
    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out_dir


def render_markdown(r: dict) -> str:
    lines = [
        f"# trend_pullback diagnostics / basket {r['basket']}",
        "",
        f"- development period only: {r['dev_start']} .. {r['dev_end']}",
        f"- split dimensions: {r['split_dimensions']} ({', '.join(r['dimensions'])})",
        f"- truncation: signals whose exit day > {r['dev_end']} are excluded (counted below); "
        "no statistic contains a signal day on or after 2021-01-01",
        f"- fills kept/truncated: {json.dumps(r['fills'])}",
        f"- snapshot: {r['snapshot_run_id']}; run_id: {r['run_id']}",
        "- annual = sum of returns / deployed trading days x 252; r = r_multiple of the exit mode",
        "",
    ]
    header = ["group", "n", "mean R", "median R", "wins 1/99", "win rate", "annual"]

    def row(name, s):
        return [name, s["n"], _fmt(s["mean"]), _fmt(s["median"]), _fmt(s["winsorized_mean"]),
                _fmt(s["win_rate"]), _fmt(s["annual_return"])]  # fmt: skip

    for variant, v in r["variants"].items():
        lines += [f"## {variant}", ""]
        if v["overall"] is None:
            lines += ["no fills", ""]
            continue
        lines += _table(header, [row("ALL", v["overall"])])
        for dim, d in v["by"].items():
            edges = "" if d["edges"] is None else f" (edges {[round(e, 3) for e in d['edges']]})"
            lines += [f"### {variant} by {dim}{edges}", ""]
            lines += _table(header, [row(k, s) for k, s in d["groups"].items()])
    return "\n".join(lines)
