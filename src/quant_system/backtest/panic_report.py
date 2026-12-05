# ruff: noqa: E501
"""Phase 5.4 panic re-entry backtest report (checkpoint 5 numbers).

Every signal episode is evaluated independently per traded symbol (`replay_panic`). Returns are
fractions of the whole position slot (undeployed weight earns nothing), so they are comparable
with a fully invested buy-and-hold or a 252-session VIX hold. Open (unfinished) trades are listed
but excluded from every statistic.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.signal_outcomes import buy_fill, sell_fill, session_positions
from quant_system.backtest.signal_report import _fmt, _num, _table, r_stats
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.events import EarningsEvent, earnings_blackout
from quant_system.strategy.config import PanicReentryConfig
from quant_system.strategy.panic_reentry import PanicResult, replay_panic

VIX_HOLD_SESSIONS = 252
FLASH_CRASH = ("SOXX", date(2010, 5, 6))  # close 4.42 against a bad low of 2.177
# Alert-date windows (inclusive) for the checkpoint-5 periods; month periods are padded by a month.
PERIODS = {
    "2011-08": (date(2011, 7, 1), date(2011, 9, 30)),
    "2015-08": (date(2015, 7, 1), date(2015, 9, 30)),
    "2018Q4": (date(2018, 10, 1), date(2018, 12, 31)),
    "2020-03": (date(2020, 2, 15), date(2020, 4, 30)),
    "2022": (date(2022, 1, 1), date(2022, 12, 31)),
    "2024-08": (date(2024, 7, 15), date(2024, 9, 15)),
    "2025-04": (date(2025, 3, 15), date(2025, 5, 15)),
    "2026-11": (date(2026, 10, 15), date(2026, 12, 31)),
}
NO_EARNINGS_WARNING = (
    "no earnings data: all stock triggers blocked as earnings_unknown "
    "(missing data, not earnings windows)"
)
_clock = NyseSessionClock()


def _clean(frame: pd.DataFrame) -> list[dict]:
    return json.loads(frame.to_json(orient="records", date_format="iso"))


# ---- trade table and statistics ---------------------------------------------------------------


def trade_table(
    result: PanicResult,
    earnings: Mapping[str, Sequence[EarningsEvent]],
) -> pd.DataFrame:
    """One row per (symbol, alert_date): entered or not, with veto counts from the daily log."""
    daily = result.daily_state
    if daily.empty:
        return pd.DataFrame()
    key = ["symbol", "alert_date"]
    grp = daily.groupby(key)
    rows = grp.agg(
        signal_symbol=("signal_symbol", "first"),
        n_earnings_veto=("decision", lambda s: int((s == "earnings").sum())),
        n_chased_veto=("decision", lambda s: int((s == "chased").sum())),
        n_accepted=("decision", lambda s: int((s == "accepted").sum())),
    ).reset_index()
    status: dict[tuple, Counter] = {}
    for r in daily[daily["decision"] == "earnings"].itertuples():
        nxt = _clock.next_session(r.session_date)
        gate = earnings_blackout(
            r.symbol, nxt, _clock.available_at_utc(r.session_date),
            events=earnings.get(r.symbol, ()),
        )  # fmt: skip
        status.setdefault((r.symbol, r.alert_date), Counter())[gate.status.value] += 1
    rows["earnings_status"] = [
        dict(status.get((s, a), {})) for s, a in zip(rows["symbol"], rows["alert_date"], strict=True)
    ]
    sig = result.signal_episodes
    rows = rows.merge(
        sig[["signal_symbol", "alert_date", "armed_date", "end_date", "end_reason"]],
        on=["signal_symbol", "alert_date"], how="left",
    )  # fmt: skip
    ep = result.episodes
    keep = [
        "symbol", "alert_date", "B_sym", "B_sym_date", "status", "fill_session", "exit_session", "exit_reason",
        "return_pct", "r_multiple", "mtm_return", "weight", "risk",
        *(f"batch{b}_{k}" for b in (1, 2, 3) for k in ("fill_session", "price", "trigger")),
    ]  # fmt: skip
    out = rows.merge(ep.reindex(columns=keep), on=key, how="left")
    out["status"] = out["status"].fillna("no_entry")
    return out.sort_values(["alert_date", "symbol"], kind="stable").reset_index(drop=True)


def _stats(done: pd.DataFrame) -> dict:
    r = done["r_multiple"].dropna()
    ret = done["return_pct"].dropna()
    return {
        "n": len(done),
        "win_rate": _num((ret > 0).mean()) if len(ret) else None,
        "r": r_stats(r),
        "worst_r": _num(r.min()) if len(r) else None,
        "sum_r": _num(r.sum()) if len(r) else 0.0,
        "mean_return": _num(ret.mean()) if len(ret) else None,
        "median_return": _num(ret.median()) if len(ret) else None,
        "exit_reason_share": {
            k: _num(v) for k, v in done["exit_reason"].value_counts(normalize=True).items()
        },
    }


def _cluster(df: pd.DataFrame, key: str, col: str) -> dict:
    """Average `col` within each `key` value first, then across keys (one vote per cluster)."""
    x = df.assign(_v=pd.to_numeric(df[col], errors="coerce")).dropna(subset=["_v"])
    c = x.groupby(key)["_v"].mean()
    if c.empty:
        return {"n": 0, "mean": None, "median": None, "win_rate": None}
    return {"n": len(c), "mean": _num(c.mean()), "median": _num(c.median()),
            "win_rate": _num((c > 0).mean())}  # fmt: skip


def _trade_extras(done: pd.DataFrame, year: pd.Series, n_symbols: int) -> dict:
    """Deployed-capital returns, holding times, ALERT clusters, symbol and year concentration."""
    if done.empty:
        return {}
    w = pd.to_numeric(done["weight"], errors="coerce")
    deployed = (done["return_pct"] / w.where(w > 0)).dropna()
    pos = lambda col: session_positions(pd.DatetimeIndex(pd.to_datetime(done[col])))  # noqa: E731
    hold = pd.Series(pos("exit_session") - pos("fill_session"))
    wait = pd.Series(pos("fill_session") - pos("alert_date"))
    r = done["r_multiple"]
    per_sym = done.groupby("symbol")["r_multiple"].mean()
    year_sum = r.groupby(year).sum().sort_values(ascending=False)
    top = [int(y) for y in year_sum.index[:3]]
    rest = r[~year.isin(top)].dropna()
    total = r.sum()
    y22 = done.loc[year == 2022]
    clu = _cluster(done, "alert_date", "r_multiple")
    return {
        "deployed_return": {"mean": _num(deployed.mean()), "median": _num(deployed.median())},
        "hold_sessions": {"mean": _num(hold.mean()), "median": _num(hold.median())},
        "alert_to_first_fill_sessions_median": _num(wait.median()),
        "alert_day_clusters": {"n": clu["n"], "mean_r": clu["mean"], "median_r": clu["median"]},
        "mean_r_per_symbol": _num(per_sym.mean()),
        "top3_years": top,
        "top3_years_share_of_sum_r": _num(year_sum.iloc[:3].sum() / total) if total else None,
        "mean_r_ex_top3_years": _num(rest.mean()) if len(rest) else None,
        "year_2022_sum_r_per_symbol": _num(y22["r_multiple"].sum() / max(n_symbols, 1)),
        "year_2022_mean_r_per_alert_day": (
            _num(y22["r_multiple"].sum() / y22["alert_date"].nunique()) if len(y22) else None
        ),
    }


def summarize_trades(trades: pd.DataFrame, sector_of: Mapping[str, str]) -> dict:
    if trades.empty:
        entered = done = trades
    else:
        entered = trades[trades["status"] != "no_entry"]
        done = trades[trades["status"] == "closed"]
    year = pd.to_datetime(done["alert_date"]).dt.year if len(done) else pd.Series(dtype=int)
    sector = done["symbol"].map(sector_of) if len(done) else pd.Series(dtype=object)
    by = lambda col: {  # noqa: E731
        str(k): _stats(done[col == k]) for k in sorted(col.dropna().unique(), key=str)
    }
    return {
        "episodes": len(trades),
        "entered": len(entered),
        "open": int((trades["status"] == "open").sum()) if len(trades) else 0,
        **_stats(done),
        **_trade_extras(done, year, len(sector_of)),
        "by_symbol": by(done["symbol"]) if len(done) else {},
        "by_sector": by(sector) if len(done) else {},
        "by_year": by(year) if len(done) else {},
        "year_2022_sum_r": _num(done.loc[year == 2022, "r_multiple"].sum()) if len(done) else 0.0,
        "year_2022_by_symbol": {
            str(k): {"n": int(v["n"]), "sum_r": _num(v["sum"]), "mean_r": _num(v["mean"])}
            for k, v in done[year == 2022].groupby("symbol")["r_multiple"].agg(["count", "sum", "mean"]).rename(columns={"count": "n"}).iterrows()
        } if len(done) else {},
        "worst_trade": (lambda w: {"symbol": w["symbol"], "alert_date": str(w["alert_date"])[:10], "r_multiple": _num(w["r_multiple"]), "exit_reason": w["exit_reason"]})(done.loc[done["r_multiple"].idxmin()]) if len(done) and done["r_multiple"].notna().any() else None,
    }


def common_entries(a: pd.DataFrame, b: pd.DataFrame) -> dict:
    """Closed trades present in both variants (same symbol and ALERT day), compared on each side."""
    if a.empty or b.empty:
        return {"n": 0}
    key = ["symbol", "alert_date"]
    cols = [*key, "r_multiple", "return_pct"]
    m = a[a["status"] == "closed"][cols].merge(
        b[b["status"] == "closed"][cols], on=key, suffixes=("_a", "_b")
    )
    f = lambda c: {"mean_r": _num(m[f"r_multiple_{c}"].mean()),  # noqa: E731
                   "mean_return": _num(m[f"return_pct_{c}"].mean())}  # fmt: skip
    return {"n": len(m), "this_run": f("a"), "batch_100_0_0": f("b")} if len(m) else {"n": 0}


# ---- panic B alone, earnings blocks, data notes ----------------------------------------------


def panic_b_alone(result: PanicResult, vix: pd.Series, vix_th: float) -> dict:
    """Signal-layer ALERTs where condition A (VIX) did not hold, so only the drawdown rule B did."""
    eps = result.signal_episodes
    if eps.empty:
        return {"alerts": 0, "b_alone": 0, "a_true": 0, "vix_missing": 0}
    v = vix.reindex(pd.to_datetime(eps["alert_date"])).to_numpy(float)
    missing = int(np.isnan(v).sum())
    a_true = int((v > vix_th).sum())  # a missing VIX is conservatively not condition A
    return {
        "alerts": len(eps), "b_alone": len(eps) - a_true, "a_true": a_true, "vix_missing": missing,
    }


def earnings_blocks(trades: pd.DataFrame) -> dict:
    """Trigger days vetoed by the earnings gate (UNKNOWN or BLOCKED) and the episodes they hit."""
    if trades.empty:
        return {"trigger_days": 0, "episodes": 0, "episodes_never_entered": 0, "by_status": {},
                "missing_earnings_data": 0, "earnings_window": 0}  # fmt: skip
    by_status: Counter = Counter()
    for d in trades["earnings_status"]:
        by_status.update(d)
    hit = trades["n_earnings_veto"] > 0
    return {
        "trigger_days": int(trades["n_earnings_veto"].sum()),
        "episodes": int(hit.sum()),
        "episodes_never_entered": int((hit & (trades["status"] == "no_entry")).sum()),
        "by_status": dict(by_status),
        "missing_earnings_data": by_status["earnings_unknown"],  # no usable earnings history
        "earnings_window": by_status["blocked"],  # a real earnings window
    }


def flash_crash_rows(trades: pd.DataFrame, result: PanicResult) -> list[dict]:
    """Episodes of SOXX (as traded symbol or signal ETF) that were live on the mispriced day."""
    sym, day = FLASH_CRASH
    ts = pd.Timestamp(day)
    out = []
    for r in trades.itertuples() if len(trades) else ():
        if sym not in (r.symbol, r.signal_symbol):
            continue
        last = pd.to_datetime(r.exit_session if pd.notna(r.exit_session) else r.end_date)
        if pd.Timestamp(r.alert_date) <= ts and (pd.isna(last) or ts <= last):
            out.append(
                {"symbol": r.symbol, "alert_date": r.alert_date, "status": r.status,
                 "B_sym_date": r.B_sym_date, "return_pct": _num(r.return_pct),
                 "r_multiple": _num(r.r_multiple)}
            )  # fmt: skip
    return out


# ---- comparisons ------------------------------------------------------------------------------


def _valid(features: pd.DataFrame) -> pd.Series:
    valid = price_quality_mask(features)
    if "critical_prices_available" in features:
        valid &= features["critical_prices_available"].fillna(False).astype(bool)
    return valid


def _net(entry: float, exit_: float, comm: float) -> float:
    return exit_ / entry - 1 - comm * exit_ / entry - comm


def buy_and_hold(features, valid, symbols, start, end, slip, comm) -> dict:
    out = {}
    for s in symbols:
        g = features[(features["symbol"] == s) & valid]
        g = g[(g["session_date_ny"] >= pd.Timestamp(start)) & (g["session_date_ny"] <= pd.Timestamp(end))]
        g = g.sort_values("session_date_ny")
        if len(g) < 2:
            continue
        out[s] = {
            "from": g["session_date_ny"].iloc[0].date(), "to": g["session_date_ny"].iloc[-1].date(),
            "return": _net(buy_fill(g["open"].iloc[0], slip), sell_fill(g["close"].iloc[-1], slip), comm),
        }  # fmt: skip
    return out


VIX_NEW_TRIGGER_LOOKBACK = 20


def vix_hold_trades(
    features, valid, symbols, start, end, vix_th, slip, comm, hold=VIX_HOLD_SESSIONS,
    mode="no_overlap",
) -> pd.DataFrame:
    """Signal on day t, buy the next session's open, sell the open `hold` sessions later.

    mode: `no_overlap` = VIX close > threshold, signals before the exit are ignored;
    `overlap` = every new VIX > threshold day (none in the previous 20 sessions), holds may
    overlap; `unconditional` = every valid day, holds overlap. A missing or bad exit bar sells
    at the next valid bar (`exit_delayed`); only holds whose data ends first are open and are
    excluded from statistics."""
    vix_rows = features[(features["symbol"] == "^VIX") & valid]
    vix = vix_rows.set_index("session_date_ny")["close"]
    rows = []
    for s in symbols:
        g = features[features["symbol"] == s].sort_values("session_date_ny")
        dates = pd.DatetimeIndex(g["session_date_ny"])
        cal, ok = session_positions(dates), valid.loc[g.index].to_numpy(bool)
        o, c = g["open"].to_numpy(float), g["close"].to_numpy(float)
        v = vix.reindex(dates).to_numpy(float)
        hot = v > vix_th  # NaN compares False
        i = int(dates.searchsorted(pd.Timestamp(start)))
        n = len(g)
        busy_until = -1
        for t in range(i, n - 1):
            if t < busy_until or not ok[t]:
                continue
            if mode != "unconditional":
                if not hot[t]:
                    continue
                if mode == "overlap" and hot[max(0, t - VIX_NEW_TRIGGER_LOOKBACK) : t].any():
                    continue
            e = t + 1
            if not ok[e] or cal[e] - cal[t] != 1 or dates[t] > pd.Timestamp(end):
                continue
            x = int(np.searchsorted(cal, cal[e] + hold))
            exact = x < n and cal[x] == cal[e] + hold and ok[x]
            while x < n and not ok[x]:
                x += 1
            done = x < n
            if mode == "no_overlap":
                busy_until = x if done else n
            exit_price = sell_fill(o[x] if done else c[-1], slip)
            entry = buy_fill(o[e], slip)
            rows.append(
                {"symbol": s, "signal_date": dates[t].date(), "entry_date": dates[e].date(),
                 "exit_date": dates[x].date() if done else None, "open": not done,
                 "exit_delayed": bool(done and not exact),
                 "return": _net(entry, exit_price, comm)}
            )  # fmt: skip
    return pd.DataFrame(
        rows, columns=["symbol", "signal_date", "entry_date", "exit_date", "open",
                       "exit_delayed", "return"],
    )  # fmt: skip


def _ret_stats(x: pd.Series) -> dict:
    x = pd.to_numeric(x, errors="coerce").dropna()
    if x.empty:
        return {"n": 0, "mean": None, "median": None, "win_rate": None, "worst": None}
    return {"n": len(x), "mean": _num(x.mean()), "median": _num(x.median()),
            "win_rate": _num((x > 0).mean()), "worst": _num(x.min())}  # fmt: skip


def hold_comparison(h: pd.DataFrame, rule: str, *, with_trades: bool = True) -> dict:
    """Stats of the finished holds, per-signal-day clusters and the open / delayed-exit counts."""
    done = h[~h["open"]] if len(h) else h
    cl = _cluster(done, "signal_date", "return")
    return {
        "rule": rule,
        "open_trades": int(h["open"].sum()) if len(h) else 0,
        "exit_delayed_trades": int(h["exit_delayed"].sum()) if len(h) else 0,
        "stats": _ret_stats(done["return"]) if len(h) else _ret_stats(pd.Series(dtype=float)),
        "signal_day_clusters": {
            "signal_days": cl["n"], "mean": cl["mean"], "median": cl["median"],
            "win_rate": cl["win_rate"],
        },
        "by_symbol": {s: _ret_stats(g["return"]) for s, g in done.groupby("symbol")} if len(done) else {},
        **({"trades": _clean(h) if len(h) else []} if with_trades else {}),
    }


# ---- periods ----------------------------------------------------------------------------------


def period_summaries(trades: pd.DataFrame, result: PanicResult) -> dict:
    out = {}
    sig = result.signal_episodes
    for name, (lo, hi) in PERIODS.items():
        s = sig[(sig["alert_date"] >= lo) & (sig["alert_date"] <= hi)] if len(sig) else sig
        t = trades[(trades["alert_date"] >= lo) & (trades["alert_date"] <= hi)] if len(trades) else trades
        done = t[t["status"] == "closed"] if len(t) else t
        entered = t[t["status"] != "no_entry"] if len(t) else t
        out[name] = {
            "alert_window": [lo.isoformat(), hi.isoformat()],
            "signal_episodes": _clean(s[["signal_symbol", "alert_date", "armed_date", "end_date", "end_reason"]]) if len(s) else [],
            "trade_episodes": len(t),
            "entered": len(entered),
            "closed": len(done),
            "earnings_vetoed_trigger_days": int(t["n_earnings_veto"].sum()) if len(t) else 0,
            **({k: v for k, v in _stats(done).items() if k != "by"} if len(done) else {"n": 0, "sum_r": 0.0}),
        }  # fmt: skip
    return out


# ---- clusters, split, comparison with an older run ------------------------------------------

DEV_END = date(2020, 12, 31)


def panic_segments(sig: pd.DataFrame, done: pd.DataFrame, entry_window: int) -> list[dict]:
    """Consecutive-panic segments: ALERT days (any signal ETF) at most `entry_window` sessions apart."""
    if sig.empty:
        return []
    days = pd.DatetimeIndex(sorted(set(pd.to_datetime(sig["alert_date"]))))
    pos = session_positions(days)
    cut = np.flatnonzero(np.diff(pos) > entry_window) + 1
    out = []
    for part in np.split(np.arange(len(days)), cut):
        lo, hi = days[part[0]], days[part[-1]]
        t = done[(pd.to_datetime(done["alert_date"]) >= lo) & (pd.to_datetime(done["alert_date"]) <= hi)] if len(done) else done
        r = t["r_multiple"].dropna() if len(t) else pd.Series(dtype=float)
        out.append({"first_alert": lo.date().isoformat(), "last_alert": hi.date().isoformat(),
                    "alert_days": len(part), "rounds": len(r),
                    "sum_r": _num(r.sum()), "mean_r": _num(r.mean()) if len(r) else None})  # fmt: skip
    return out


def dev_split(done: pd.DataFrame) -> dict:
    d = pd.to_datetime(done["alert_date"]) if len(done) else pd.Series(dtype="datetime64[ns]")
    cut = pd.Timestamp(DEV_END)
    return {"dev_alert_le_2020_12_31": _stats(done[d <= cut]), "after_2020": _stats(done[d > cut])}


def _rstats_list(x: pd.Series) -> dict:
    x = pd.to_numeric(x, errors="coerce").dropna()
    if x.empty:
        return {"n": 0, "mean": None, "median": None, "min": None, "max": None, "quantiles": {}}
    q = x.quantile([0.1, 0.25, 0.5, 0.75, 0.9])
    return {"n": len(x), "mean": _num(x.mean()), "median": _num(x.median()), "min": _num(x.min()),
            "max": _num(x.max()), "quantiles": {f"{k:g}": _num(v) for k, v in q.items()},
            "share_negative": _num((x < 0).mean())}  # fmt: skip


COMPARABLE_FIELDS = ("snapshot_run_id", "universe", "batch_pcts", "start", "end", "symbols")


def check_comparable(new: dict, old: dict) -> None:
    missing = [k for k in COMPARABLE_FIELDS if k not in old]
    if missing:
        raise ValueError(f"old report lacks fields needed for a comparison: {missing}")
    diff = [f"{k}: old {old[k]!r} != new {new[k]!r}" for k in COMPARABLE_FIELDS if old[k] != new[k]]
    if diff:
        raise ValueError("reports are not comparable: " + "; ".join(diff))


def _segment_rows(added, removed, new, old, gap: int) -> list[dict]:
    """New/old R per consecutive-panic segment built from every ALERT day of both runs."""
    alerts = sorted({a for a in (*(k[1] for k in new), *(k[1] for k in old))})
    if not alerts:
        return []
    sig = pd.DataFrame({"alert_date": pd.to_datetime(alerts).date})
    rng = [(g["first_alert"], g["last_alert"]) for g in panic_segments(sig, pd.DataFrame(), gap)]

    def agg(rows, lo, hi, field):
        v = [r[field] for r in rows if lo <= r["alert_date"] <= hi and r[field] is not None]
        return {"n": len(v), "sum_r": _num(sum(v))}

    def agg_t(d, lo, hi):
        v = [t["r_multiple"] for k, t in d.items() if lo <= k[1] <= hi and t["r_multiple"] is not None]
        return {"n": len(v), "sum_r": _num(sum(v))}

    return [{"first_alert": lo, "last_alert": hi, "new": agg_t(new, lo, hi), "old": agg_t(old, lo, hi),
             "added": agg(added, lo, hi, "r_new"), "removed": agg(removed, lo, hi, "r_old")}
            for lo, hi in rng]  # fmt: skip


def compare_runs(new_trades: Sequence[dict], old_trades: Sequence[dict], gap: int = 60) -> dict:
    """Closed trades keyed by (symbol, ALERT day): added, removed and changed rounds."""
    key = lambda t: (t["symbol"], str(t["alert_date"])[:10])  # noqa: E731
    new = {key(t): t for t in new_trades if t["status"] == "closed"}
    old = {key(t): t for t in old_trades if t["status"] == "closed"}
    row = lambda k, n, o: {  # noqa: E731
        "symbol": k[0], "alert_date": k[1],
        "r_new": _num(n["r_multiple"]) if n else None, "r_old": _num(o["r_multiple"]) if o else None,
        "exit_new": n.get("exit_reason") if n else None, "exit_old": o.get("exit_reason") if o else None,
    }  # fmt: skip
    added = [row(k, new[k], None) for k in sorted(new.keys() - old.keys(), key=lambda k: (k[1], k[0]))]
    removed = [row(k, None, old[k]) for k in sorted(old.keys() - new.keys(), key=lambda k: (k[1], k[0]))]
    changed = [
        row(k, new[k], old[k]) for k in sorted(new.keys() & old.keys(), key=lambda k: (k[1], k[0]))
        if abs((new[k]["r_multiple"] or 0) - (old[k]["r_multiple"] or 0)) > 1e-9
        or new[k].get("exit_reason") != old[k].get("exit_reason")
    ]  # fmt: skip
    inside = lambda rows, lo, hi: [r for r in rows if lo.isoformat() <= r["alert_date"] <= hi.isoformat()]  # noqa: E731
    focus = {n: {k: inside(v, *PERIODS[n]) for k, v in (("added", added), ("removed", removed), ("changed", changed))} for n in ("2020-03", "2022")}  # fmt: skip
    add_r = pd.Series([r["r_new"] for r in added], dtype=float)
    add_dev = pd.Series([r["r_new"] for r in added if r["alert_date"] <= DEV_END.isoformat()], dtype=float)
    worst = lambda d: min((t["r_multiple"] for t in d.values() if t["r_multiple"] is not None), default=None)  # noqa: E731
    worst_new, worst_old = worst(new), worst(old)
    added_dev_mean = _num(add_dev.mean()) if len(add_dev) else None
    rem_r = pd.Series([r["r_old"] for r in removed], dtype=float)
    added_sum, removed_sum = _num(add_r.sum()), _num(rem_r.sum())
    net_sum = _num(add_r.sum() - rem_r.sum())
    reasons = []
    if net_sum is not None and net_sum <= 0:
        reasons.append(f"net R sum (added - removed) is {net_sum:.3f} <= 0")
    if added_dev_mean is not None and added_dev_mean <= 0:
        reasons.append(f"mean R of added rounds in the development period (alert <= {DEV_END}) is {added_dev_mean:.3f} <= 0")
    if worst_new is not None and worst_old is not None and worst_new < worst_old - 1e-12:
        reasons.append(f"worst single trade is worse than the old run ({worst_new:.3f}R vs {worst_old:.3f}R)")
    return {
        "n_new": len(new), "n_old": len(old),
        "added": added, "removed": removed, "changed": changed, "focus": focus,
        "added_r": _rstats_list(add_r), "removed_r": _rstats_list(rem_r),
        "added_sum_r": added_sum, "removed_sum_r": removed_sum, "net_sum_r": net_sum,
        "segments": _segment_rows(added, removed, new, old, gap), "added_dev_r": _rstats_list(add_dev),
        "added_dev_mean_r": added_dev_mean, "worst_r_new": _num(worst_new), "worst_r_old": _num(worst_old),
        "warnings": reasons,
    }  # fmt: skip


# ---- driver -----------------------------------------------------------------------------------


def _old_headline(s: dict) -> dict:
    keys = ("n", "sum_r", "worst_r", "year_2022_sum_r", "year_2022_by_symbol", "worst_trade", "alert_day_clusters")
    return {"mean_r": s["r"]["mean"], "median_r": s["r"]["median"], **{k: s.get(k) for k in keys}}


def _variant(features, cfg, args: dict, sector_of) -> tuple[PanicResult, pd.DataFrame, dict]:
    result = replay_panic(features, cfg, **args)
    trades = trade_table(result, args.get("earnings") or {})
    return result, trades, summarize_trades(trades, sector_of)


def run_panic_report(
    *,
    overrides: Mapping[str, object] | None = None,
    universe: str,
    snapshot_run_id: str,
    features: pd.DataFrame,
    cfg: PanicReentryConfig,
    cfg_path: Path,
    symbols: Sequence[str],
    signal_map: Mapping[str, str],
    sector_of: Mapping[str, str],
    earnings: Mapping[str, Sequence[EarningsEvent]],
    data_dir: Path,
    start: date,
    end: date,
    etf_symbols: Collection[str] = (),
    compare_to: Path | None = None,
    run_id: str | None = None,
    progress: Callable[[str], None] = lambda message: None,
) -> tuple[dict, Path]:
    args = dict(
        symbols=tuple(symbols), signal_map=dict(signal_map), start=start, end=end,
        earnings=dict(earnings), etf_symbols=tuple(etf_symbols),
    )  # fmt: skip
    progress(f"panic_reentry {universe}: {len(symbols)} symbols, batch_pcts={cfg.batch_pcts}")
    result, trades, summary = _variant(features, cfg, args, sector_of)
    progress("comparison 3: batch_pcts 1/0/0")
    cfg100 = cfg.model_copy(update={"batch_pcts": (1.0, 0.0, 0.0)})
    _, trades100, summary100 = _variant(features, cfg100, args, sector_of)
    valid = _valid(features)
    slip, comm = cfg.slippage_bps / 1e4, cfg.commission_bps / 1e4
    vix_close = features[(features["symbol"] == "^VIX") & valid].set_index("session_date_ny")["close"]
    bh = buy_and_hold(features, valid, symbols, start, end, slip, comm)
    hold_args = (features, valid, symbols, start, end, cfg.vix_th, slip, comm)
    vh = vix_hold_trades(*hold_args)
    vh_ov = vix_hold_trades(*hold_args, mode="overlap")
    vh_all = vix_hold_trades(*hold_args, mode="unconditional")
    no_earnings = universe != "etf" and not any(len(e) for e in earnings.values())
    sig_rows = result.signal_episodes
    cfg_json = cfg.model_dump_json()
    report = {
        "run_id": run_id or f"{universe}-{'cd' + ('none' if cfg.rearm_cooldown is None else str(cfg.rearm_cooldown)) + '-'}{'_'.join(f'{p:g}' for p in cfg.batch_pcts)}-{datetime.now(UTC):%Y%m%dT%H%M%S}",
        "universe": universe,
        "snapshot_run_id": snapshot_run_id,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "batch_pcts": list(cfg.batch_pcts),
        "config_hash": hashlib.sha256(cfg_json.encode()).hexdigest(),
        "config_file_sha256": hashlib.sha256(cfg_path.read_bytes()).hexdigest(),
        "symbols": list(symbols),
        "signal_map": dict(signal_map),
        "data_warning": NO_EARNINGS_WARNING if no_earnings else None,
        "earnings_events_loaded": {s: len(e) for s, e in earnings.items() if len(e)},
        "return_basis": "fraction of the whole position slot; open trades excluded",
        "signal_episodes": _clean(sig_rows) if len(sig_rows) else [],
        "trades": _clean(trades) if len(trades) else [],
        "summary": summary,
        "panic_b_alone": {
            **panic_b_alone(result, vix_close, cfg.vix_th),
            "note": "lower bound: when A and B both hold the ALERT is counted as A",
        },
        "earnings_blocked": earnings_blocks(trades),
        "comparisons": {
            "buy_and_hold": {
                "per_symbol": {s: {k: (v.isoformat() if isinstance(v, date) else _num(v)) for k, v in d.items()} for s, d in bh.items()},
                "stats": _ret_stats(pd.Series([d["return"] for d in bh.values()], dtype=float)),
            },
            "vix_gt_threshold_hold_252": hold_comparison(
                vh, f"VIX close > {cfg.vix_th}: buy next open, sell open {VIX_HOLD_SESSIONS} sessions later; overlapping signals ignored"),
            "vix_gt_threshold_hold_252_overlap": hold_comparison(
                vh_ov, f"every new VIX close > {cfg.vix_th} day (none in the previous {VIX_NEW_TRIGGER_LOOKBACK} sessions): buy next open, sell open {VIX_HOLD_SESSIONS} sessions later; holds may overlap"),
            "unconditional_hold_252": hold_comparison(
                vh_all, f"every session: buy next open, sell open {VIX_HOLD_SESSIONS} sessions later; holds overlap", with_trades=False),
            "batch_100_0_0": summary100,
            "batch_100_0_0_note": "batch 2 never triggers, so stall force-exits at 20 sessions and the entry set differs from the staged version; common_entries compares only episodes closed in both",
            "common_entries": common_entries(trades, trades100),
        },
        "periods": period_summaries(trades, result),
        "rearm_cooldown": cfg.rearm_cooldown,
        "overrides": dict(overrides or {}),
        "panic_segments_gap": cfg.entry_window,
        "panic_segments": panic_segments(
            sig_rows, trades[trades["status"] == "closed"] if len(trades) else trades, cfg.entry_window
        ),
        "dev_split": dev_split(trades[trades["status"] == "closed"] if len(trades) else trades),
        "data_notes": {
            "soxx_2010_05_06_flash_crash": {
                "note": "SOXX 2010-05-06 low is a bad print (close 4.42 vs low 2.177); episodes live that day:",
                "affected": flash_crash_rows(trades, result),
            }
        },
    }  # fmt: skip
    if compare_to is not None:
        old = json.loads((Path(compare_to) / "report.json").read_text(encoding="utf-8"))
        check_comparable(report, old)
        cmp = compare_runs(report["trades"], old["trades"], cfg.entry_window)
        cmp.update(old_run_id=old["run_id"], old_rearm_cooldown=old.get("rearm_cooldown"),
                   old_summary=_old_headline(old["summary"]), new_summary=_old_headline(summary))  # fmt: skip
        report["compare_to"] = cmp
    out_dir = data_dir / "reports" / "panic" / report["run_id"]
    out_dir.mkdir(parents=True, exist_ok=False)
    (out_dir / "report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, default=str) + "\n", encoding="utf-8"
    )
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")
    return report, out_dir


# ---- markdown ---------------------------------------------------------------------------------


def _stat_row(label: str, s: dict) -> list:
    r = s.get("r", {})
    return [label, s.get("n", 0), _fmt(s.get("win_rate")), _fmt(r.get("mean")), _fmt(r.get("median")),
            _fmt(r.get("winsorized_mean")), _fmt(s.get("worst_r")), _fmt(s.get("sum_r"))]  # fmt: skip


STAT_HEADER = ["", "n", "win rate", "mean R", "median R", "trimmed mean R (1/99)", "worst R", "sum R"]


def render_markdown(r: dict) -> str:
    s = r["summary"]
    cmp_ = r.get("compare_to")
    alarm = (
        ["> **REVIEW REQUIRED (no automatic rollback): " + "; ".join(cmp_["warnings"]) + "**", ""]
        if cmp_ and cmp_["warnings"] else []
    )
    lines = [
        f"# panic_reentry / universe {r['universe']} / batch_pcts {r['batch_pcts']}",
        "",
        *alarm,
        f"- rearm_cooldown: {r.get('rearm_cooldown')}",
        f"- run_id: {r['run_id']}",
        f"- snapshot_run_id: {r['snapshot_run_id']}",
        f"- range: {r['start']} .. {r['end']}",
        f"- config hash (model_dump sha256): {r['config_hash']}",
        f"- config file sha256: {r['config_file_sha256']}",
        *([f"- **DATA WARNING: {r['data_warning']}**"] if r.get("data_warning") else []),
        f"- return basis: {r['return_basis']}",
        f"- earnings events loaded: {json.dumps(r['earnings_events_loaded'])}",
        "",
        "## Summary",
        "",
        f"- episodes (symbol x alert): {s['episodes']}, entered: {s['entered']}, open: {s['open']}",
        "",
        *_table(STAT_HEADER, [_stat_row("all closed", s)]),
        f"- exit reasons: {json.dumps(s['exit_reason_share'])}",
        f"- 2022 sum R: {_fmt(s['year_2022_sum_r'])}; per symbol: {_fmt(s.get('year_2022_sum_r_per_symbol'))}; per ALERT day: {_fmt(s.get('year_2022_mean_r_per_alert_day'))}",
        "- note: checkpoint 5's criterion '2022 sum R >= -3' was designed for a single symbol; a sum over several symbols is not comparable with it (use the per-symbol figure).",
        f"- return on deployed capital (return / filled weight) mean / median: {_fmt(s.get('deployed_return', {}).get('mean'), 4)} / {_fmt(s.get('deployed_return', {}).get('median'), 4)}",
        f"- holding sessions (first fill to exit) mean / median: {_fmt(s.get('hold_sessions', {}).get('mean'), 1)} / {_fmt(s.get('hold_sessions', {}).get('median'), 1)}; median sessions ALERT to first fill: {_fmt(s.get('alert_to_first_fill_sessions_median'), 1)}",
        f"- ALERT-day clusters: n {s.get('alert_day_clusters', {}).get('n', 0)}, mean R {_fmt(s.get('alert_day_clusters', {}).get('mean_r'))}, median R {_fmt(s.get('alert_day_clusters', {}).get('median_r'))}",
        f"- mean R per symbol (equal weight over traded symbols): {_fmt(s.get('mean_r_per_symbol'))}",
        f"- top 3 years by sum R: {s.get('top3_years')}, share of total sum R {_fmt(s.get('top3_years_share_of_sum_r'))}; mean R without them {_fmt(s.get('mean_r_ex_top3_years'))}",
        f"- mean / median return per closed trade: {_fmt(s['mean_return'], 4)} / {_fmt(s['median_return'], 4)}",
        "",
    ]
    wt = s.get("worst_trade")
    lines += [
        f"- worst single trade: {wt['symbol']} ALERT {wt['alert_date']} {_fmt(wt['r_multiple'], 2)}R ({wt['exit_reason']})" if wt else "- worst single trade: -",
        "",
        "## 2022 by symbol (closed trades by ALERT year)",
        "",
        *_table(["symbol", "n", "sum R", "mean R"], [[k, v["n"], _fmt(v["sum_r"]), _fmt(v["mean_r"])] for k, v in s.get("year_2022_by_symbol", {}).items()]),
        f"## Consecutive-panic segments (ALERT days at most {r.get('panic_segments_gap', 'entry_window')} sessions apart merged): {len(r['panic_segments'])}",
        "",
        *_table(["first ALERT", "last ALERT", "ALERT days", "rounds", "sum R", "mean R"], [[g["first_alert"], g["last_alert"], g["alert_days"], g["rounds"], _fmt(g["sum_r"]), _fmt(g["mean_r"])] for g in r["panic_segments"]]),
        "## Development period (ALERT <= 2020-12-31) vs after",
        "",
        *_table(STAT_HEADER, [_stat_row("development", r["dev_split"]["dev_alert_le_2020_12_31"]), _stat_row("after 2020", r["dev_split"]["after_2020"])]),
    ]  # fmt: skip
    if cmp_:
        ar, ad = cmp_["added_r"], cmp_["added_dev_r"]
        lines += [
            f"## Comparison with old run {cmp_['old_run_id']} (rearm_cooldown {cmp_['old_rearm_cooldown']} -> {r.get('rearm_cooldown')})",
            "",
            f"- closed rounds: old {cmp_['n_old']}, new {cmp_['n_new']}; added {len(cmp_['added'])}, removed {len(cmp_['removed'])}, changed {len(cmp_['changed'])}",
            f"- worst single trade R: old {_fmt(cmp_['worst_r_old'])}, new {_fmt(cmp_['worst_r_new'])}",
            f"- R sum: added {_fmt(cmp_['added_sum_r'])}, removed {_fmt(cmp_['removed_sum_r'])}, net {_fmt(cmp_['net_sum_r'])}",
            f"- removed rounds R: n {cmp_['removed_r']['n']}, mean {_fmt(cmp_['removed_r']['mean'])}, median {_fmt(cmp_['removed_r']['median'])}",
            f"- added rounds R: n {ar['n']}, mean {_fmt(ar['mean'])}, median {_fmt(ar['median'])}, min {_fmt(ar['min'])}, max {_fmt(ar['max'])}, quantiles {json.dumps(ar['quantiles'])}, share negative {_fmt(ar.get('share_negative'))}",
            f"- added rounds in the development period (alert <= {DEV_END}): n {ad['n']}, mean R {_fmt(ad['mean'])}",
            "",
        ]
        lines += [
            "### By consecutive-panic segment (new vs old closed-round R)",
            "",
            *_table(
                ["first ALERT", "last ALERT", "n new", "R new", "n old", "R old", "added n", "added R", "removed n", "removed R"],
                [[g["first_alert"], g["last_alert"], g["new"]["n"], _fmt(g["new"]["sum_r"]), g["old"]["n"], _fmt(g["old"]["sum_r"]), g["added"]["n"], _fmt(g["added"]["sum_r"]), g["removed"]["n"], _fmt(g["removed"]["sum_r"])] for g in cmp_["segments"]],
            ),
            "- note: added rounds inside one segment are not independent samples (same panic, correlated symbols and ALERTs).",
            "",
        ]
        for name, f in cmp_["focus"].items():
            lines += [f"### {name}: round differences", ""]
            rows = [[kind, x["symbol"], x["alert_date"], _fmt(x["r_old"]), x["exit_old"] or "-", _fmt(x["r_new"]), x["exit_new"] or "-"] for kind in ("added", "removed", "changed") for x in f[kind]]
            lines += _table(["kind", "symbol", "ALERT", "R old", "exit old", "R new", "exit new"], rows)
    for title, key in (("symbol", "by_symbol"), ("sector", "by_sector"), ("alert year", "by_year")):
        lines += [f"## By {title}", "", *_table([title, *STAT_HEADER[1:]], [_stat_row(k, v) for k, v in s[key].items()])]
    b, e = r["panic_b_alone"], r["earnings_blocked"]
    lines += [
        "## Panic B alone and earnings blocks",
        "",
        "- panic B alone is a lower bound: when A and B both hold the ALERT is counted as A.",
        f"- signal ALERTs: {b['alerts']}; B alone (VIX condition A not true): {b['b_alone']}; A true: {b['a_true']}; VIX missing: {b['vix_missing']}",
        f"- trigger days vetoed by earnings (UNKNOWN or BLOCKED): {e['trigger_days']}; episodes hit: {e['episodes']}; of which never entered: {e['episodes_never_entered']}; by status: {json.dumps(e['by_status'])}",
        f"- earnings-veto trigger days by cause: missing earnings data (UNKNOWN) {e['missing_earnings_data']}; real earnings window (BLOCKED) {e['earnings_window']}",
        "",
    ]
    c = r["comparisons"]
    bh, vh, c100 = c["buy_and_hold"], c["vix_gt_threshold_hold_252"], c["batch_100_0_0"]
    vo, va, ce = c["vix_gt_threshold_hold_252_overlap"], c["unconditional_hold_252"], c["common_entries"]

    def ret_row(label, d):
        return [label, d["n"], _fmt(d["win_rate"]), _fmt(d["mean"], 4), _fmt(d["median"], 4), _fmt(d["worst"], 4)]

    lines += [
        "## Comparisons (return per trade, same slippage and commission)",
        "",
        *_table(
            ["variant", "n", "win rate", "mean ret", "median ret", "worst ret"],
            [
                ret_row("1. buy and hold (one per symbol)", bh["stats"]),
                ret_row("2a. VIX > th, hold 252 (no overlap)", vh["stats"]),
                ret_row("2b. VIX > th, hold 252 (new trigger, overlap)", vo["stats"]),
                ret_row("2 baseline. unconditional hold 252", va["stats"]),
                ["panic_reentry (this run)", s["n"], _fmt(s["win_rate"]), _fmt(s["mean_return"], 4), _fmt(s["median_return"], 4), "-"],
                ["3. batch_pcts 1/0/0", c100["n"], _fmt(c100["win_rate"]), _fmt(c100["mean_return"], 4), _fmt(c100["median_return"], 4), "-"],
            ],
        ),
        "",
        "### Comparison 2 clustered by signal day (mean of per-day means) and data handling",
        "",
        *_table(
            ["variant", "signal days", "mean ret", "median ret", "win rate", "open (excluded)", "exit delayed to next valid bar"],
            [
                [label, d["signal_day_clusters"]["signal_days"], _fmt(d["signal_day_clusters"]["mean"], 4), _fmt(d["signal_day_clusters"]["median"], 4), _fmt(d["signal_day_clusters"]["win_rate"]), d["open_trades"], d["exit_delayed_trades"]]
                for label, d in (("2a no overlap", vh), ("2b overlap", vo), ("baseline unconditional", va))
            ],
        ),
        "- Comparison 3 (1/0/0): batch 2 never triggers, so stall exits at 20 sessions and the entry set differs from the staged version.",
        f"- episodes closed in both versions: {ce['n']}"
        + (f"; this run mean R {_fmt(ce['this_run']['mean_r'])}, mean ret {_fmt(ce['this_run']['mean_return'], 4)}; 1/0/0 mean R {_fmt(ce['batch_100_0_0']['mean_r'])}, mean ret {_fmt(ce['batch_100_0_0']['mean_return'], 4)}" if ce["n"] else ""),
        "",
        *_table(STAT_HEADER, [_stat_row("this run", s), _stat_row("3. 1/0/0", c100)]),
        f"- 1/0/0 2022 sum R: {_fmt(c100['year_2022_sum_r'])}; exit reasons: {json.dumps(c100['exit_reason_share'])}",
        "",
        "## Buy and hold per symbol",
        "",
        *_table(["symbol", "from", "to", "return"], [[k, v["from"], v["to"], _fmt(v["return"], 4)] for k, v in bh["per_symbol"].items()]),
        "## Signal episodes",
        "",
        *_table(
            ["signal ETF", "ALERT", "ARMED", "end", "end reason"],
            [[x["signal_symbol"], str(x["alert_date"])[:10], str(x["armed_date"] or "-")[:10], str(x["end_date"] or "-")[:10], x["end_reason"]] for x in r["signal_episodes"]],
        ),
        "## Key periods",
        "",
    ]
    for name, p in r["periods"].items():
        lines += [
            f"### {name} (alert dates {p['alert_window'][0]} .. {p['alert_window'][1]})",
            "",
            f"- signal episodes: {len(p['signal_episodes'])}; trade episodes: {p['trade_episodes']}; entered: {p['entered']}; closed: {p['closed']}; earnings-vetoed trigger days: {p['earnings_vetoed_trigger_days']}",
            f"- sum R {_fmt(p.get('sum_r'))}; mean R {_fmt(p.get('r', {}).get('mean'))}; worst R {_fmt(p.get('worst_r'))}; exits {json.dumps(p.get('exit_reason_share', {}))}",
        ]
        lines += [f"  - {x['signal_symbol']}: ALERT {str(x['alert_date'])[:10]}, ARMED {str(x['armed_date'] or '-')[:10]}, end {str(x['end_date'] or '-')[:10]} ({x['end_reason']})" for x in p["signal_episodes"]]
        lines.append("")
    fc = r["data_notes"]["soxx_2010_05_06_flash_crash"]
    lines += [
        "## Data notes",
        "",
        f"- {fc['note']} {len(fc['affected'])}",
        *(f"  - {x['symbol']} alert {str(x['alert_date'])[:10]} {x['status']} B_sym_date {str(x['B_sym_date'])[:10]} R {_fmt(x['r_multiple'])}" for x in fc["affected"]),
        "",
        "## Trades (one row per symbol and alert date)",
        "",
        *_table(
            ["symbol", "alert", "status", "B", "b1 fill/price", "b2 fill/price", "b3 fill/price", "exit", "reason", "ret", "R", "earn veto", "chased veto"],
            [
                [
                    t["symbol"], str(t["alert_date"])[:10], t["status"], _fmt(t.get("B_sym"), 2),
                    *(
                        f"{str(t.get(f'batch{k}_fill_session') or '-')[:10]} / {_fmt(t.get(f'batch{k}_price'), 2)}"
                        for k in (1, 2, 3)
                    ),
                    str(t.get("exit_session") or "-")[:10], t.get("exit_reason") or "-",
                    _fmt(t.get("return_pct"), 4), _fmt(t.get("r_multiple"), 2),
                    t["n_earnings_veto"], t["n_chased_veto"],
                ]
                for t in r["trades"]
            ],
        ),
    ]  # fmt: skip
    return "\n".join(lines)
