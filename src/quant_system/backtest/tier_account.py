"""Risk-tier account: an index base plus a stock sleeve filled from daily-loop entries.

Descriptive simulation (no taxes). Order per session: overnight base return, exits at the open,
entries at the open, intraday base return, mark at the close. Entry and exit prices already
carry slippage; a stock trade also pays commission and the cost of switching out of the base.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd

from quant_system.backtest.workflow import load_feature_history
from quant_system.decision.portfolio_risk import load_risk_limits
from quant_system.decision.trend_scan import rule_version
from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import read_price_snapshot, snapshot_directory
from quant_system.strategy import daily_loop
from quant_system.strategy.config import (
    RiskTier,
    load_loose_trend_pullback_config,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)
from quant_system.universe.config import load_backtest_core_config, load_sector_signal_map

BASE_SWITCH_COST = 0.0005
CASH_BUFFER = 0.999  # never spend the whole base
MIN_ORDER = 0.002  # smaller buys (share of equity) are not placed
SIGNAL_START = date(2010, 3, 1)
PERIODS = (("2010-2020", "2010-03-01", "2020-12-31"), ("2021-end", "2021-01-04", None))


def simulate(
    tier: RiskTier,
    opens: pd.DataFrame,
    closes: pd.DataFrame,
    cash_rate: pd.Series,
    strict: pd.DataFrame,
    loose: pd.DataFrame,
    *,
    max_position: float,
    commission: float,
    seed: int = 0,
    by_symbol: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(daily nav / invested share / names held, fills). Equity starts at 1.

    `opens`/`closes` are session x symbol and include SPY and QQQ; the first session is the
    seed day: no overnight return, but the base does earn its open-to-close return.
    `strict`/`loose` are entered daily-loop outcomes. Same-day entries of one gate are ordered at
    random (`seed`), or by symbol with `by_symbol`.
    """
    days = closes.index
    weights = {"SPY": tier.base.SPY, "QQQ": tier.base.QQQ}
    cash = 1 - sum(weights.values())
    overnight = sum(w * (opens[s] / closes[s].shift(1) - 1) for s, w in weights.items())
    overnight = (overnight + cash * cash_rate).fillna(0).to_numpy()
    intraday = sum(w * (closes[s] / opens[s] - 1) for s, w in weights.items()).to_numpy()
    if not np.isfinite(intraday).all():
        raise ValueError("base index has a session without a price")
    mark = {s: closes[s].ffill().to_numpy() for s in closes}

    rng = np.random.default_rng(seed)  # same-day entries compete in random order
    # shortcut: the order depends on the number of signals, so one seed is not reproducible day by
    # day once signals are appended; use a per-row key if a single path must be stable.
    gates = [("strict", strict)]
    if tier.loose_total_cap is not None:
        gates.append(("loose", loose))
    entries: dict[pd.Timestamp, list] = {}
    for gate, table in gates:
        order = (
            table.sort_values("symbol") if by_symbol else table.iloc[rng.permutation(len(table))]
        )
        for row in order.to_dict("records"):
            entries.setdefault(pd.Timestamp(row["entry_session"]), []).append((gate, row))

    base = nav = 1.0
    held: dict[str, tuple] = {}  # symbol -> (shares, exit day, exit price, gate)
    daily, fills = [], []
    for i, day in enumerate(days):
        base *= 1 + overnight[i]
        for symbol in [s for s, p in held.items() if p[1] == day]:
            shares, _, price, _ = held.pop(symbol)
            base += shares * price * (1 - commission) * (1 - BASE_SWITCH_COST)

        spent: dict[str, float] = {}  # today's buys count at cost: the open may have gapped

        def value(gate=None, i=i, spent=spent):  # older holdings at the previous close
            return sum(
                spent.get(s, p[0] * mark[s][i - 1])
                for s, p in held.items()
                if gate in (None, p[3])
            )

        today = entries.get(day, ())
        strict_today = {row["symbol"] for gate, row in today if gate == "strict"}
        for gate, row in today:
            symbol, price = row["symbol"], row["entry_price"]
            if symbol in held or len(held) >= tier.max_names:
                continue
            if gate == "loose" and symbol in strict_today:
                continue
            sleeve, loose_sleeve = value(), value("loose")
            risk = tier.strict_risk_per_trade if gate == "strict" else tier.loose_risk_per_trade
            size = min(
                risk * nav / (price - row["S"]) * price,
                max_position * nav,
                tier.stock_cap * nav - sleeve,
                base * CASH_BUFFER,
            )
            if gate == "loose":
                size = min(size, tier.loose_total_cap * nav - loose_sleeve)
            if size < MIN_ORDER * nav:
                continue
            exit_day = row["exit_session"]
            exit_day = None if pd.isna(exit_day) else pd.Timestamp(exit_day)
            held[symbol] = (size / price, exit_day, row["exit_price"], gate)
            spent[symbol] = size
            base -= size * (1 + commission + BASE_SWITCH_COST)
            fills.append({
                "session": day, "symbol": symbol, "gate": gate, "value": size, "equity": nav,
                "names": len(held), "sleeve": sleeve + size,
                "loose_sleeve": loose_sleeve + size * (gate == "loose"),
            })  # fmt: skip
        if base <= 0:
            raise ValueError("base went negative")
        base *= 1 + intraday[i]
        stocks = sum(p[0] * mark[s][i] for s, p in held.items())
        nav = base + stocks
        daily.append((nav, stocks / nav, len(held)))
    columns = ["session", "symbol", "gate", "value", "equity", "sleeve", "loose_sleeve", "names"]
    return (
        pd.DataFrame(daily, index=days, columns=["nav", "invested", "names"]),
        pd.DataFrame(fills, columns=columns),
    )


def session_cash_rate(irx: pd.Series, days: pd.DatetimeIndex) -> pd.Series:
    """Per-session cash return from the previous session's T-bill yield (percent per year)."""
    if irx.empty or irx.index.min() > days[1] or irx.index.max() < days[-2]:
        raise ValueError("T-bill snapshot does not cover the price period")
    return irx.reindex(days).ffill().shift(1).fillna(0) / 25200


def period_metrics(daily: pd.DataFrame, fills: pd.DataFrame, cash_rate: pd.Series) -> list[dict]:
    returns = daily["nav"].pct_change()
    out = []
    for name, first, last in PERIODS:
        z = returns[first:last].dropna()
        if z.empty:
            continue
        growth, years = (1 + z).cumprod(), len(z) / 252
        excess = z - cash_rate[z.index]
        bought = fills.loc[fills["session"].isin(z.index), "gate"]
        out.append({
            "period": name,
            "cagr": growth.iloc[-1] ** (1 / years) - 1,
            "max_drawdown": -(growth / growth.cummax().clip(lower=1) - 1).min(),
            "sharpe": excess.mean() / excess.std() * 252**0.5,
            "invested": daily.loc[z.index, "invested"].mean(),
            "strict_fills_per_year": (bought == "strict").sum() / years,
            "loose_fills_per_year": (bought == "loose").sum() / years,
        })  # fmt: skip
    return out


def entry_tables(
    features: pd.DataFrame, names: tuple[str, ...], *, end: date, sector_map, core
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Entered daily-loop outcomes of the current rules and of the loose rules."""
    strict_cfg = load_ratchet_trend_pullback_config()
    frame = daily_loop.prepare_frame(features, strict_cfg)
    tables = []
    for cfg in (strict_cfg, load_loose_trend_pullback_config()):
        rows = daily_loop.run(
            frame, cfg, start=SIGNAL_START, end=end, symbols=names,
            sector_map=sector_map, core=core,
        ).outcomes  # fmt: skip
        if rows.empty:
            rows = pd.DataFrame(columns=["symbol", "entry_session"])
        else:
            rows = rows[rows["entry_status"] == "entered"]
        tables.append(rows)
    return tables[0], tables[1]


def run_tier_account(
    repository: ParquetRepository,
    database_path: Path,
    snapshot_run_id: str,
    tbill_snapshot_run_id: str,
    *,
    basket: str = "AB",
    seeds: int = 20,
) -> dict:
    """Median over `seeds` of each tier, plus each tier's base held alone."""
    directory = snapshot_directory(repository.data_root, snapshot_run_id)
    if not (directory / "manifest.json").is_file():
        raise FileNotFoundError(f"price snapshot not found: {snapshot_run_id}")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    end = date.fromisoformat(manifest["end"])
    sector_map = load_sector_signal_map()
    core = load_backtest_core_config(sector_map=sector_map)
    members = [m for m in core.symbols if m.basket in basket]
    names = tuple(m.symbol for m in members)
    etfs = [sector_map.signal_etf(m.sector) for m in members]
    features = load_feature_history(
        repository=repository,
        database_path=database_path,
        symbols=tuple(dict.fromkeys((*names, *etfs, "SPY", "QQQ"))),
        benchmark_symbol="QQQ",
        start=date(2010, 1, 1),
        end=end,
        snapshot_run_id=snapshot_run_id,
        critical_gap_policy="block_session",
    )
    strict, loose = entry_tables(features, names, end=end, sector_map=sector_map, core=core)

    clock = NyseSessionClock()
    seed_day = clock.calendar.previous_session(
        clock.calendar.date_to_session(SIGNAL_START, direction="next")
    )
    bars = features.assign(session_date_ny=pd.to_datetime(features["session_date_ny"]))
    opens, closes = (
        bars.pivot(index="session_date_ny", columns="symbol", values=k).loc[seed_day:]
        for k in ("open", "close")
    )
    irx = read_price_snapshot(
        repository.data_root,
        tbill_snapshot_run_id,
        ("^IRX",),
        start_date=seed_day.date(),
        end_date=end,
        cutoff_utc=clock.available_at_utc(end),
    )
    irx = pd.Series(irx["close"].to_numpy(), index=pd.to_datetime(irx["session_date_ny"]))
    cash_rate = session_cash_rate(irx, closes.index)

    tiers = load_risk_tiers().tiers
    max_position = load_risk_limits(
        PROJECT_ROOT / "configs/portfolio/risk_limits.yaml"
    ).max_single_position_pct
    if max_position is None:
        raise ValueError("max_single_position_pct is not configured")
    strict_cfg = load_ratchet_trend_pullback_config()
    variants = {"low": tiers.low, "mid": tiers.mid, "high": tiers.high}
    no_loose = {"loose_risk_per_trade": None, "loose_total_cap": None}
    variants["high_no_loose"] = tiers.high.model_copy(update=no_loose)
    jobs = [(name, "base", variants[name], 0) for name in ("low", "mid", "high")]
    jobs += [(n, basket, t, seed) for n, t in variants.items() for seed in range(seeds)]
    rows = []
    for name, label, tier, seed in jobs:
        tables = (strict, loose) if label != "base" else (strict.iloc[:0], loose.iloc[:0])
        daily, fills = simulate(
            tier, opens, closes, cash_rate, *tables,
            max_position=max_position, commission=strict_cfg.commission_bps / 1e4, seed=seed,
        )  # fmt: skip
        metrics = period_metrics(daily, fills, cash_rate)
        rows += [{"tier": name, "basket": label, **m} for m in metrics]
    grouped = pd.DataFrame(rows).groupby(["period", "basket", "tier"], sort=True)
    table = grouped.median()
    table["cagr_p5"] = grouped["cagr"].quantile(0.05)
    table["cagr_p95"] = grouped["cagr"].quantile(0.95)
    return {
        "run_id": str(uuid4()),
        "snapshot_run_id": snapshot_run_id,
        "tbill_snapshot_run_id": tbill_snapshot_run_id,
        "basket": basket,
        "seeds": seeds,
        "end": end.isoformat(),
        "rule_versions": {
            "strict": rule_version(strict_cfg),
            "loose": rule_version(load_loose_trend_pullback_config()),
        },
        "entries": {"strict": len(strict), "loose": len(loose)},
        "missing_symbols": sorted(set(names) - set(features["symbol"])),
        "tiers": {name: tier.model_dump() for name, tier in variants.items()},
        "max_position": max_position,
        "results": json.loads(table.reset_index().to_json(orient="records")),
    }


def write_tier_account(report: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    lines = [
        "# Risk tier account (descriptive, not evidence)",
        "",
        f"- snapshot {report['snapshot_run_id']}, T-bill {report['tbill_snapshot_run_id']}",
        f"- basket {report['basket']}, median of {report['seeds']} seeds, data to {report['end']}",
        "- no taxes; these years have all been looked at before",
        *(
            [f"- no price rows for: {', '.join(report['missing_symbols'])}"]
            if report["missing_symbols"]
            else []
        ),
        "",
        "| period | basket | tier | CAGR | p5..p95 | max drawdown | Sharpe | stocks |"
        " strict/yr | loose/yr |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in report["results"]:
        sharpe = "-" if r["sharpe"] is None else f"{r['sharpe']:.2f}"
        lines.append(
            f"| {r['period']} | {r['basket']} | {r['tier']} | {r['cagr']:.1%} |"
            f" {r['cagr_p5']:.1%}..{r['cagr_p95']:.1%} | {r['max_drawdown']:.1%} | {sharpe} |"
            f" {r['invested']:.0%} | {r['strict_fills_per_year']:.1f} |"
            f" {r['loose_fills_per_year']:.1f} |"
        )
    (out_dir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
