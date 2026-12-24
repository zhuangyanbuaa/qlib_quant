"""Effectiveness check for the stateless support/resistance level table (Phase 2b).

Events use the table of session r = t-1 (frozen bounds and atr14). Verdict criteria
read only the test period (2018-2026); 2010-2017 is reported for calibration only.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from numpy.lib.stride_tricks import sliding_window_view

from quant_system.features.levels import (
    LevelArrays,
    LevelsConfig,
    _significant,
    _window_start,
    levels_at,
    prepare_level_arrays,
)
from quant_system.features.structure import add_structure_features, pivot_columns

SEED = 20261204
HOLD_DAYS = 10
DEDUP_DAYS = 10
CONTROL_SLOTS = 20  # independent random-level streams, ~20 control events per real event
N_BOOT = 2000
TEST_START = pd.Timestamp("2018-01-01")
CACHE_VERSION = "1"
VARIANTS = ("base", "no_ma", "no_pivot_flip")
MIN_EVENTS = 200
MIN_CONTROL_LIFT = 0.02
VIZ_TARGETS = [
    ("SOXX", "2020-03"), ("SOXX", "2022"), ("SOXX", "2026-11"),
    ("NVDA", "2020-03"), ("NVDA", "2022"), ("NVDA", "2026-11"),
    ("AAPL", "2022"), ("MSFT", "2020-03"), ("INTC", "2022"), ("AMD", "2026-11"),
]  # fmt: skip


@dataclass(frozen=True)
class Px:
    """One symbol's price arrays (rows aligned with LevelArrays)."""

    symbol: str
    dates: np.ndarray
    ordinal: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    atr: np.ndarray
    critical: np.ndarray


def make_px(features: pd.DataFrame, symbol: str) -> tuple[Px, LevelArrays]:
    arrays = prepare_level_arrays(features, symbol)
    frame = features[features["symbol"].astype(str).str.upper() == symbol.upper()]
    frame = frame.sort_values("session_date_ny")
    px = Px(
        symbol=arrays.symbol, dates=arrays.dates, ordinal=arrays.ordinal,
        open=frame["open"].to_numpy(float), high=arrays.high, low=arrays.low,
        close=arrays.close, atr=arrays.atr, critical=arrays.critical,
    )  # fmt: skip
    return px, arrays


def window_extremes(px: Px, k: int = HOLD_DAYS) -> tuple[np.ndarray, np.ndarray]:
    """Min/max close over rows t..t+k (NaN unless the k+1 rows are consecutive sessions)."""
    n = len(px.close)
    cmin, cmax = np.full(n, np.nan), np.full(n, np.nan)
    if n > k:
        win = sliding_window_view(px.close, k + 1)
        full = px.ordinal[k:] - px.ordinal[: n - k] == k
        cmin[: n - k] = np.where(full, win.min(axis=1), np.nan)
        cmax[: n - k] = np.where(full, win.max(axis=1), np.nan)
    return cmin, cmax


# --- shared event / hold rules (real zones, controls and baselines all use these) ----------


def support_resistance_event(low_r, high_r, low_t, high_t, lower, upper):
    """(support, resistance) first-entry masks for a zone frozen at r, observed at t=r+1."""
    return (low_r > upper) & (low_t <= upper), (high_r < lower) & (high_t >= lower)


def held_mask(side, cmin, cmax, lower, upper, atr, buf):
    """True when no close in t..t+10 validly broke the frozen edge (NaN window -> False)."""
    return np.where(side > 0, cmin >= lower - buf * atr, cmax <= upper + buf * atr)


def _adjacent(px: Px, r: np.ndarray) -> np.ndarray:
    """Zone rows whose next row exists, is the next session, and has critical prices."""
    t = r + 1
    ok = t < len(px.close)
    t = np.minimum(t, len(px.close) - 1)
    return ok & (px.ordinal[t] - px.ordinal[r] == 1) & px.critical[t]


def _dedup(df: pd.DataFrame, px: Px, gap: int = DEDUP_DAYS) -> pd.DataFrame:
    """Keep the first event per side; later ones within `gap` sessions of a kept one are dropped."""
    if df.empty:
        return df
    df = df.assign(_a=-df["strength"], _b=df["dist_atr"].abs()).sort_values(["t", "_a", "_b"])
    keep, last = [], {}
    for idx, t, side in zip(df.index, df["t"], df["side"], strict=True):
        o = px.ordinal[t]
        if side not in last or o - last[side] > gap:
            keep.append(idx)
            last[side] = o
    return df.loc[keep].drop(columns=["_a", "_b"])


def detect_events(px: Px, zones: pd.DataFrame, buf: float, *, dedup: bool = True) -> pd.DataFrame:
    """First-entry events with hold outcome. zones: r, lower, upper, grade, strength, dist_atr."""
    cols = ["t", "side", "lower", "upper", "atr", "grade", "held", "strength", "dist_atr"]
    if zones.empty:
        return pd.DataFrame(columns=cols)
    r = zones["r"].to_numpy(int)
    ok = _adjacent(px, r)
    t = np.minimum(r + 1, len(px.close) - 1)
    lower, upper = zones["lower"].to_numpy(float), zones["upper"].to_numpy(float)
    sup, res = support_resistance_event(
        px.low[r], px.high[r], px.low[t], px.high[t], lower, upper
    )
    sup, res = sup & ok, res & ok
    pick = sup | res
    out = zones[pick].copy()
    out["t"] = t[pick]
    out["side"] = np.where(sup[pick], 1, -1)
    out["atr"] = px.atr[r[pick]]
    if dedup:
        out = _dedup(out, px)
    cmin, cmax = window_extremes(px)
    tt = out["t"].to_numpy(int)
    resolved = np.where(out["side"] > 0, np.isfinite(cmin[tt]), np.isfinite(cmax[tt]))
    out["held"] = held_mask(
        out["side"].to_numpy(), cmin[tt], cmax[tt], out["lower"].to_numpy(),
        out["upper"].to_numpy(), out["atr"].to_numpy(), buf,
    )  # fmt: skip
    out = out[resolved]
    out["held"] = out["held"].astype(float)
    return out[cols].reset_index(drop=True)


def control_zones(
    zones: pd.DataFrame, px: Px, *, merge_atr: float, rng: np.random.Generator
) -> pd.DataFrame:
    """One random level per table day: uniform within +-max|dist_atr| of close_r, width of a
    random real zone of that day, rejected when closer than merge_atr*atr to any real zone."""
    cols = ["r", "lower", "upper", "grade", "strength", "dist_atr"]
    if zones.empty:
        return pd.DataFrame(columns=cols)
    g = zones.groupby("r")
    r = g.size().index.to_numpy(int)
    zmax = int(g.size().max())
    pos = zones.groupby("r").cumcount().to_numpy()
    day = np.searchsorted(r, zones["r"].to_numpy(int))
    zl = np.full((len(r), zmax), np.nan)
    zu = np.full((len(r), zmax), np.nan)
    zl[day, pos], zu[day, pos] = zones["lower"].to_numpy(), zones["upper"].to_numpy()
    maxd = g["dist_atr"].agg(lambda x: x.abs().max()).to_numpy()
    cnt = g.size().to_numpy()
    pick = (rng.random(len(r)) * cnt).astype(int)
    half = (zu[np.arange(len(r)), pick] - zl[np.arange(len(r)), pick]) / 2
    atr = px.atr[r]
    c = px.close[r] + rng.uniform(-1, 1, len(r)) * maxd * atr
    lo, up = c - half, c + half
    gap = np.maximum(np.maximum(zl - up[:, None], lo[:, None] - zu), 0.0)
    far = (np.nan_to_num(gap, nan=np.inf) >= merge_atr * atr[:, None]).all(axis=1)
    return pd.DataFrame(
        {"r": r[far], "lower": lo[far], "upper": up[far], "grade": "X", "strength": 0.0,
         "dist_atr": 0.0}
    )  # fmt: skip


def control_events(
    px: Px, zones: pd.DataFrame, *, merge_atr: float, buf: float, rng: np.random.Generator,
    slots: int = CONTROL_SLOTS,
) -> pd.DataFrame:
    """Random-level events under the exact same event, dedup and hold rules as real zones.

    Each slot is an independent stream of one random level per day (10-day dedup per slot).
    """
    out = [
        detect_events(px, control_zones(zones, px, merge_atr=merge_atr, rng=rng), buf)
        for _ in range(slots)
    ]
    return pd.concat(out, ignore_index=True)


def detect_breaks(px: Px, zones: pd.DataFrame, buf: float) -> pd.DataFrame:
    """Valid vs false breakouts of frozen zones; signed return t+1 open -> t+10 close."""
    cols = ["t", "side", "kind", "ret", "strength", "dist_atr"]
    if zones.empty:
        return pd.DataFrame(columns=cols)
    n = len(px.close)
    r = zones["r"].to_numpy(int)
    ok = _adjacent(px, r)
    t = np.minimum(r + 1, n - 1)
    lower, upper = zones["lower"].to_numpy(float), zones["upper"].to_numpy(float)
    atr = px.atr[r]
    up_x, dn_x = upper + buf * atr, lower - buf * atr
    below = px.high[r] < lower  # price below the zone: an upward break is possible
    above = px.low[r] > upper
    up_ok = ok & below & (px.high[t] >= up_x)
    dn_ok = ok & above & (px.low[t] <= dn_x)
    up_valid, dn_valid = up_ok & (px.close[t] > up_x), dn_ok & (px.close[t] < dn_x)
    pick = up_ok | dn_ok
    out = zones[pick].copy()
    out["t"] = t[pick]
    out["side"] = np.where(up_ok[pick], 1, -1)
    out["kind"] = np.where((up_valid | dn_valid)[pick], "valid", "false")
    out = _dedup(out, px)
    tt = out["t"].to_numpy(int)
    good = (tt + 10 < n) & (tt + 1 < n)
    t10, t1 = np.minimum(tt + 10, n - 1), np.minimum(tt + 1, n - 1)
    good &= (px.ordinal[t10] - px.ordinal[tt] == 10) & (px.ordinal[t1] - px.ordinal[tt] == 1)
    out["ret"] = out["side"] * (px.close[t10] / px.open[t1] - 1)
    return out[good][cols].reset_index(drop=True)


# --- statistics ----------------------------------------------------------------------------


def by_month(dates: pd.Series, values: pd.Series) -> dict[str, tuple[float, int]]:
    """Calendar-month blocks (all symbols pooled): month -> (sum of values, count)."""
    month = pd.to_datetime(dates).dt.strftime("%Y-%m")
    agg = pd.DataFrame({"m": month.to_numpy(), "v": values.to_numpy(float)}).groupby("m")["v"]
    return {m: (float(s), int(c)) for m, s, c in zip(agg.sum().index, agg.sum(), agg.count(), strict=True)}  # noqa: E501


def by_quarter(dates: pd.Series, values: pd.Series) -> dict[str, tuple[float, int]]:
    """Calendar-quarter blocks (all symbols pooled): quarter (e.g. "2015Q3") -> (sum, count)."""
    quarter = pd.to_datetime(dates).dt.to_period("Q").astype(str)
    agg = pd.DataFrame({"q": quarter.to_numpy(), "v": values.to_numpy(float)}).groupby("q")["v"]
    return {q: (float(s), int(c)) for q, s, c in zip(agg.sum().index, agg.sum(), agg.count(), strict=True)}  # noqa: E501


def _bootstrap_draws(a, b, n_boot: int, seed: int) -> tuple[float, np.ndarray]:
    months = sorted(set(a) | set(b or {}))
    if not months:
        return float("nan"), np.full(1, np.nan)
    xa = np.array([a.get(m, (0.0, 0)) for m in months], float)
    xb = np.array([b.get(m, (0.0, 0)) for m in months], float) if b is not None else None

    def rate(x, idx=None):
        s = x[:, 0] if idx is None else x[idx, 0]
        n = x[:, 1] if idx is None else x[idx, 1]
        with np.errstate(invalid="ignore", divide="ignore"):
            return s.sum(axis=-1) / n.sum(axis=-1)

    idx = np.random.default_rng(seed).integers(0, len(months), (n_boot, len(months)))
    point = rate(xa) - (rate(xb) if xb is not None else 0.0)
    draws = rate(xa, idx) - (rate(xb, idx) if xb is not None else 0.0)
    return float(point), draws


def bootstrap_diff(a, b=None, *, n_boot: int = N_BOOT, seed: int = SEED) -> dict:
    """Mean(a) - mean(b) with a 95% CI from a calendar-month block bootstrap."""
    point, draws = _bootstrap_draws(a, b, n_boot, seed)
    draws = draws[np.isfinite(draws)]
    lo, hi = np.percentile(draws, [2.5, 97.5]) if len(draws) else (np.nan, np.nan)
    return {
        "point": point, "lo": float(lo), "hi": float(hi),
        "n_a": int(sum(n for _, n in a.values())),
        "n_b": int(sum(n for _, n in b.values())) if b is not None else None,
    }  # fmt: skip


def evaluate_criteria(summary: dict) -> dict:
    """Checkpoint 2b criteria (test period only). Returns per-criterion results and verdict."""
    hold = summary["hold_rate"]
    checks = [
        ("A events >= 200", summary["n_A"] >= MIN_EVENTS, summary["n_A"]),
        ("B events >= 200", summary["n_B"] >= MIN_EVENTS, summary["n_B"]),
        ("A/B vs random CI lower >= 2pp", summary["vs_random_lo"] >= MIN_CONTROL_LIFT,
         summary["vs_random_lo"]),
        ("A/B vs raw swing CI lower > 0", summary["vs_raw_lo"] > 0, summary["vs_raw_lo"]),
        ("grade monotonic A > B > C", bool(hold["A"] > hold["B"] > hold["C"]),
         [hold["A"], hold["B"], hold["C"]]),
    ]  # fmt: skip
    rows = [{"criterion": c, "passed": bool(ok and np.isfinite(ok)), "value": v} for c, ok, v in checks]  # noqa: E501
    return {"criteria": rows, "verdict": "PASS" if all(r["passed"] for r in rows) else "FAIL"}


# --- level tables (parallel, cached) -------------------------------------------------------


def _compute_variant(args):
    frame, symbol, cfg_json, variant, start = args
    cfg = LevelsConfig.model_validate_json(cfg_json)
    arrays = prepare_level_arrays(frame, symbol)
    if variant == "no_ma":
        arrays = replace(arrays, ma=np.full_like(arrays.ma, np.nan))
    elif variant == "no_pivot_flip":
        arrays = replace(
            arrays, pv_conf=arrays.pv_conf[:0], pv_high=arrays.pv_high[:0],
            pv_price=arrays.pv_price[:0], pv_row=arrays.pv_row[:0],
        )  # fmt: skip
    rows, raw = [], []
    for t in np.flatnonzero((arrays.dates >= np.datetime64(start)) & arrays.critical):
        atr = arrays.atr[t]
        for z in levels_at(arrays, int(t), cfg):
            rows.append((t, z.lower, z.upper, z.grade, z.strength, z.dist_atr))
        if variant == "base" and np.isfinite(atr) and atr > 0:
            a = int(np.searchsorted(arrays.pv_conf, _window_start(arrays, int(t), cfg), "left"))
            b = int(np.searchsorted(arrays.pv_conf, t, "right"))
            for p in _significant(arrays, a, b, cfg):
                price, half = arrays.pv_price[p], cfg.zone_k * atr
                raw.append((t, price - half, price + half, "R", 0.0,
                            (price - arrays.close[t]) / atr))  # fmt: skip
    cols = ["r", "lower", "upper", "grade", "strength", "dist_atr"]
    return pd.DataFrame(rows, columns=cols), pd.DataFrame(raw, columns=cols)


def level_tables(
    features: pd.DataFrame,
    symbols: tuple[str, ...],
    cfg: LevelsConfig,
    *,
    cache_dir: Path,
    snapshot_run_id: str,
    start: date,
    end: date,
    max_workers: int = 8,
) -> dict[tuple[str, str], pd.DataFrame]:
    """Zone tables per (symbol, variant) plus ('base_raw') swing baselines, cached on disk."""
    key = hashlib.sha1(
        json.dumps([CACHE_VERSION, snapshot_run_id, cfg.model_dump(), str(start), str(end)],
                   sort_keys=True).encode()
    ).hexdigest()[:12]  # fmt: skip
    cache_dir.mkdir(parents=True, exist_ok=True)

    def path(symbol, variant):
        return cache_dir / f"{snapshot_run_id[:8]}_{key}_{symbol}_{variant}.parquet"

    tables: dict[tuple[str, str], pd.DataFrame] = {}
    todo = []
    for symbol in symbols:
        sym_frame = None
        for variant in VARIANTS:
            files = [path(symbol, variant)] + ([path(symbol, "raw")] if variant == "base" else [])
            if all(f.exists() for f in files):
                tables[(symbol, variant)] = pd.read_parquet(files[0])
                if variant == "base":
                    tables[(symbol, "raw")] = pd.read_parquet(files[1])
                continue
            if sym_frame is None:
                sym_frame = features[features["symbol"].astype(str).str.upper() == symbol]
            todo.append((sym_frame, symbol, cfg.model_dump_json(), variant, str(start)))
    if todo:
        workers = max(1, min(max_workers, 8, os.cpu_count() or 1, len(todo)))
        if workers == 1:
            results = map(_compute_variant, todo)
        else:
            pool = ProcessPoolExecutor(max_workers=workers)
            results = pool.map(_compute_variant, todo)
        for task, (zones, raw) in zip(todo, results, strict=True):
            _, symbol, _, variant, _ = task
            zones.to_parquet(path(symbol, variant))
            tables[(symbol, variant)] = zones
            if variant == "base":
                raw.to_parquet(path(symbol, "raw"))
                tables[(symbol, "raw")] = raw
        if workers > 1:
            pool.shutdown()
    return tables


# --- analysis ------------------------------------------------------------------------------


def _stamp(df: pd.DataFrame, px: Px) -> pd.DataFrame:
    return df.assign(symbol=px.symbol, date=pd.to_datetime(px.dates[df["t"].to_numpy(int)]))


def _period(events: pd.DataFrame, period: str) -> pd.DataFrame:
    return events[(events["date"] >= TEST_START) == (period == "test")]


def _summary_rows(events: pd.DataFrame) -> dict:
    out = {}
    for name, sel in (("A", ["A"]), ("B", ["B"]), ("C", ["C"]), ("AB", ["A", "B"])):
        g = events[events["grade"].isin(sel)]
        out[name] = {"n": len(g), "hold_rate": float(g["held"].mean()) if len(g) else None}
    return out


def analyze(
    features: pd.DataFrame,
    symbols: tuple[str, ...],
    cfg: LevelsConfig,
    *,
    cache_dir: Path,
    snapshot_run_id: str,
    start: date,
    end: date,
    n_boot: int = N_BOOT,
    max_workers: int = 8,
    progress=lambda message: None,
) -> dict:
    tables = level_tables(
        features, symbols, cfg, cache_dir=cache_dir, snapshot_run_id=snapshot_run_id,
        start=start, end=end, max_workers=max_workers,
    )  # fmt: skip
    progress("level tables ready")
    rng = np.random.default_rng(SEED)
    buf = cfg.break_buf_atr
    ev: dict[str, list[pd.DataFrame]] = {v: [] for v in ("base", "raw", "no_ma", "no_pivot_flip")}
    brk, ctrl = [], []
    for symbol in symbols:
        px, _ = make_px(features, symbol)
        for name in ("base", "raw", "no_ma", "no_pivot_flip"):
            key = (symbol, name)
            events = detect_events(px, tables[key], buf)
            ev[name].append(_stamp(events, px))
        base_ev = ev["base"][-1]
        ab = base_ev[base_ev["grade"].isin(["A", "B"])]
        zb = tables[(symbol, "base")]
        ctrl.append(
            _stamp(control_events(px, zb, merge_atr=cfg.merge_atr, buf=buf, rng=rng), px)
        )
        brk.append(_stamp(detect_breaks(px, zb[zb["grade"].isin(["A", "B"])], buf), px))
        progress(f"{symbol}: {len(base_ev)} base events")
    ev = {k: pd.concat(v, ignore_index=True) for k, v in ev.items()}
    ctrl = pd.concat(ctrl, ignore_index=True)
    ab_ev = ev["base"][ev["base"]["grade"].isin(["A", "B"])]
    brk = pd.concat(brk, ignore_index=True)

    report: dict = {"periods": {}}
    for period in ("calibration", "test"):
        base = _period(ev["base"], period)
        ab = _period(ab_ev, period)
        raw = _period(ev["raw"], period)
        rnd = _period(ctrl, period)
        held_ab = by_month(ab["date"], ab["held"])
        vs_random = bootstrap_diff(
            held_ab, by_month(rnd["date"], rnd["held"]), n_boot=n_boot
        )
        vs_raw = bootstrap_diff(held_ab, by_month(raw["date"], raw["held"]), n_boot=n_boot)
        grades = _summary_rows(base)
        steps = {}
        for hi, lo in (("A", "B"), ("B", "C")):
            ga, gb = (base[base["grade"] == g] for g in (hi, lo))
            steps[f"{hi}-{lo}"] = bootstrap_diff(
                by_month(ga["date"], ga["held"]), by_month(gb["date"], gb["held"]), n_boot=n_boot
            )
        ablation = {}
        for name in ("no_ma", "no_pivot_flip"):
            ab_var = _period(ev[name], period)
            ab_var = ab_var[ab_var["grade"].isin(["A", "B"])]
            ablation[name] = {
                "events_AB": len(ab_var),
                "hold_AB": float(ab_var["held"].mean()) if len(ab_var) else None,
                "events_all": len(_period(ev[name], period)),
                "hold_all": float(_period(ev[name], period)["held"].mean()),
                "vs_base_AB": bootstrap_diff(
                    by_month(ab_var["date"], ab_var["held"]), held_ab, n_boot=n_boot
                ) if len(ab_var) else None,
            }  # fmt: skip
        ablation["base"] = {"events_all": len(base), "hold_all": float(base["held"].mean()), "events_AB": len(ab), "hold_AB": float(ab["held"].mean()) if len(ab) else None}  # noqa: E501
        cont = {}
        bp = _period(brk, period)
        for kind in ("valid", "false"):
            g = bp[bp["kind"] == kind]
            cont[kind] = bootstrap_diff(by_month(g["date"], g["ret"]), n_boot=n_boot)
        v, f = (bp[bp["kind"] == k] for k in ("valid", "false"))
        cont["valid_minus_false"] = bootstrap_diff(
            by_month(v["date"], v["ret"]), by_month(f["date"], f["ret"]), n_boot=n_boot
        )
        report["periods"][period] = {
            "grades": grades,
            "events_AB": len(ab),
            "control_events": len(rnd),
            "raw_swing_events": len(raw),
            "hold_AB": float(ab["held"].mean()) if len(ab) else None,
            "hold_control": float(rnd["held"].mean()) if len(rnd) else None,
            "hold_raw": float(raw["held"].mean()) if len(raw) else None,
            "AB_minus_random": vs_random,
            "AB_minus_raw": vs_raw,
            "grade_steps": steps,
            "ablation": ablation,
            "breakout_continuation": cont,
        }
    t = report["periods"]["test"]
    summary = {
        "n_A": t["grades"]["A"]["n"], "n_B": t["grades"]["B"]["n"],
        "vs_random_lo": t["AB_minus_random"]["lo"], "vs_raw_lo": t["AB_minus_raw"]["lo"],
        "hold_rate": {g: t["grades"][g]["hold_rate"] if t["grades"][g]["hold_rate"] is not None
                      else float("nan") for g in "ABC"},
    }  # fmt: skip
    report["checkpoint_2b"] = evaluate_criteria(summary)
    report["_tables"] = tables
    return report


# --- visualization (optional) --------------------------------------------------------------


def plot_levels(features, tables, out_dir: Path) -> dict:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return {"skipped": "matplotlib not installed", "files": []}
    files, errors = [], {}
    for symbol, period in VIZ_TARGETS:
        zones = tables.get((symbol, "base"))
        if zones is None or zones.empty:
            continue
        try:
            px, _ = make_px(features, symbol)
            dates = pd.to_datetime(px.dates)
            rows = np.flatnonzero(dates.strftime("%Y-%m-%d").str.startswith(period))
            if not len(rows):
                continue
            lo, hi = rows[0], rows[-1]
            fig, ax = plt.subplots(figsize=(12, 6))
            for i in range(lo, hi + 1):
                up = px.close[i] >= px.open[i]
                ax.vlines(i, px.low[i], px.high[i], color="#2a9d8f" if up else "#e76f51", lw=0.8)
                ax.vlines(i, px.open[i], px.close[i], color="#2a9d8f" if up else "#e76f51", lw=3)
            for z in zones[zones["r"] == hi].itertuples():
                ax.axhspan(z.lower, z.upper, alpha=0.25, color={"A": "#1d3557", "B": "#457b9d"}.get(z.grade, "#a8dadc"))  # noqa: E501
            ax.set_title(f"{symbol} {period}: zones at {dates[hi].date()} (dark=A, mid=B, light=C)")
            path = out_dir / f"{symbol}_{period}.png"
            fig.savefig(path, dpi=100)
            plt.close(fig)
            files.append(path.name)
        except Exception as exc:  # report, do not hide
            errors[f"{symbol}_{period}"] = repr(exc)
    return {"skipped": None, "files": files, "errors": errors}


# --- report --------------------------------------------------------------------------------


def _pct(x) -> str:
    return "n/a" if x is None or not np.isfinite(x) else f"{100 * x:.1f}%"


def _ci(d) -> str:
    return f"{_pct(d['point'])} [{_pct(d['lo'])}, {_pct(d['hi'])}]"


def render_markdown(report: dict) -> str:
    m = report["meta"]
    lines = [
        f"# Levels validation, basket {m['basket']}: {report['checkpoint_2b']['verdict']}",
        "",
        f"snapshot `{m['snapshot_run_id']}`, symbols {', '.join(m['symbols'])}, "
        f"{m['start']}..{m['end']}, bootstrap {m['n_boot']} (calendar-month blocks, seed {m['seed']}), "  # noqa: E501
        f"elapsed {m['elapsed_seconds']:.0f}s",
        "",
        "## Checkpoint 2b (test period 2018-2026)",
        "",
    ]
    for row in report["checkpoint_2b"]["criteria"]:
        lines.append(f"- {'PASS' if row['passed'] else 'FAIL'}: {row['criterion']} ({row['value']})")  # noqa: E501
    for period, p in report["periods"].items():
        lines += ["", f"## Period: {period}", "", "| grade | events | hold rate |", "|---|---|---|"]
        lines += [f"| {g} | {s['n']} | {_pct(s['hold_rate'])} |" for g, s in p["grades"].items()]
        lines += [
            "",
            f"- A/B hold {_pct(p['hold_AB'])}; random control {_pct(p['hold_control'])} "
            f"({p['control_events']} control events for {p['events_AB']} A/B events); "
            f"raw swing {_pct(p['hold_raw'])} ({p['raw_swing_events']} events)",
            f"- A/B minus random: {_ci(p['AB_minus_random'])}",
            f"- A/B minus raw swing: {_ci(p['AB_minus_raw'])}",
            f"- A minus B: {_ci(p['grade_steps']['A-B'])}; B minus C: {_ci(p['grade_steps']['B-C'])}",  # noqa: E501
            "",
            "Ablation (A/B events; no_pivot_flip leaves only C-grade MA zones):",
        ]
        for name, a in p["ablation"].items():
            diff = f", vs base {_ci(a['vs_base_AB'])}" if a.get("vs_base_AB") else ""
            lines.append(
                f"- {name}: A/B events {a['events_AB']}, hold {_pct(a['hold_AB'])}{diff}; "
                f"all grades {a['events_all']} events, hold {_pct(a['hold_all'])}"
            )
        lines.append("")
        lines.append("Breakout continuation (signed 10d return, t+1 open to t+10 close, A/B zones):")  # noqa: E501
        for kind, d in p["breakout_continuation"].items():
            lines.append(f"- {kind}: {_ci(d)} (n={d['n_a']})")
    viz = report["visualization"]
    lines += ["", "## Visualization", "", viz["skipped"] or f"{len(viz['files'])} PNG written"]
    return "\n".join(lines) + "\n"


def run_levels_validation(
    *,
    basket: str,
    snapshot_run_id: str,
    features: pd.DataFrame,
    symbols: tuple[str, ...],
    cfg: LevelsConfig,
    data_dir: Path,
    start: date,
    end: date,
    n_boot: int = N_BOOT,
    max_workers: int = 8,
    progress=lambda message: None,
) -> tuple[dict, Path]:
    began = time.perf_counter()
    report = analyze(
        features, symbols, cfg, cache_dir=data_dir / "reports" / "levels" / "cache",
        snapshot_run_id=snapshot_run_id, start=start, end=end, n_boot=n_boot,
        max_workers=max_workers, progress=progress,
    )  # fmt: skip
    tables = report.pop("_tables")
    run_id = f"{snapshot_run_id[:8]}-{basket}-{datetime.now(UTC):%Y%m%dT%H%M%S}"
    out_dir = data_dir / "reports" / "levels" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    report["visualization"] = plot_levels(features, tables, out_dir)
    report["meta"] = {
        "basket": basket, "snapshot_run_id": snapshot_run_id, "symbols": list(symbols),
        "start": str(start), "end": str(end), "n_boot": n_boot, "seed": SEED,
        "config": cfg.model_dump(), "run_id": run_id,
        "elapsed_seconds": time.perf_counter() - began,
    }  # fmt: skip
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=float), encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out_dir


def prepare_features(features: pd.DataFrame, symbols: tuple[str, ...]) -> pd.DataFrame:
    """Restrict to the validation symbols, then add atr14/vol_ma20 and pivot columns."""
    frame = features[features["symbol"].astype(str).str.upper().isin(symbols)].reset_index(drop=True)  # noqa: E501
    frame = add_structure_features(frame)
    return frame.join(pivot_columns(frame))
