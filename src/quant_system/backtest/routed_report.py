# ruff: noqa: E501
"""Phase 6b routed portfolio backtest: router decides which strategy may open a NEW signal.

Per symbol and session the router (`strategy.router`) picks panic_reentry (signal ETF in
ALERT/ARMED), buy_the_dip (GREEN/YELLOW) or none. panic_reentry episodes are evaluated
independently of holdings (user decision) and only ever enter inside a panic window, so they are
taken as replayed. Buy-the-dip signals are accepted only on days routed to buy_the_dip, then
deduplicated by their own rule. Open signals always run to their own exits. Each mode keeps its own
R: buy_the_dip uses the common exit (R = stop_atr_multiple x atr20), panic its own risk.

Returns are per deployed capital (panic: return / weight); open trades are excluded from stats.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.panic_report import NO_EARNINGS_WARNING
from quant_system.backtest.signal_outcomes import BUY_THE_DIP_CONFIG, session_positions
from quant_system.backtest.signal_report import (
    _fmt,
    _num,
    _table,
    buy_the_dip_events,
    buy_the_dip_signal_rows,
    r_stats,
)
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.events import EarningsEvent
from quant_system.strategy.config import (
    PanicReentryConfig,
    TrendPullbackConfig,
    load_buy_the_dip_config,
)
from quant_system.strategy.market_regime import classify_market_regime
from quant_system.strategy.panic_reentry import FULL_HISTORY_START, replay_panic
from quant_system.strategy.router import DIP, NONE, PANIC, PANIC_WINDOW, route_series

MODES = (DIP, PANIC)
AB_CAVEAT = (
    "panic_reentry leg is fully blocked for lack of earnings data; rejected buy_the_dip signals have "
    "no replacement, so the before/after buy_the_dip difference only describes the rejected "
    "sample and does not measure the routing effect"
)


def regime_by_session(features: pd.DataFrame) -> pd.Series:
    """Benchmark regime per session (same classifier as buy_the_dip); missing session = RED."""
    cfg = load_buy_the_dip_config(BUY_THE_DIP_CONFIG).strategy
    bench = features[features["symbol"] == cfg.benchmark_symbol.upper()].sort_values("session_date_ny")
    regime = classify_market_regime(
        bench, yellow_maximum_ma50_decline=cfg.yellow_maximum_ma50_decline
    )
    return pd.Series(regime.to_numpy(), index=pd.to_datetime(bench["session_date_ny"]))


def route_grid(
    features: pd.DataFrame,
    symbols: Sequence[str],
    signal_map: Mapping[str, str],
    signal_states: pd.DataFrame,
    regime: pd.Series,
) -> pd.DataFrame:
    """One row per traded symbol and valid-price session: signal-ETF state, regime, route, return."""
    valid = price_quality_mask(features)
    if "critical_prices_available" in features:
        valid &= features["critical_prices_available"].fillna(False).astype(bool)
    frame = features.loc[valid & features["symbol"].isin(symbols), ["symbol", "session_date_ny", "close"]]
    frame = frame.assign(session=pd.to_datetime(frame["session_date_ny"])).sort_values(
        ["symbol", "session"], kind="stable"
    )
    frame["ret"] = frame.groupby("symbol")["close"].pct_change()
    # forward return: close(t+1)/close(t)-1, only when t+1 is the adjacent NYSE session
    by_sym = frame.groupby("symbol")
    adjacent = (_pos(by_sym["session"].shift(-1).fillna(pd.Timestamp("2100-01-01"))) - _pos(frame["session"])) == 1
    frame["fwd"] = (by_sym["close"].shift(-1) / frame["close"] - 1).where(adjacent)
    frame["signal_symbol"] = frame["symbol"].map(signal_map)
    states = signal_states.assign(session=pd.to_datetime(signal_states["session_date"]))
    frame = frame.merge(
        states[["signal_symbol", "session", "state"]], on=["signal_symbol", "session"], how="left"
    )
    frame["regime"] = frame["session"].map(regime).fillna("RED")
    frame["route"] = route_series(
        frame["state"].astype(object).where(frame["state"].notna(), None),
        frame["regime"],
    ).to_numpy()
    return frame[["symbol", "session", "state", "regime", "route", "ret", "fwd"]].reset_index(drop=True)


def route_buy_the_dip(rows: pd.DataFrame, grid: pd.DataFrame) -> tuple[pd.DataFrame, dict]:
    """Keep buy_the_dip signals on DIP-routed days; count the rejected by reason."""
    if rows.empty:
        return rows, {"raw": 0, "accepted": 0, "rejected_panic_window": 0,
                      "rejected_red_no_panic": 0, "rejected_no_route_row": 0}  # fmt: skip
    key = rows.assign(session=pd.to_datetime(rows["signal_session"])).merge(
        grid[["symbol", "session", "state", "route"]], on=["symbol", "session"], how="left"
    )
    keep = (key["route"] == DIP).to_numpy()
    panic = key["state"].isin(PANIC_WINDOW).to_numpy() & ~keep
    missing = key["route"].isna().to_numpy()
    counts = {
        "raw": len(rows),
        "accepted": int(keep.sum()),
        "rejected_panic_window": int(panic.sum()),
        "rejected_red_no_panic": int((~keep & ~panic & ~missing).sum()),
        "rejected_no_route_row": int(missing.sum()),
    }
    return rows.loc[keep].reset_index(drop=True), counts


def _fwd_stats(g: pd.DataFrame) -> dict:
    """Forward (t+1) return stats, pooled and date-clustered (mean across symbols per date first)."""
    f = g["fwd"].dropna()
    by_date = g.dropna(subset=["fwd"]).groupby("session")["fwd"].mean()
    n = len(by_date)
    return {
        "symbol_days": len(g),
        "fwd_n": len(f),
        "fwd_mean": _num(f.mean()) if len(f) else None,
        "fwd_up_share": _num((f > 0).mean()) if len(f) else None,
        "same_day_mean": _num(g["ret"].mean()) if g["ret"].notna().any() else None,
        "clustered_dates": n,
        "clustered_mean": _num(by_date.mean()) if n else None,
        "clustered_se": _num(by_date.std(ddof=1) / np.sqrt(n)) if n > 1 else None,
    }


def red_no_panic(grid: pd.DataFrame) -> dict:
    """Days routed to `none` (RED regime and no panic window) and the forward return after them.

    Labels are set at the close of t, so the same-day return is already known and says nothing
    about waiting; the relevant number is the t+1 return (`fwd`).
    """
    flag = grid["route"] == NONE
    groups = {**{r: grid[grid["route"] == r] for r in (NONE, DIP, PANIC)}, "all": grid}
    per = {}
    for sym, g in grid.groupby("symbol"):
        f = g[g["route"] == NONE]
        per[sym] = {
            "days": len(f),
            "valid_days": len(g),
            "share": _num(len(f) / len(g)) if len(g) else None,
            "fwd_mean": _num(f["fwd"].mean()) if f["fwd"].notna().any() else None,
            "same_day_mean": _num(f["ret"].mean()) if f["ret"].notna().any() else None,
        }
    by_year = grid.groupby(grid["session"].dt.year)["route"].agg(
        days=lambda s: int((s == NONE).sum()), valid_days="size"
    )
    return {
        "symbol_days": int(flag.sum()),
        "valid_symbol_days": len(grid),
        "share": _num(flag.mean()) if len(grid) else None,
        "sessions": int(grid.loc[flag, "session"].nunique()),
        "sessions_total": int(grid["session"].nunique()),
        "forward_by_route": {k: _fwd_stats(g) for k, g in groups.items()},
        "by_year": {
            str(y): {"days": int(v["days"]), "share": _num(v["days"] / v["valid_days"])}
            for y, v in by_year.iterrows()
        },
        "by_symbol": per,
        "route_day_counts": {k: int(v) for k, v in grid["route"].value_counts().items()},
    }


def _pos(col: pd.Series) -> np.ndarray:
    return session_positions(pd.DatetimeIndex(pd.to_datetime(col)))


def closed_trades(btd_events: pd.DataFrame, panic_episodes: pd.DataFrame) -> pd.DataFrame:
    """Unified table: mode, symbol, entry/exit session, deployed return, own R, status."""
    parts = []
    if len(btd_events):
        e = btd_events[btd_events["entry_status"] == "entered"]
        parts.append(
            pd.DataFrame(
                {
                    "mode": DIP, "symbol": e["symbol"], "signal_date": e["signal_session"],
                    "entry": e["entry_session"], "exit": e["exit_session"],
                    "deployed_return": e["return_pct"], "r": e["r_multiple"],
                    "open": e["open"].astype(bool),
                }
            )
        )
    if len(panic_episodes):
        p = panic_episodes[panic_episodes["status"].isin(["closed", "open"])]
        w = pd.to_numeric(p["weight"], errors="coerce").where(lambda x: x > 0)
        parts.append(
            pd.DataFrame(
                {
                    "mode": PANIC, "symbol": p["symbol"], "signal_date": p["alert_date"],
                    "entry": p["fill_session"], "exit": p["exit_session"],
                    "deployed_return": pd.to_numeric(p["return_pct"], errors="coerce") / w,
                    "r": pd.to_numeric(p["r_multiple"], errors="coerce"),
                    "open": p["status"] == "open",
                }
            )
        )
    cols = ["mode", "symbol", "signal_date", "entry", "exit", "deployed_return", "r", "open"]
    out = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=cols)
    out["open"] = out["open"].astype(bool)
    return out


def mode_stats(t: pd.DataFrame) -> dict:
    done = t[~t["open"]]
    hold = (
        pd.Series(_pos(done["exit"]) - _pos(done["entry"])) if len(done) else pd.Series(dtype=float)
    )
    ret = pd.to_numeric(done["deployed_return"], errors="coerce").dropna()
    return {
        "entered": len(t),
        "open": int(t["open"].sum()),
        "closed": len(done),
        "win_rate": _num((ret > 0).mean()) if len(ret) else None,
        "r": r_stats(done["r"]),
        "deployed_return": {
            "mean": _num(ret.mean()) if len(ret) else None,
            "median": _num(ret.median()) if len(ret) else None,
            "sum": _num(ret.sum()) if len(ret) else None,
        },
        "hold_sessions": {
            "mean": _num(hold.mean()) if len(hold) else None,
            "median": _num(hold.median()) if len(hold) else None,
        },
    }


def per_year(t: pd.DataFrame) -> dict:
    year = pd.to_datetime(t["entry"]).dt.year
    out = {}
    for y in sorted(year.dropna().unique()):
        g = t[year == y]
        out[str(int(y))] = {m: int((g["mode"] == m).sum()) for m in MODES} | {"total": len(g)}
    return out


def control_check(baseline: pd.DataFrame, routed: pd.DataFrame, grid: pd.DataFrame) -> dict:
    """Does routing leave buy_the_dip untouched on DIP-routed days? Compared on entered trades."""
    def entered(ev):
        return ev[ev["entry_status"] == "entered"] if len(ev) else ev

    base, rout = entered(baseline), entered(routed)
    key = ["symbol", "signal_session"]
    route_of = grid.set_index(["symbol", "session"])["route"]

    def on_dip(ev):
        if ev.empty:
            return ev
        idx = pd.MultiIndex.from_arrays([ev["symbol"], pd.to_datetime(ev["signal_session"])])
        return ev[(route_of.reindex(idx).to_numpy() == DIP)]

    base_dip = on_dip(base)
    cols = ["entry_session", "exit_session", "return_pct", "r_multiple"]
    merged = (
        base_dip[[*key, *cols]].merge(
            rout[[*key, *cols]], on=key, how="outer", suffixes=("_base", "_routed"), indicator=True
        )
        if len(base_dip) or len(rout)
        else pd.DataFrame(columns=["_merge"])
    )
    both = merged[merged["_merge"] == "both"] if len(merged) else merged
    mismatch = pd.Series(False, index=both.index)
    for c in cols if len(both) else ():  # equal only when identical, or NaN on both sides
        x, y = both[f"{c}_base"], both[f"{c}_routed"]
        mismatch |= ~((x == y) | (x.isna() & y.isna()))
    diff = (both["r_multiple_base"] - both["r_multiple_routed"]).abs().max() if len(both) else 0.0
    only_base = int((merged["_merge"] == "left_only").sum()) if len(merged) else 0
    only_routed = int((merged["_merge"] == "right_only").sum()) if len(merged) else 0
    return {
        "baseline_entered_all_days": len(base),
        "baseline_entered_on_dip_days": len(base_dip),
        "routed_entered": len(rout),
        "only_in_baseline_on_dip_days": only_base,
        "only_in_routed": only_routed,
        "max_abs_r_diff_common": _num(0.0 if pd.isna(diff) else diff),
        "common_trades_with_any_difference": int(mismatch.sum()),
        "compared_columns": cols,
        "identical_on_dip_days": bool(only_base == 0 and only_routed == 0 and not mismatch.any()),
        "note": "a baseline trade opened on a rejected panic-window day can block a later dip signal "
        "through dedup; such differences show up as only_in_routed",
    }


def rejected_stats(trades: pd.DataFrame) -> dict:
    """R statistics of the closed buy_the_dip signals the router rejected (standalone dedup)."""
    done = trades[~trades["open"]] if len(trades) else trades
    r = pd.to_numeric(done["r"], errors="coerce").dropna() if len(done) else pd.Series(dtype=float)
    return {
        "n": len(r),
        "r_mean": _num(r.mean()) if len(r) else None,
        "r_median": _num(r.median()) if len(r) else None,
        "win_rate": _num((r > 0).mean()) if len(r) else None,
        "r_se": _num(r.std(ddof=1) / np.sqrt(len(r))) if len(r) > 1 else None,
    }


def run_routed_report(
    *,
    universe: str,
    snapshot_run_id: str,
    features: pd.DataFrame,
    panic_cfg: PanicReentryConfig,
    exec_cfg: TrendPullbackConfig,
    symbols: Sequence[str],
    signal_map: Mapping[str, str],
    earnings: Mapping[str, Sequence[EarningsEvent]],
    data_dir: Path,
    end: date,
    start: date = FULL_HISTORY_START,
    etf_symbols: Collection[str] = (),
    run_id: str | None = None,
    progress: Callable[[str], None] = lambda message: None,
) -> tuple[dict, Path]:
    """Replay always starts at FULL_HISTORY_START; `start` only trims what is reported."""
    symbols = tuple(symbols)
    progress(f"routed {universe}: {len(symbols)} symbols, replay from {FULL_HISTORY_START}")
    result = replay_panic(
        features, panic_cfg, symbols=symbols, signal_map=dict(signal_map), start=FULL_HISTORY_START,
        end=end, earnings=dict(earnings), etf_symbols=tuple(etf_symbols),
    )  # fmt: skip
    regime = regime_by_session(features)
    grid = route_grid(features, symbols, signal_map, result.signal_states, regime)
    grid = grid[(grid["session"] >= pd.Timestamp(start)) & (grid["session"] <= pd.Timestamp(end))]
    rows = buy_the_dip_signal_rows(features, symbols=symbols, start=start, end=end)
    kept, rejected = route_buy_the_dip(rows, grid)
    routed_btd = buy_the_dip_events(features, exec_cfg, symbols=symbols, start=start, end=end, rows=kept)
    baseline = buy_the_dip_events(features, exec_cfg, symbols=symbols, start=start, end=end, rows=rows)
    ep = result.episodes
    if len(ep):
        ep = ep[pd.to_datetime(ep["alert_date"]) >= pd.Timestamp(start)]
    kept_keys = set(zip(kept["symbol"], kept["signal_session"], strict=True))
    is_rejected = [k not in kept_keys for k in zip(rows["symbol"], rows["signal_session"], strict=True)] if len(rows) else []
    rejected_rows = rows.loc[is_rejected].reset_index(drop=True) if len(rows) else rows
    rejected_trades = closed_trades(
        buy_the_dip_events(features, exec_cfg, symbols=symbols, start=start, end=end, rows=rejected_rows)
        if len(rejected_rows) else rejected_rows,
        ep.iloc[0:0],
    )
    trades = closed_trades(routed_btd, ep)
    base_trades = closed_trades(baseline, ep.iloc[0:0])
    no_earnings = universe != "etf" and not any(len(e) for e in earnings.values())
    report = {
        "run_id": run_id or f"routed-{universe}-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        "universe": universe,
        "snapshot_run_id": snapshot_run_id,
        "replay_start": FULL_HISTORY_START.isoformat(),
        "report_start": start.isoformat(),
        "end": end.isoformat(),
        "symbols": list(symbols),
        "signal_map": dict(signal_map),
        "rearm_cooldown": panic_cfg.rearm_cooldown,
        "batch_pcts": list(panic_cfg.batch_pcts),
        "data_warning": NO_EARNINGS_WARNING if no_earnings else None,
        "return_basis": "per deployed capital (panic: return / weight); R per mode's own definition; "
        "open trades excluded from statistics",
        "signals_per_year": per_year(trades),
        "by_mode": {m: mode_stats(trades[trades["mode"] == m]) for m in MODES},
        "combined": {
            k: v for k, v in mode_stats(trades).items() if k in ("entered", "open", "closed", "win_rate", "deployed_return", "hold_sessions")
        },
        "buy_the_dip_routing": rejected,
        "buy_the_dip_rejected_stats": rejected_stats(rejected_trades),
        "ab_caveat": AB_CAVEAT if no_earnings else None,
        "panic": {
            "episodes": len(ep),
            "no_entry": int((ep["status"] == "no_entry").sum()) if len(ep) else 0,
            "note": "evaluated independently of holdings; entries happen only inside the panic window",
        },
        "red_no_panic": red_no_panic(grid),
        "buy_the_dip_only_control": {
            "stats": mode_stats(base_trades),
            "check": control_check(baseline, routed_btd, grid),
        },
    }
    out_dir = data_dir / "reports" / "routed" / report["run_id"]
    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out_dir


def _stat_rows(stats: Mapping[str, dict]) -> list[list]:
    return [
        [m, s["entered"], s["closed"], s["open"], _fmt(s["win_rate"]), _fmt(s["r"]["mean"]),
         _fmt(s["r"]["median"]), _fmt(s["r"]["winsorized_mean"]), _fmt(s["deployed_return"]["mean"], 4),
         _fmt(s["deployed_return"]["median"], 4), _fmt(s["hold_sessions"]["median"], 1)]
        for m, s in stats.items()
    ]  # fmt: skip


def render_markdown(r: dict) -> str:
    head = ["mode", "entered", "closed", "open", "win rate", "R mean", "R median",
            "R winsorized", "deployed ret mean", "deployed ret median", "hold median (sessions)"]  # fmt: skip
    rn, rt, ctl = r["red_no_panic"], r["buy_the_dip_routing"], r["buy_the_dip_only_control"]
    rj = r["buy_the_dip_rejected_stats"]
    rj = r["buy_the_dip_rejected_stats"]
    lines = [f"# routed / universe {r['universe']}", ""]
    if r["data_warning"]:
        lines += [f"**DATA WARNING: {r['data_warning']}**", ""]
    if r["ab_caveat"]:
        lines += [
            "**A/B caveat: the panic_reentry leg is fully blocked for lack of earnings data. "
            "Rejected buy_the_dip signals have no replacement, so the before/after buy_the_dip "
            "difference only describes the rejected sample and does not represent the routing effect.**",
            "",
        ]
    lines += [
        f"- run_id: {r['run_id']}",
        f"- snapshot_run_id: {r['snapshot_run_id']}",
        f"- replay start {r['replay_start']} (fixed), reported from {r['report_start']} to {r['end']}",
        f"- rearm_cooldown {r['rearm_cooldown']}, batch_pcts {r['batch_pcts']}",
        f"- basis: {r['return_basis']}",
        "",
        "## By mode",
        "",
        *_table(head, _stat_rows({**r["by_mode"], "all": {**r["combined"], "r": {"mean": None, "median": None, "winsorized_mean": None}}})),
        "## Signals per year (entered, by mode)",
        "",
        *_table(["year", DIP, "panic_reentry", "total"],
                [[y, v[DIP], v[PANIC], v["total"]] for y, v in r["signals_per_year"].items()]),
        "## buy_the_dip routing",
        "",
        *_table(list(rt), [list(rt.values())]),
        "- rejected_red_no_panic is 0 by construction: the buy_the_dip rule itself excludes RED.",
        "",
        "Rejected buy_the_dip signals (closed, standalone dedup): "
        f"n {rj['n']}, R mean {_fmt(rj['r_mean'])}, median {_fmt(rj['r_median'])}, "
        f"win rate {_fmt(rj['win_rate'])}, se {_fmt(rj['r_se'])}",
        "",
        "## RED and no panic (route = none): forward return",
        "",
        f"- symbol-days: {rn['symbol_days']} of {rn['valid_symbol_days']} ({_fmt(rn['share'], 4)}); "
        f"sessions: {rn['sessions']} of {rn['sessions_total']}",
        "- forward return = close(t+1)/close(t) - 1 for a label set at the close of t "
        "(t+1 must be the adjacent session). Descriptive only, not a verdict on waiting.",
        "- same-day return is synchronous with the label and does not represent the cost of waiting.",
        "- clustered = average across symbols per date first, then across dates; se = std / sqrt(dates).",
        f"- route day counts: {json.dumps(rn['route_day_counts'])}",
        "",
        *_table(["route", "symbol-days", "fwd n", "fwd mean", "fwd up share", "clustered dates",
                 "clustered mean", "clustered se", "same-day mean (sync)"],
                [[k, v["symbol_days"], v["fwd_n"], _fmt(v["fwd_mean"], 5), _fmt(v["fwd_up_share"]),
                  v["clustered_dates"], _fmt(v["clustered_mean"], 5), _fmt(v["clustered_se"], 5),
                  _fmt(v["same_day_mean"], 5)] for k, v in rn["forward_by_route"].items()]),
        *_table(["year", "days", "share"], [[y, v["days"], _fmt(v["share"], 4)] for y, v in rn["by_year"].items()]),
        *_table(["symbol", "none days", "share", "fwd mean", "same-day mean (sync)"],
                [[s, v["days"], _fmt(v["share"], 4), _fmt(v["fwd_mean"], 5), _fmt(v["same_day_mean"], 5)]
                 for s, v in rn["by_symbol"].items()]),
        "## buy_the_dip only control",
        "",
        *_table(head, _stat_rows({"baseline (all days)": ctl["stats"]})),
        "```",
        json.dumps(ctl["check"], indent=2),
        "```",
        "",
    ]  # fmt: skip
    return "\n".join(lines)
