# ruff: noqa: RUF001
"""Pre-trade check: which rules a purchase would break and the most shares they allow.

It never places orders and "passed" only means no rule is broken. Anything unknown does not
pass. The result holds private amounts: it is printed, never written to a file or a log.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from quant_system.decision.holding_exits import CASH_SYMBOLS, load_session_bars
from quant_system.decision.journal import is_core, realized_sales, reconstruct_open_positions
from quant_system.decision.labels import GATE_NAMES, TIER_NAMES, label
from quant_system.decision.portfolio_risk import (
    PCT_RULES,
    TOLERANCE,
    RiskLimits,
    _strict_entry,
    active_tier,
    leverage_map,
    limit_state,
    run_portfolio_risk_workflow,
)
from quant_system.decision.trend_scan import (
    STRATEGY,
    rule_version,
    run_trend_scan,
    scan_universe,
)
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.config import (
    RiskTier,
    RiskTiersConfig,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)

MAX_S_DRIFT = 0.005  # live S against the logged S of the same signal
MAX_PRICE_GAP = 0.20  # a leveraged --price this far from the close is taken for a typo
NY = ZoneInfo("America/New_York")
PASS_NOTE = "“通过”只表示没有违反规则，不表示建议买入。系统不下单。"
CHECK_NAMES = (
    "价格和组合数据、现金",
    "今天有可买的买点",
    "价格在放弃线和止损之间",
    "没有持有同一只（不加仓）",
    "买入后不超限额",
    "股数至少 1",
    "月度亏损和冷静期",
)
RULE_NAMES = {
    "risk_per_trade": "单笔风险",
    "max_single_position_pct": "单只上限",
    "product_cap": "该产品上限",
    "max_leveraged_product_pct": "杠杆产品合计上限",
    "semiconductor_leveraged": "半导体杠杆合计上限",
    "max_underlying_exposure_pct": "单一标的敞口上限",
    "min_cash_pct": "最低现金",
    "max_stock_positions": "普通股票持股数",
    "stock_cap": "个股合计上限",
    "max_names": "个股持股数",
    "loose_total_cap": "放宽买点合计上限",
}

Pct = Field(default=None, gt=0, le=1)


class SemiconductorGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    max_pct: float | None = Pct
    underlyings: tuple[str, ...] | None = None

    @field_validator("underlyings")
    @classmethod
    def normalize(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        return tuple(s.strip().upper() for s in value) if value else None  # empty = unconfigured


class PretradeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    risk_per_trade_pct: float | None = Pct
    max_stock_positions: int | None = Field(default=None, ge=1)
    product_caps: dict[str, float | None] = {}
    single_stock_2x_cap: float | None = Pct
    single_stock_2x_products: tuple[str, ...] = ()
    semiconductor_leveraged: SemiconductorGroup = SemiconductorGroup()
    inverse_products: tuple[str, ...] = ()
    monthly_loss_limit_pct: float | None = Pct


def load_pretrade_config(path: Path) -> PretradeConfig:
    config = PretradeConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    if any(cap is not None and not 0 < cap <= 1 for cap in config.product_caps.values()):
        raise ValueError("product_caps must be in (0, 1]")
    return config


def product_caps(config: PretradeConfig, universe) -> dict[str, float | None]:
    """Cap per leveraged product; a product that is absent has none configured."""
    singles = {s.upper() for s in config.single_stock_2x_products}
    for pair in universe.pairs:
        if pair.product_type == "single_stock_2x" and pair.leveraged_etf_symbol:
            singles.update((pair.leveraged_etf_symbol, *pair.alternative_leveraged_etfs))
    caps = dict.fromkeys(singles, config.single_stock_2x_cap)
    return caps | {name.upper(): cap for name, cap in config.product_caps.items()}


def missing_settings(
    rows: list[dict[str, Any]],
    limits: RiskLimits,
    config: PretradeConfig,
    caps: dict,
    tier: RiskTier | None = None,
) -> list[str]:
    """Settings needed to judge these holdings that are null or absent."""
    # a risk tier has its own cash, risk-per-trade and name limits
    missing = [
        f"risk_limits.{name}"
        for name in PCT_RULES
        if getattr(limits, name) is None and not (tier and name == "min_cash_pct")
    ]
    for name in () if tier else ("risk_per_trade_pct", "max_stock_positions"):
        if getattr(config, name) is None:
            missing.append(f"pretrade.{name}")
    if config.monthly_loss_limit_pct is None:
        missing.append("pretrade.monthly_loss_limit_pct")
    leveraged = [r["symbol"] for r in rows if r["multiplier"] > 1]
    for symbol in leveraged:
        if caps.get(symbol) is None:
            missing.append(f"pretrade.product_caps.{symbol}")
    group = config.semiconductor_leveraged
    if leveraged and group.max_pct is None:
        missing.append("pretrade.semiconductor_leveraged.max_pct")
    if leveraged and group.underlyings is None:
        missing.append("pretrade.semiconductor_leveraged.underlyings")
    return missing


def breaches(
    rows: list[dict[str, Any]],
    cash: float,
    limits: RiskLimits,
    config: PretradeConfig,
    caps: dict,
    tier: RiskTier | None = None,
) -> list[tuple[str, str | None]]:
    """(rule, subject) of every configured limit these holdings are over."""
    summary, _, violations = limit_state(limits, [dict(r) for r in rows], cash, tier)
    equity = summary["equity"]
    found = [(v["rule"], v["subject"]) for v in violations]
    name_rule, max_names = (
        ("max_names", tier.max_names)
        if tier
        else ("max_stock_positions", config.max_stock_positions)
    )
    if max_names is not None and _names(rows, tier) > max_names:
        found.append((name_rule, None))
    group, in_group = config.semiconductor_leveraged, 0.0
    for row in rows:
        if row["multiplier"] <= 1:
            continue
        cap = caps.get(row["symbol"])
        if cap is not None and row["market_value"] / equity > cap + TOLERANCE:
            found.append(("product_cap", row["symbol"]))
        if row["underlying"] in (group.underlyings or ()):
            in_group += row["market_value"]
    if group.max_pct is not None and in_group / equity > group.max_pct + TOLERANCE:
        found.append(("semiconductor_leveraged", None))
    return found


def max_shares(
    *,
    price: float,
    per_share_risk: float,
    new: dict[str, Any],
    rows: list[dict[str, Any]],
    cash: float,
    limits: RiskLimits,
    config: PretradeConfig,
    caps: dict,
    tier: RiskTier | None = None,
) -> tuple[int, str]:
    """(shares, rule that binds). All settings must be present; `new` has no market_value.

    With a risk tier, `new["loose"]` marks a buy on a loose entry.
    """
    if per_share_risk <= 0:
        return 0, "价格不高于止损"
    if over := _blocking(breaches(rows, cash, limits, config, caps, tier), new):
        return 0, "现在已超限：" + "、".join(_breach_name(b) for b in over)
    summary, underlying_rows, _ = limit_state(limits, [dict(r) for r in rows], cash, tier)
    equity = summary["equity"]
    symbol, underlying, multiplier = new["symbol"], new["underlying"], new["multiplier"]
    held = sum(
        r["market_value"] for r in rows if r["symbol"] == symbol and not (tier and r.get("core"))
    )
    exposure = sum(
        r["direction_exposure"] for r in underlying_rows if r["underlying"] == underlying
    )
    if tier:
        risk_pct = tier.loose_risk_per_trade if new.get("loose") else tier.strict_risk_per_trade
    else:
        risk_pct = config.risk_per_trade_pct
    allowed = {
        "risk_per_trade": equity * risk_pct / per_share_risk,
        "max_single_position_pct": (equity * limits.max_single_position_pct - held) / price,
        "max_underlying_exposure_pct": (equity * limits.max_underlying_exposure_pct - exposure)
        / (price * multiplier),
    }
    if tier:
        stocks = [r for r in rows if r["symbol"] not in CASH_SYMBOLS and not r.get("core")]
        sleeve = sum(r["market_value"] for r in stocks)
        # stock_cap <= 1 also keeps a buy within cash, cash ETFs and core (equity - sleeve)
        allowed["stock_cap"] = (equity * tier.stock_cap - sleeve) / price
        if new.get("loose"):
            used = sum(r["market_value"] for r in stocks if r.get("loose"))
            allowed["loose_total_cap"] = (equity * tier.loose_total_cap - used) / price
    else:
        allowed["min_cash_pct"] = equity * (summary["cash_pct"] - limits.min_cash_pct) / price
    if multiplier > 1:
        leveraged = equity * summary["leveraged_product_pct"]
        allowed["product_cap"] = (equity * caps[symbol] - held) / price
        allowed["max_leveraged_product_pct"] = (
            equity * limits.max_leveraged_product_pct - leveraged
        ) / price
        group = config.semiconductor_leveraged
        if underlying in group.underlyings:
            used = sum(
                r["market_value"]
                for r in rows
                if r["multiplier"] > 1 and r["underlying"] in group.underlyings
            )
            allowed["semiconductor_leveraged"] = (equity * group.max_pct - used) / price
    elif _names(rows, tier) >= (tier.max_names if tier else config.max_stock_positions):
        allowed["max_names" if tier else "max_stock_positions"] = 0.0
    rule = min(allowed, key=allowed.get)
    return max(0, math.floor(allowed[rule] + 1e-6)), RULE_NAMES[rule]


def _names(rows: list[dict[str, Any]], tier: RiskTier | None) -> int:
    """Ordinary holdings that count against the name limit."""
    return sum(
        r["multiplier"] == 1 and r["symbol"] not in CASH_SYMBOLS and not (tier and r.get("core"))
        for r in rows
    )


def _blocking(found: list[tuple[str, str | None]], new: dict[str, Any]) -> list:
    """A loose total already over its cap stops new loose buys only."""
    return [b for b in found if b[0] != "loose_total_cap" or new.get("loose")]


def _funding(amount: float, rows: list[dict[str, Any]], cash: float, tier_name: str) -> dict:
    """How a buy of `amount` is paid: from cash, and by selling cash ETFs or core holdings.

    The low tier sells core and the cash side in proportion; the others sell core last.
    """
    need = amount + max(-cash, 0.0)  # a cash deficit is covered by the same sales
    cash = max(cash, 0.0)
    etfs = [r for symbol in CASH_SYMBOLS for r in rows if r["symbol"] == symbol]
    core = [r for r in rows if r.get("core")]
    sells: list[tuple[dict[str, Any], float]] = []
    cash_side = need
    if tier_name == "low":
        total = cash + sum(r["market_value"] for r in (*etfs, *core))
        sells = [(r, need * r["market_value"] / total) for r in core]
        cash_side = need - sum(value for _, value in sells)
    from_cash = min(cash, cash_side)
    left = cash_side - from_cash
    for row in etfs if tier_name == "low" else (*etfs, *core):
        value = min(left, row["market_value"])
        sells.append((row, value))
        left -= value
    sell = []
    for row, value in sells:
        shares = math.ceil(value / row["close"] - 1e-9)
        if shares > 0:
            sell.append(
                {"symbol": row["symbol"], "value": shares * row["close"], "shares": shares}
            )
    paid = {"cash": from_cash, "sell": sell}
    return paid | ({"deficit": need - amount} if need > amount else {})


def _brake(
    positions: list | None,
    sales: list | None,
    holdings: list[dict[str, Any]] | None,
    cash: float | None,
    limit: float | None,
    today: date,
) -> list[str]:
    """Monthly loss limit and the same-day cooldown; core and cash ETFs do not count.

    Messages carry percentages only: they get pasted into plan files.
    """
    found = [] if limit is not None else ["未配置 pretrade.monthly_loss_limit_pct"]
    if positions is None or sales is None:
        return [*found, "交易日志读取失败，无法判断"]
    counted = [s for s in sales if not s.core and s.symbol not in CASH_SYMBOLS]
    sold = [(s, s.fill_time_utc.astimezone(NY).date()) for s in counted]
    # a split re-entered at cost leaves a rounding difference, which is not a losing sale
    # >=: a sale dated after today is a typo or a time-zone slip, and must not slip through
    if any(day >= today and s.pnl < -0.01 * s.quantity for s, day in sold):
        found.append("今天有亏损卖出，明天再看")
    if holdings is None:
        return [*found, "组合未知，无法计算本月亏损"]
    if limit is None:
        return found
    skip = {*CASH_SYMBOLS, *(p.symbol for p in positions if is_core(p))}
    realized = sum(s.pnl for s, d in sold if (d.year, d.month) >= (today.year, today.month))
    # open losses count too, or holding on to a loser would never trip the limit
    floating = sum(min(r["unrealized_pnl"], 0.0) for r in holdings if r["symbol"] not in skip)
    loss = -(realized + floating) / (cash + sum(r["market_value"] for r in holdings))
    if loss >= limit - TOLERANCE:
        found.append(f"本月亏损 {loss:.1%}，达到上限 {limit:.1%}")
    return found


def _reference_stop(
    repository, database_path: Path, symbol: str, session: date
) -> tuple[float | None, float]:
    """(close - trail ATRs, the multiple) on the signal session; None if the bar is unusable."""
    cfg = load_ratchet_trend_pullback_config()
    bars, mixed = load_session_bars(
        repository=repository,
        database_path=database_path,
        symbol=symbol,
        sessions=pd.DatetimeIndex([]),
        as_of=session,
        cfg=cfg,
    )
    if bars is None or mixed or bars.dates[-1].date() != session or not bars.valid[-1]:
        return None, cfg.trail_atr
    stop = float(bars.c[-1] - cfg.trail_atr * bars.atr14[-1])
    return (stop if math.isfinite(stop) and stop > 0 else None), cfg.trail_atr


def run_pretrade_check(
    *,
    repository,
    database_path: Path,
    operations_database_path: Path,
    symbol: str,
    price: float | None,
    limits: RiskLimits,
    config: PretradeConfig,
    leverage_universe,
    strategy_config,
    universe_paths,
    portfolio_cash: float | None,
    portfolio_cash_as_of: date | None,
    now: datetime | None = None,
    tiers: RiskTiersConfig | None = None,
) -> dict[str, Any]:
    """Evaluate every check, never stopping at the first failure."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    session = NyseSessionClock().latest_completed_session(now)
    symbol = symbol.strip().upper()
    tiers = tiers or load_risk_tiers()
    tier = active_tier(tiers)
    mapping, _ = leverage_map(leverage_universe, limits)
    underlying, multiplier = mapping.get(symbol, (symbol, 1.0))
    is_leveraged = symbol in mapping
    problems: list[list[str]] = [[] for _ in CHECK_NAMES]
    data, signal, levels, held, limit_problems, size, brake = problems
    notes: list[str] = []

    # live rescan of the signal symbol
    row, scan, loose_refused = None, {}, False
    try:
        scan = run_trend_scan(
            repository=repository,
            database_path=database_path,
            as_of=session,
            universe_paths=universe_paths,
            symbols=(underlying,),
            now_utc=now,
            tiers=tiers,
        )
    except Exception as error:
        data.append(f"扫描不可用：{type(error).__name__}: {error}")
    else:
        data += [str(label(r)) for r in scan["blocked_reasons"]]
        data += [str(label(r)) for r in scan["dropped"].get(underlying, ())]
        rows = [
            r for r in (*scan["entries"], *scan["index"]["entries"]) if r["symbol"] == underlying
        ]
        if tier and is_leveraged:  # loose entries are not for leveraged products
            loose = [r for r in rows if r.get("gate") == "loose"]
            rows = [r for r in rows if r.get("gate") != "loose"]
            loose_refused = bool(loose) and not any(r["status"] == "ACTIONABLE" for r in rows)
        row = next((r for r in rows if r["status"] == "ACTIONABLE"), rows[0] if rows else None)

    close = None
    try:
        close = _close(repository, database_path, symbol, session, now)
    except Exception as error:
        data.append(f"行情读取失败：{type(error).__name__}: {error}")
    if close is None:
        data.append(f"缺 {symbol} 在 {session} 的可靠收盘价")

    holdings, cash = None, None
    today = now.astimezone(NY).date()
    future_cash = portfolio_cash_as_of is not None and portfolio_cash_as_of > today
    if future_cash:
        data.append(f"现金日期 {portfolio_cash_as_of} 晚于今天（纽约 {today}），请改正")
    try:
        report = run_portfolio_risk_workflow(
            repository=repository,
            database_path=database_path,
            operations_database_path=operations_database_path,
            limits=limits,
            leverage_universe=leverage_universe,
            strategy_config=strategy_config,
            portfolio_cash=portfolio_cash,
            portfolio_cash_as_of=portfolio_cash_as_of,
            now=now,
            tiers=tiers,
        )
    except Exception as error:
        data.append(f"组合数据不可用：{type(error).__name__}: {error}")
    else:
        data += [str(label(r)) for r in report["blocked_reasons"]]
        notes += [str(label(w)) for w in report["warnings"]]
        if report["status"] == "SUCCESS" and not future_cash:
            holdings, cash = report["positions"], report["summary"]["cash"]

    if symbol in {s.upper() for s in config.inverse_products}:
        signal.append("反向产品，不支持")
    if not is_leveraged:
        try:
            listed = symbol in scan_universe(
                repository, universe_paths, as_of=session, mapping=mapping
            )
        except Exception as error:
            signal.append(f"扫描名单读取失败：{type(error).__name__}")
        else:
            if not listed:
                signal.append("不在扫描名单里")

    # signal and its log record
    stop = signal_close = abandon = signal_id = record = None
    gate = row.get("gate") if tier and row else None
    if loose_refused:
        signal.append(f"{underlying} 只有放宽买点可买，放宽买点不能用于杠杆产品")
    elif gate == "loose" and tier.loose_total_cap is None:
        signal.append(f"{TIER_NAMES[tiers.active_tier]}档不能买放宽买点")
    if row is None and loose_refused:
        pass
    elif row is None:
        if scan.get("status") != "COMPLETED" or underlying in scan["dropped"]:
            signal.append(f"无法判断 {underlying} 在 {session} 有没有买点")
        else:
            signal.append(f"{underlying} 在 {session} 没有买点")
    else:
        stop, signal_close, abandon = row["S"], row["signal_close"], row["abandon_above"]
        if row["status"] != "ACTIONABLE":
            signal.append(f"{underlying} 的买点不可买：{label(row['reason'])}")
        if stop is None:
            signal.append("缺初始止损 S")
        try:
            with OperationsRegistry(operations_database_path) as registry:
                record = next(
                    (
                        r
                        for r in registry.signal_log(
                            symbol=underlying,
                            strategy=STRATEGY,
                            start_session=session,
                            end_session=session,
                        )
                        if r["signal_kind"] == "entry"
                        and r["event_code"] == row["trigger"]
                        and r["rule_version"] == row.get("rule_version", scan["rule_version"])
                    ),
                    None,
                )
        except Exception as error:
            signal.append(f"信号记录读取失败：{type(error).__name__}")
        if record is not None:
            signal_id = record["log_id"]
            try:
                logged = json.loads(record["payload_json"])["S"]
                if not (math.isfinite(logged) and logged > 0):
                    logged = None
            except (ValueError, TypeError, KeyError):
                logged = None  # an unusable record is unknown, which never passes
            if logged is None or stop is None or abs(stop - logged) > MAX_S_DRIFT * logged:
                signal.append(f"S 与当日记录不一致：现场 {_money(stop)}，记录 {_money(logged)}")
        elif is_leveraged:
            signal.append("没有当日记录，之后找不到标的止损")
        else:
            notes.append("没有当日记录：下面的命令不带 --signal-id。")

    used = price if price is not None else close
    if (
        is_leveraged
        and price is not None
        and close is not None
        and abs(price / close - 1) > MAX_PRICE_GAP + TOLERANCE
    ):
        levels.append(
            f"指定价 {_money(price)} 与收盘价 {_money(close)} 相差超过 {MAX_PRICE_GAP:.0%}"
        )
    if stop is None or abandon is None:
        levels.append("没有 S 和放弃线")
    elif not is_leveraged:
        if used is None:
            levels.append("价格未知")
        elif used > abandon + TOLERANCE:
            levels.append(f"价格 {_money(used)} 高于放弃线 {_money(abandon)}")
        elif used <= stop:
            levels.append(f"价格 {_money(used)} 不高于 S {_money(stop)}")

    positions = sales = None
    try:
        with OperationsRegistry(operations_database_path) as registry:
            fills = registry.manual_fills()
        positions = reconstruct_open_positions(fills)
        sales = realized_sales(fills)
        if symbol in {p.symbol for p in positions}:
            held.append(f"已持有 {symbol}")
    except Exception as error:
        held.append(f"交易日志读取失败：{type(error).__name__}")
    brake += _brake(positions, sales, holdings, cash, config.monthly_loss_limit_pct, today)

    # a stock the user likes without a system entry: reference numbers only, never a pass
    no_entry_stock = (
        row is None
        and not is_leveraged
        and symbol not in CASH_SYMBOLS
        and symbol not in {s.upper() for s in config.inverse_products}
    )
    manual_stop = manual_shares = manual_binding = trail_atr = None
    if no_entry_stock and not data:
        try:
            manual_stop, trail_atr = _reference_stop(repository, database_path, symbol, session)
        except Exception as error:
            notes.append(f"参考止损无法计算：{type(error).__name__}")

    # limits and share count
    shares = shares_at_abandon = binding = None
    caps = product_caps(config, leverage_universe)
    new = {"symbol": symbol, "underlying": underlying, "multiplier": multiplier}
    if gate == "loose" and tier.loose_total_cap is not None:
        new["loose"] = True
    elif (
        # size now whatever the risk report will count as loose after the buy
        gate == "strict"
        and tier.loose_total_cap is not None
        and multiplier == 1
        and symbol not in CASH_SYMBOLS
        and not _strict_entry(record, symbol, rule_version())
    ):
        new["loose"] = True
        notes.append("没有查到已接受的现行买点记录，这笔按放宽买点计算额度。")
    funding = None
    missing = missing_settings([*(holdings or ()), new], limits, config, caps, tier)
    limit_problems += [f"未配置 {name}" for name in missing]
    if holdings is None or used is None:
        limit_problems.append("组合或价格未知，无法计算")
    elif not missing:
        common = dict(
            rows=holdings, cash=cash, limits=limits, config=config, caps=caps, tier=tier
        )

        def valued(at_price: float) -> float:
            # the risk report values a holding at the close, even one bought below it
            return max(at_price, close or at_price) if tier else at_price

        def count(at_price: float, at_signal_price: float) -> tuple[int | None, str | None]:
            if stop is None:
                return None, None
            risk = (
                at_price * multiplier * (at_signal_price - stop) / at_signal_price
                if is_leveraged
                else at_price - stop
            )
            return max_shares(price=valued(at_price), per_share_risk=risk, new=new, **common)

        if stop is not None:
            shares, binding = count(used, signal_close)
            if price is None:
                gap = abandon / signal_close - 1
                at_abandon = used * (1 + multiplier * gap)
                shares_at_abandon = count(at_abandon, abandon)[0]
        if manual_stop is not None:
            # without a signal record the risk report counts the holding as loose
            loose_new = tier and tier.loose_total_cap is not None
            manual_shares, manual_binding = max_shares(
                price=valued(used),
                per_share_risk=used - manual_stop,
                new=new | ({"loose": True} if loose_new else {}),
                **common,
            )
            if loose_new:
                new["loose"] = True
        bought = max(shares or manual_shares or 0, 1) * valued(used)
        same = [r for r in holdings if r["symbol"] == symbol and not r.get("core")]
        after = [r for r in holdings if r not in same]
        after.append(new | {"market_value": bought + sum(r["market_value"] for r in same)})
        found = breaches(after, cash - bought, limits, config, caps, tier)
        limit_problems += [f"超过{_breach_name(b)}" for b in _blocking(found, new)]
        if tier and shares:
            funding = _funding(shares * used, holdings, cash, tiers.active_tier)
    if shares is None:
        size.append("股数无法计算")
    elif shares < 1:
        size.append(f"0 股（{binding}）")

    passed = not any(problems)
    command = None
    if passed:
        command = (
            f"quant journal add-fill --symbol {symbol} --side BUY"
            " --quantity 成交股数 --price 成交价 --fill-time 成交时间UTC"
            + ("" if is_leveraged else f" --stop-price {stop:.2f}")
            + f" --strategy {STRATEGY}"
            + (f" --signal-id {signal_id}" if signal_id else "")
        )
    result = {
        "symbol": symbol,
        "underlying": underlying,
        "leveraged": is_leveraged,
        "session": session.isoformat(),
        "passed": passed,
        "checks": [(name, found) for name, found in zip(CHECK_NAMES, problems, strict=True)],
        "price": used,
        "price_given": price is not None,
        "S": stop,
        "abandon_above": abandon,
        "shares": shares,
        "shares_at_abandon": shares_at_abandon,
        "binding": binding,
        "triggered": row is not None,
        "signal_id": signal_id,
        "notes": notes,
        "command": command,
        "no_entry_stock": no_entry_stock,
        "manual_stop": manual_stop,
        "manual_shares": manual_shares,
        "manual_binding": manual_binding,
        "trail_atr": trail_atr,
        "only_signal_missing": (
            no_entry_stock
            and (manual_shares or 0) >= 1
            and not (data or held or limit_problems or brake)
            and set(signal) <= {f"{underlying} 在 {session} 没有买点", "不在扫描名单里"}
        ),
    }
    if tier:
        result |= {"active_tier": tiers.active_tier, "gate": gate, "funding": funding}
    return result


def render_pretrade(result: dict[str, Any], earnings: date | None = None) -> str:
    """`earnings` is shown as is; it takes no part in any check."""
    symbol, underlying = result["symbol"], result["underlying"]
    stop, abandon = result["S"], result["abandon_above"]
    title = f"{symbol}（看标的 {underlying}）" if result["leveraged"] else symbol
    lines = [
        f"买入前检查 {title}，信号日 {result['session']}",
        "结果：" + ("通过（没有违反规则）" if result["passed"] else "不通过"),
        PASS_NOTE,
        "",
    ]
    if result.get("active_tier"):
        gate = GATE_NAMES.get(result["gate"], "无")
        lines.insert(-1, f"档位：{TIER_NAMES[result['active_tier']]}；买点：{gate}")
    for number, (name, found) in enumerate(result["checks"], 1):
        lines.append(f"{'✗' if found else '✓'} {number}. {name}" + ("：" if found else ""))
        lines += [f"    - {item}" for item in found]
    source = "指定价" if result["price_given"] else "收盘价"
    basis = "标的 " if result["leveraged"] else ""
    lines += [
        "",
        f"{symbol} 价格（{source}）：{_money(result['price'])}",
        f"{basis}初始止损 S：{_money(stop)}",
        f"{basis}放弃线：{_money(abandon)}",
    ]
    if result["shares"] is not None:
        suffix = "" if result["passed"] else "；检查未通过，不要买"
        lines.append(f"最多股数：{result['shares']}（受限于{result['binding']}{suffix}）")
    else:
        lines.append("最多股数：未知")
    if result["passed"] and (funding := result.get("funding")):
        lines.append(f"资金：用现金 {_money(funding['cash'])}")
        lines += [
            f"    - 卖出 {x['symbol']} {x['shares']} 股（按收盘价约 {_money(x['value'])}）"
            for x in funding["sell"]
        ]
        if deficit := funding.get("deficit"):
            lines.append(f"现金为负 {_money(deficit)}，卖出金额已包含补足部分")
    if result["shares_at_abandon"] is not None:
        estimate = "，产品价按倍数估算" if result["leveraged"] else ""
        lines.append(f"按放弃线买入的股数：{result['shares_at_abandon']}{estimate}")
    high = "放弃线" if abandon is None else _money(abandon)
    low = "S" if stop is None else _money(stop)
    reference = result["manual_stop"]
    if reference is not None:
        shares = result["manual_shares"]
        count = "未知" if shares is None else f"{shares}（受限于{result['manual_binding']}）"
        lines += [
            "系统外买入，规则没有通过",
            f"参考止损（收盘价 − {result['trail_atr']:g} × ATR14）：{_money(reference)}",
            f"按参考止损最多股数：{count}",
        ]
    if result["no_entry_stock"]:
        verdict = "通过" if result["only_signal_missing"] else "不通过"
        lines.append(f"除系统买点外：{verdict}")
    if reference is not None:
        lines.append(f"次日开盘不高于 {_money(reference)}，就不买")
    elif result["leveraged"]:
        lines.append(f"标的开盘高于 {high} 或不高于 {low}，今天不买")
    else:
        lines.append(f"次日开盘高于 {high} 或不高于 {low}，就不买")
    lines.append(f"财报日：{earnings}" if earnings else "财报日未知，请自己查")
    lines += result["notes"]
    if result["command"]:
        lines += ["", "成交后记录（中文占位换成实际成交值）：", result["command"]]
    return "\n".join(lines)


def _breach_name(breach: tuple[str, str | None]) -> str:
    rule, subject = breach
    return RULE_NAMES[rule] + (f"（{subject}）" if subject else "")


def _money(value: float | None) -> str:
    return "未知" if value is None else f"{value:,.2f}"


def _close(
    repository, database_path: Path, symbol: str, session: date, now: datetime
) -> float | None:
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        versions = analytics.query_price_versions(
            (symbol,), start_date=session, end_date=session, cutoff_utc=now
        )
    if versions.empty:
        return None
    latest = versions.sort_values(["fetched_at_utc", "filename"]).tail(1)
    latest = latest.loc[price_quality_mask(latest)]
    return None if latest.empty else float(latest.iloc[0]["close"])
