# ruff: noqa: E501, RUF001
"""Panic re-entry one-at-a-time sensitivity and per-period report (Phase 7). Descriptive only."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from pathlib import Path

import pandas as pd

from quant_system.backtest.panic_report import (
    DEV_END,
    _cluster,
    _ret_stats,
    _valid,
    trade_table,
    vix_hold_trades,
)  # fmt: skip
from quant_system.backtest.signal_report import _fmt, _num, _table, r_stats
from quant_system.strategy.config import PanicReentryConfig
from quant_system.strategy.panic_reentry import replay_panic

GRID: dict[str, tuple] = {
    "pivot_l": (2, 3, 5),
    "vix_th": (25, 30, 35),
    "dd_th": (0.20, 0.25, 0.30),
    "vol_mult": (1.5, 2.0, 2.5),
    "rebound_atr": (1.5, 2.0, 3.0),
    "zone_k": (0.3, 0.5, 1.0),
    "require_low_vol_pullback": (True, False),
    "h0_lookback": (20, 30, 60),
    "trail_atr": (2, 3, 4),
    "tp_r": (1.5, 2, 3),
    "alert_timeout": (20, 40, 60),
    "stall_timeout": (10, 20, 30),
    "rearm_cooldown": (3, 5, 10, None),
}
SKIPPED_PARAMS = {"atr_n": "fixed at atr14 in this implementation; no grid run"}
# (label, first alert date, last alert date); boundaries inclusive on both ends
PERIOD_BOUNDS = (
    ("2010-2015", date(2010, 1, 1), date(2015, 12, 31)),
    ("2016-2020", date(2016, 1, 1), date(2020, 12, 31)),
    ("2021-2026", date(2021, 1, 1), date(2026, 12, 31)),
)


def _check(cfg: PanicReentryConfig) -> str | None:
    """Same validity rules as load_panic_reentry_config, for the dimensions this grid touches."""
    if cfg.entry_window < cfg.alert_timeout:
        return f"entry_window {cfg.entry_window} < alert_timeout {cfg.alert_timeout}"
    return None


def make_variants(cfg: PanicReentryConfig, grid: Mapping[str, Sequence] = GRID):
    """(variants, skipped): one parameter changed per variant, the rest equal to `cfg`."""
    variants, skipped = [], []
    for param, values in grid.items():
        for v in values:
            tag = {"param": param, "value": v, "is_default": getattr(cfg, param) == v}
            try:
                new = cfg.model_copy(update={param: v})
                PanicReentryConfig.model_validate(new.model_dump())
                bad = _check(new)
            except ValueError as exc:
                bad = str(exc).splitlines()[0]
            if bad:
                skipped.append({**tag, "reason": bad})
            else:
                variants.append({**tag, "cfg": new})
    return variants, skipped


def split_periods(trades: pd.DataFrame) -> dict[str, pd.DataFrame]:
    d = pd.to_datetime(trades["alert_date"]).dt.date
    return {n: trades[(d >= lo) & (d <= hi)] for n, lo, hi in PERIOD_BOUNDS}


def _deployed(done: pd.DataFrame) -> pd.Series:
    w = pd.to_numeric(done["weight"], errors="coerce")
    return (done["return_pct"] / w.where(w > 0)).dropna()


def variant_metrics(trades: pd.DataFrame) -> dict:
    done = trades[trades["status"] == "closed"] if len(trades) else trades
    if done.empty:
        return {"n": 0}
    r = done["r_multiple"].dropna()
    st = r_stats(r)
    clu = _cluster(done, "alert_date", "r_multiple")
    dep = _deployed(done)
    d = pd.to_datetime(done["alert_date"]).dt.date
    y22 = done[pd.to_datetime(done["alert_date"]).dt.year == 2022]
    per_sym = y22.groupby("symbol")["r_multiple"].mean()
    return {
        "n": len(done), "mean_r": st["mean"], "median_r": st["median"],
        "trimmed_mean_r": st["winsorized_mean"],
        "cluster_n": clu["n"], "cluster_mean_r": clu["mean"],
        "deployed_mean": _num(dep.mean()), "deployed_median": _num(dep.median()),
        "y2022_n": len(y22), "y2022_mean_r_per_symbol": _num(per_sym.mean()) if len(per_sym) else None,
        "worst_r": _num(r.min()) if len(r) else None,
        "dev_n": int((d <= DEV_END).sum()), "dev_mean_r": _num(done.loc[d <= DEV_END, "r_multiple"].mean()),
        "after_n": int((d > DEV_END).sum()), "after_mean_r": _num(done.loc[d > DEV_END, "r_multiple"].mean()),
    }  # fmt: skip


def period_table(trades: pd.DataFrame, overlap: pd.DataFrame, uncond: pd.DataFrame) -> list[dict]:
    rows = []
    for (name, lo, hi), (_, part) in zip(PERIOD_BOUNDS, split_periods(trades).items(), strict=True):
        done = part[part["status"] == "closed"] if len(part) else part
        r = done["r_multiple"].dropna() if len(done) else pd.Series(dtype=float)
        clu = _cluster(done, "alert_date", "r_multiple") if len(done) else {"n": 0, "mean": None}
        dep = _deployed(done) if len(done) else pd.Series(dtype=float)
        row = {"period": name, "n": len(r), "mean_r": _num(r.mean()) if len(r) else None,
               "median_r": _num(r.median()) if len(r) else None,
               "cluster_n": clu["n"], "cluster_mean_r": clu["mean"],
               "deployed_mean": _num(dep.mean()) if len(dep) else None,
               "deployed_median": _num(dep.median()) if len(dep) else None}  # fmt: skip
        for key, h in (("vix_hold_252_overlap", overlap), ("unconditional_hold_252", uncond)):
            h = h[~h["open"]] if len(h) else h
            sd = pd.to_datetime(h["signal_date"]).dt.date if len(h) else []
            sub = h[(sd >= lo) & (sd <= hi)] if len(h) else h
            row[key] = _ret_stats(sub["return"]) if len(sub) else _ret_stats(pd.Series(dtype=float))
        rows.append(row)
    return rows


def run_panic_sensitivity(
    *, universe, snapshot_run_id, features, cfg, cfg_path, symbols, signal_map, data_dir, start,
    end, etf_symbols=(), grid: Mapping[str, Sequence] = GRID, run_id: str | None = None, progress: Callable[[str], None] = lambda m: None,
) -> tuple[dict, Path]:
    t0 = time.time()
    args = dict(symbols=tuple(symbols), signal_map=dict(signal_map), start=start, end=end,
                earnings={}, etf_symbols=tuple(etf_symbols))  # fmt: skip
    variants, skipped = make_variants(cfg, grid)
    base = {"param": "default", "value": None, "is_default": True, "cfg": cfg}
    rows = []
    default_trades = None
    for i, v in enumerate([base, *variants]):
        progress(f"[{i}/{len(variants)}] {v['param']}={v['value']}")
        trades = trade_table(replay_panic(features, v["cfg"], **args), {})
        if v is base:
            default_trades = trades
        rows.append({k: v[k] for k in ("param", "value", "is_default")} | variant_metrics(trades))
    valid = _valid(features)
    slip, comm = cfg.slippage_bps / 1e4, cfg.commission_bps / 1e4
    hold_args = (features, valid, symbols, start, end, cfg.vix_th, slip, comm)
    periods = period_table(
        default_trades,
        vix_hold_trades(*hold_args, mode="overlap"),
        vix_hold_trades(*hold_args, mode="unconditional"),
    )
    n = len(variants)
    report = {
        "run_id": run_id or f"{universe}-{snapshot_run_id[:8]}-{pd.Timestamp.now('UTC'):%Y%m%dT%H%M%S}",
        "banner": f"仅描述性，不用于选参；参数取值来自规格网格；共 {n} 个变体",
        "universe": universe, "snapshot_run_id": snapshot_run_id,
        "start": start.isoformat(), "end": end.isoformat(),
        "default_config": cfg.model_dump(mode="json"),
        "skipped_params": SKIPPED_PARAMS, "skipped_variants": skipped,
        "n_variants": n, "rows": rows, "periods": periods,
        "period_note": "periods split by ALERT date; hold comparisons split by signal date, "
        "overlapping 252-session holds, open holds excluded; returns are net of cost",
        "elapsed_seconds": round(time.time() - t0, 1),
    }  # fmt: skip
    out = data_dir / "reports" / "panic_sensitivity" / report["run_id"]
    out.mkdir(parents=True, exist_ok=False)
    (out / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out


def _c(v):
    return v if isinstance(v, int) else _fmt(v)


def render_markdown(r: dict) -> str:
    keys = ["n", "mean_r", "median_r", "trimmed_mean_r", "cluster_n", "cluster_mean_r",
            "deployed_mean", "deployed_median", "y2022_mean_r_per_symbol", "worst_r",
            "dev_mean_r", "after_mean_r"]  # fmt: skip
    out = [f"# Panic re-entry sensitivity {r['run_id']}", "", f"**{r['banner']}**", "",
           f"snapshot {r['snapshot_run_id']}, {r['universe']}, {r['start']} .. {r['end']}; "
           f"elapsed {r['elapsed_seconds']}s", ""]  # fmt: skip
    for k, v in r["skipped_params"].items():
        out.append(f"- skipped {k}: {v}")
    for s in r["skipped_variants"]:
        out.append(f"- skipped {s['param']}={s['value']}: {s['reason']}")
    out += ["", "## One-at-a-time variants (default row first)", ""]
    body = [[f"{x['param']}={x['value']}" + (" (default)" if x["is_default"] else ""),
             *[_c(x.get(k)) for k in keys]] for x in r["rows"]]  # fmt: skip
    out += _table(["variant", *keys], body)
    out += ["", "## By ALERT period (default config) vs 252-session holds", ""]
    h = ["period", "n", "mean R", "median R", "clusters", "cluster mean R", "deployed mean",
         "deployed median", "VIX>th hold n/mean/median", "uncond hold n/mean/median"]
    rows = []
    for p in r["periods"]:
        f = lambda s: f"{s['n']}/{_fmt(s['mean'])}/{_fmt(s['median'])}"  # noqa: E731
        rows.append([p["period"], p["n"], _fmt(p["mean_r"]), _fmt(p["median_r"]), p["cluster_n"],
                     _fmt(p["cluster_mean_r"]), _fmt(p["deployed_mean"]), _fmt(p["deployed_median"]),
                     f(p["vix_hold_252_overlap"]), f(p["unconditional_hold_252"])])  # fmt: skip
    out += [*_table(h, rows), r["period_note"], ""]
    return "\n".join(out)
