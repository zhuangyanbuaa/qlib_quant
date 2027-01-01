# ruff: noqa: RUF001, RUF003
"""Current-portfolio risk worksheet built from the manual journal, cash, and latest prices."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, field_validator

from quant_system.decision.holding_exits import CASH_SYMBOLS
from quant_system.decision.journal import (
    _parse_utc,
    is_core,
    reconstruct_open_positions,
    recorded_date_ny,
    split_since_recorded,
)
from quant_system.decision.labels import label, tier_lines
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.point_in_time import build_point_in_time_features
from quant_system.quality.prices import (
    PriceDataBlocked,
    price_quality_mask,
    require_critical_prices,
    split_basis_mismatches,
)
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.buy_the_dip import BuyTheDipStrategy
from quant_system.strategy.config import (
    BuyTheDipConfig,
    RiskTier,
    RiskTiersConfig,
    load_risk_tiers,
)
from quant_system.strategy.leverage_overlay import LeverageOverlayUniverseConfig

PCT_RULES = (
    "max_underlying_exposure_pct",
    "max_leveraged_product_pct",
    "max_single_position_pct",
    "min_cash_pct",
)
NY = ZoneInfo("America/New_York")
TOLERANCE = 1e-9  # a ratio exactly at its limit is allowed despite float error
ADJUSTED_PRICE_NOTE = "股息复权价，可能与券商图表略有差异"
HISTORY_CALENDAR_DAYS = 450
CASH_STALE_DAYS = 7


class LeverageOverride(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    underlying: str
    multiplier: float

    @field_validator("underlying")
    @classmethod
    def normalize_underlying(cls, value: str) -> str:
        value = value.strip().upper()
        if not value:
            raise ValueError("underlying must not be empty")
        return value

    @field_validator("multiplier")
    @classmethod
    def positive_finite(cls, value: float) -> float:
        if not math.isfinite(value) or value <= 0:
            raise ValueError("multiplier must be finite and positive")
        return value


class RiskLimits(BaseModel):
    """User-owned limits; a null limit means the rule is not checked."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    max_underlying_exposure_pct: float | None = None
    max_leveraged_product_pct: float | None = None
    max_single_position_pct: float | None = None
    min_cash_pct: float | None = None
    stress_shocks: tuple[float, ...] = (-0.05, -0.10, -0.15)
    leverage_overrides: dict[str, LeverageOverride] = {}

    @field_validator(*PCT_RULES)
    @classmethod
    def pct_in_range(cls, value: float | None) -> float | None:
        if value is not None and not 0 < value <= 1:
            raise ValueError("pct limit must be in (0, 1]")
        return value

    @field_validator("stress_shocks")
    @classmethod
    def shocks_in_range(cls, value: tuple[float, ...]) -> tuple[float, ...]:
        if not value or any(not -1 < shock < 0 for shock in value):
            raise ValueError("stress_shocks must be non-empty and each within (-1, 0)")
        return value


def load_risk_limits(path: Path) -> RiskLimits:
    payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict):
        raise ValueError(f"risk limits must be a mapping: {path}")
    return RiskLimits.model_validate(payload)


def leverage_map(
    universe: LeverageOverlayUniverseConfig, limits: RiskLimits
) -> tuple[dict[str, tuple[str, float]], set[str]]:
    """Return product -> (underlying, multiplier) and the set of symbols with a known basis."""
    mapping: dict[str, tuple[str, float]] = {}
    known: set[str] = set()
    for pair in universe.pairs:
        known.add(pair.underlying_symbol)
        match = re.search(r"_(\d+)x", pair.product_type)
        if not pair.leveraged_etf_symbol or not match:
            continue
        for product in (pair.leveraged_etf_symbol, *pair.alternative_leveraged_etfs):
            mapping[product] = (pair.underlying_symbol, float(match.group(1)))
    for product, override in limits.leverage_overrides.items():
        mapping[product.upper()] = (override.underlying.upper(), override.multiplier)
        known.add(override.underlying.upper())
    return mapping, known


def active_tier(tiers: RiskTiersConfig) -> RiskTier | None:
    return getattr(tiers.tiers, tiers.active_tier) if tiers.active_tier else None


def _strict_entry(record: dict[str, Any] | None, symbol: str, current: str) -> bool:
    """Whether a signal log record proves a BUY was made on an accepted current-rules entry."""
    wanted = ("trend_pullback", "entry", symbol)
    if not record or (record["strategy"], record["signal_kind"], record["symbol"]) != wanted:
        return False
    try:
        payload = json.loads(record["payload_json"])
        gate, decision = payload.get("gate"), payload.get("decision")
    except (ValueError, TypeError, AttributeError):
        return False
    if decision != "accepted":
        return False
    return gate == "strict" or (gate is None and record["rule_version"] == current)


def tradable_price_symbols(
    mapping: dict[str, tuple[str, float]], held: Iterable[str], *, exclude: Iterable[str] = ()
) -> tuple[str, ...]:
    """Leveraged products and underlyings, cash ETFs, and holdings, minus those already fetched."""
    held = {symbol.upper() for symbol in held}  # mapped underlyings are already in mapping
    wanted = {*CASH_SYMBOLS, *mapping, *(u for u, _ in mapping.values()), *held}
    return tuple(sorted(wanted - {symbol.upper() for symbol in exclude}))


def run_portfolio_risk_workflow(
    *,
    repository: ParquetRepository,
    database_path: Path,
    operations_database_path: Path,
    limits: RiskLimits,
    leverage_universe: LeverageOverlayUniverseConfig,
    strategy_config: BuyTheDipConfig,
    portfolio_cash: float | None,
    portfolio_cash_as_of: date | None,
    now: datetime | None = None,
    run_id: UUID | None = None,
    tiers: RiskTiersConfig | None = None,
) -> dict[str, Any]:
    """Compute current portfolio risk; any blocking condition returns no risk conclusions."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    clock = NyseSessionClock()
    session = clock.latest_completed_session(now)
    with OperationsRegistry(operations_database_path) as registry:
        fills = registry.manual_fills()
        tiers = tiers or load_risk_tiers()
        tier = active_tier(tiers)
        signals = {row["log_id"]: row for row in registry.signal_log()} if tier else {}
    positions = reconstruct_open_positions(fills)
    mapping, known_basis = leverage_map(leverage_universe, limits)
    basis = {p.symbol: mapping.get(p.symbol, (p.symbol, 1.0)) for p in positions}
    underlyings = {underlying for underlying, _ in basis.values()}
    symbols = tuple(sorted({*basis, *underlyings, "SPY", "QQQ", "SOXX"}))

    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        versions = analytics.query_price_versions(
            symbols,
            start_date=min(
                [
                    session - timedelta(days=HISTORY_CALENDAR_DAYS),
                    *(recorded_date_ny(p) for p in positions),
                    # the fill date, for splits between a fill and its journal entry
                    *(p.entry_time_utc.astimezone(NY).date() for p in positions),
                ]
            ),
            end_date=session,
            cutoff_utc=now,
        )
    latest = (
        versions.sort_values(["fetched_at_utc", "filename"])
        .drop_duplicates(["symbol", "session_date_ny"], keep="last")
        .sort_values(["symbol", "session_date_ny"])
        .reset_index(drop=True)
        if not versions.empty
        else versions
    )

    blocked: list[str] = []
    try:
        # available_at is dropped: revisions are available at fetch time (after the session
        # cutoff) but the query above already enforced cutoff = now.
        require_critical_prices(
            latest.drop(columns=["available_at_utc"], errors="ignore"), session=session
        )
    except PriceDataBlocked as error:
        blocked.extend(error.report["blocked_reasons"])
    sessions = pd.to_datetime(latest["session_date_ny"]).dt.date if not latest.empty else None
    today = latest.loc[sessions == session] if not latest.empty else latest
    today = today.loc[price_quality_mask(today)] if not today.empty else today
    bars = {str(row["symbol"]): row for _, row in today.iterrows()}
    for symbol in basis:
        if symbol not in bars:
            blocked.append(f"position_price_unreliable:{symbol}:{session}")
    relevant = (
        latest.loc[latest["symbol"].isin({*basis, *underlyings})] if not latest.empty else latest
    )
    for symbol, split_session in split_basis_mismatches(
        relevant, as_of=session, clock=clock
    ).items():
        blocked.append(f"split_basis_mismatch:{symbol}:{split_session}")
    warnings: list[str] = []
    for position in positions:
        if split_session := split_since_recorded(position, latest, as_of=session):
            blocked.append(f"split_since_recorded:{position.symbol}:{split_session}")
            continue
        # not blocking: the fill may well have been entered in post-split shares
        as_filled = replace(position, first_recorded_at_utc=None)
        if split_session := split_since_recorded(as_filled, latest, as_of=session):
            warnings.append(f"split_since_fill:{position.symbol}:{split_session}")
    filled = [(str(f["symbol"]).upper(), _parse_utc(str(f["fill_time_utc"]))) for f in fills]
    blocked.extend(
        dict.fromkeys(
            f"future_fill:{symbol}:{at.astimezone(NY).date()}" for symbol, at in filled if at > now
        )
    )
    if portfolio_cash_as_of and (now.astimezone(NY).date() - portfolio_cash_as_of).days > (
        CASH_STALE_DAYS
    ):
        warnings.append(f"cash_as_of_stale:{portfolio_cash_as_of}")
    if portfolio_cash is None or portfolio_cash_as_of is None:
        blocked.append("portfolio_cash_not_configured")
    elif not math.isfinite(portfolio_cash):
        blocked.append("portfolio_cash_not_finite")

    report: dict[str, Any] = {
        "status": "BLOCKED" if blocked else "SUCCESS",
        "run_id": str(run_id or uuid4()),
        "session": session.isoformat(),
        "data_cutoff_utc": now.isoformat(),
        "blocked_reasons": blocked,
        "warnings": warnings,
    }
    if blocked:
        return report

    cash, cash_note = _adjusted_cash(fills, portfolio_cash, portfolio_cash_as_of)
    rows = []
    if tier:  # imported here: trend_scan imports this module
        from quant_system.decision.trend_scan import rule_version

        current_version = rule_version()
    for position in positions:
        close = float(bars[position.symbol]["close"])
        market_value = close * position.quantity
        underlying, multiplier = basis[position.symbol]
        rows.append(
            {
                "symbol": position.symbol,
                "quantity": position.quantity,
                "close": close,
                "market_value": market_value,
                "cost_basis": position.cost_basis,
                "unrealized_pnl": market_value - position.cost_basis,
                "unrealized_pnl_pct": (market_value - position.cost_basis) / position.cost_basis,
                "underlying": underlying,
                "multiplier": multiplier,
            }
        )
        if tier:
            core = is_core(position)
            rows[-1]["core"] = core
            rows[-1]["loose"] = (
                not core
                and multiplier == 1
                and position.symbol not in CASH_SYMBOLS
                and not all(
                    _strict_entry(signals.get(i), position.symbol, current_version)
                    for i in position.signal_ids
                )
            )
    equity = cash + sum(row["market_value"] for row in rows)
    if equity <= 0:
        report.update(status="BLOCKED", blocked_reasons=["non_positive_equity"])
        return report
    summary, underlying_rows, violations = limit_state(limits, rows, cash, tier)
    summary.update(cash_note)

    # shortcut: 线性一日近似、无 beta，需要时再加 beta
    stress = []
    for shock in limits.stress_shocks:
        by_underlying: dict[str, float] = {}
        for row in rows:
            if row["symbol"] in CASH_SYMBOLS:
                continue
            product_move = min(1.0, -shock * row["multiplier"])  # loss capped at market value
            by_underlying[row["underlying"]] = (
                by_underlying.get(row["underlying"], 0.0) - row["market_value"] * product_move
            )
        total = sum(by_underlying.values())
        stress.append(
            {
                "shock": shock,
                "loss_by_underlying": dict(sorted(by_underlying.items())),
                "total_loss": total,
                "total_loss_pct_of_equity": total / equity,
            }
        )

    level_symbols = sorted({*basis, *underlyings, "QQQ", "SOXX"})
    valid = latest.loc[price_quality_mask(latest)]
    valid = valid.loc[pd.to_datetime(valid["session_date_ny"]).dt.date <= session]
    levels = [
        _key_levels(symbol, valid.loc[valid["symbol"] == symbol], session, clock)
        for symbol in level_symbols
        if symbol in set(valid["symbol"])
    ]
    features = build_point_in_time_features(versions, benchmark_symbol="QQQ", clock=clock)
    annotated = BuyTheDipStrategy(strategy_config.strategy).annotate(features)
    qqq = annotated.loc[
        (annotated["symbol"] == "QQQ") & (annotated["session_date_ny"].dt.date == session)
    ]
    report.update(
        summary=summary,
        positions=rows,
        underlying_exposure=underlying_rows,
        stress_tests=stress,
        key_levels=levels,
        key_levels_note=ADJUSTED_PRICE_NOTE,
        market_regime={"symbol": "QQQ", "regime": str(qqq.iloc[-1]["market_regime"])},
        corporate_actions=_corporate_actions(latest, session, clock),
        violations=violations,
        unconfigured_rules=[
            name
            for name in PCT_RULES
            if getattr(limits, name) is None and not (tier and name == "min_cash_pct")
        ],
        assumed_1x=sorted(
            s
            for s in basis
            if s not in mapping and s not in known_basis and s not in CASH_SYMBOLS
        ),
        leverage_basis={s: {"underlying": u, "multiplier": m} for s, (u, m) in basis.items()},
    )
    if tier:
        report["active_tier"] = tiers.active_tier
        report["tier"] = tier_block(tiers.active_tier, tier, rows, summary)
    return report


def tier_block(
    name: str, tier: RiskTier, rows: list[dict[str, Any]], summary: dict[str, Any]
) -> dict[str, Any]:
    """Display figures of the active tier: base target against actual, and the stock limits.

    The base target splits what the stocks leave (equity - sleeve); its cash share is compared
    with cash plus cash ETFs.
    """
    equity = summary["equity"]
    stocks = [r for r in rows if r["symbol"] not in CASH_SYMBOLS and not r.get("core")]
    sleeve = sum(r["market_value"] for r in stocks)

    def used(held: list[dict[str, Any]], cap: float) -> dict[str, Any]:
        value = sum(r["market_value"] for r in held)
        return {
            "used": value,
            "used_pct": value / equity,
            "cap_pct": cap,
            "over": value / equity > cap + TOLERANCE,
        }

    weights = tier.base.model_dump()
    held = {r["symbol"]: r["market_value"] for r in rows if r.get("core")}
    # a core holding outside this tier's base has target 0
    parts = [(s, w, held.get(s, 0.0)) for s, w in weights.items() if w or s in held]
    cash = summary["cash"] + summary["cash_equivalents"]
    parts.append(("cash", 1 - sum(weights.values()), cash))
    base = []
    for symbol, weight, actual in parts:
        target = max(equity - sleeve, 0.0) * weight
        base.append(
            {
                "symbol": symbol,
                "target": target,
                "target_pct": target / equity,
                "actual": actual,
                "actual_pct": actual / equity,
                "difference": actual - target,
            }
        )
    count = sum(r["multiplier"] == 1 for r in stocks)  # as pretrade counts names
    block = {
        "active_tier": name,
        "base": base,
        "stocks": used(stocks, tier.stock_cap),
        "names": {"used": count, "max": tier.max_names, "over": count > tier.max_names},
    }
    if tier.loose_total_cap is not None:
        block["loose"] = used([r for r in stocks if r.get("loose")], tier.loose_total_cap)
    return block


def _adjusted_cash(
    fills: list[dict[str, Any]], cash: float, as_of: date
) -> tuple[float, dict[str, Any]]:
    adjustment = 0.0
    counted = 0
    for fill in fills:
        filled = datetime.fromisoformat(str(fill["fill_time_utc"]).replace("Z", "+00:00"))
        if filled.tzinfo is None:
            filled = filled.replace(tzinfo=UTC)
        if filled.astimezone(NY).date() <= as_of:
            continue
        amount = int(fill["quantity"]) * float(fill["price"])
        commission = float(fill["commission"])
        adjustment += (-amount if str(fill["side"]).upper() == "BUY" else amount) - commission
        counted += 1
    return cash + adjustment, {
        "configured_cash": cash,
        "cash_as_of": as_of.isoformat(),
        "cash_adjustment_from_fills": adjustment,
        "cash_adjustment_fill_count": counted,
    }


def limit_state(
    limits: RiskLimits,
    rows: list[dict[str, Any]],
    cash: float,
    tier: RiskTier | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """(summary, underlying rows, violations) of holdings plus cash; sets each row's weight.

    Cash ETFs count as cash: no exposure and no single-position cap. Equity must be positive.
    With a risk tier, rows marked `core` have no exposure or single-position cap either, and the
    tier's stock limits (rows marked `loose` for the loose one) replace the minimum cash.
    """
    equity = cash + sum(row["market_value"] for row in rows)
    exposure: dict[str, float] = {}
    leveraged = equivalents = 0.0
    for row in rows:
        row["weight"] = row["market_value"] / equity
        if row["symbol"] in CASH_SYMBOLS:
            equivalents += row["market_value"]
            continue
        if tier and row.get("core"):
            continue
        exposure[row["underlying"]] = (
            exposure.get(row["underlying"], 0.0) + row["market_value"] * row["multiplier"]
        )
        if row["multiplier"] > 1:
            leveraged += row["market_value"]
    summary = {
        "equity": equity,
        "cash": cash,
        "cash_equivalents": equivalents,
        "cash_pct": (cash + equivalents) / equity,
        "leveraged_product_pct": leveraged / equity,
    }
    underlying_rows = [
        {"underlying": name, "direction_exposure": value, "pct_of_equity": value / equity}
        for name, value in sorted(exposure.items())
    ]
    return summary, underlying_rows, _violations(limits, rows, underlying_rows, summary, tier)


def _violations(
    limits: RiskLimits,
    rows: list[dict[str, Any]],
    underlying_rows: list[dict[str, Any]],
    summary: dict[str, Any],
    tier: RiskTier | None,
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def over(rule: str, actual: float, subject: str | None = None) -> None:
        limit = getattr(limits, rule)
        if limit is not None and actual > limit + TOLERANCE:
            found.append({"rule": rule, "subject": subject, "limit": limit, "actual": actual})

    for row in underlying_rows:
        over("max_underlying_exposure_pct", row["pct_of_equity"], row["underlying"])
    over("max_leveraged_product_pct", summary["leveraged_product_pct"])
    for row in rows:
        if row["symbol"] not in CASH_SYMBOLS and not (tier and row.get("core")):
            over("max_single_position_pct", row["weight"], row["symbol"])
    if tier:
        stocks = [r for r in rows if r["symbol"] not in CASH_SYMBOLS and not r.get("core")]
        for rule, limit, held in (
            ("stock_cap", tier.stock_cap, stocks),
            ("loose_total_cap", tier.loose_total_cap, [r for r in stocks if r.get("loose")]),
        ):
            actual = sum(r["market_value"] for r in held) / summary["equity"]
            if limit is not None and actual > limit + TOLERANCE:
                found.append({"rule": rule, "subject": None, "limit": limit, "actual": actual})
    elif limits.min_cash_pct is not None and summary["cash_pct"] < limits.min_cash_pct - TOLERANCE:
        found.append(
            {
                "rule": "min_cash_pct",
                "subject": None,
                "limit": limits.min_cash_pct,
                "actual": summary["cash_pct"],
            }
        )
    return found


def _key_levels(
    symbol: str, bars: pd.DataFrame, session: date, clock: NyseSessionClock
) -> dict[str, Any]:
    close, high, low = bars["close"], bars["high"], bars["low"]
    dates = pd.to_datetime(bars["session_date_ny"]).dt.date.reset_index(drop=True)
    last = dates.iloc[-1]

    def tail(series: pd.Series, n: int, how: str) -> float | None:
        if len(series) < n:
            return None
        # Gaps or dropped bad bars stretch the window beyond n NYSE sessions: no approximation.
        if len(clock.calendar.sessions_in_range(dates.iloc[-n], last)) != n:
            return None
        return float(getattr(series.tail(n), how)())

    return {
        "symbol": symbol,
        "last_session": str(last),
        "stale": last < session,
        "close": float(close.iloc[-1]),
        "prev_close": float(close.iloc[-2]) if len(close) > 1 else None,
        "high20": tail(high, 20, "max"),
        "low20": tail(low, 20, "min"),
        "high252": tail(high, 252, "max"),
        "low252": tail(low, 252, "min"),
        "ma20": tail(close, 20, "mean"),
        "ma50": tail(close, 50, "mean"),
        "ma200": tail(close, 200, "mean"),
    }


def _corporate_actions(latest: pd.DataFrame, session: date, clock: NyseSessionClock) -> list:
    start = clock.calendar.sessions_in_range(session - timedelta(days=30), session)[-10].date()
    frame = latest.assign(_session=pd.to_datetime(latest["session_date_ny"]).dt.date)
    frame = frame.loc[(frame["_session"] >= start) & (frame["_session"] <= session)]
    revised = frame["quality_flags"].map(lambda flags: "provider_revision" in list(flags))
    return [
        {
            "symbol": str(row["symbol"]),
            "session": row["_session"].isoformat(),
            "split_factor": float(row["split_factor"]),
            "provider_revision": bool(is_revised),
        }
        for (_, row), is_revised in zip(frame.iterrows(), revised.loc[frame.index], strict=True)
        if row["split_factor"] != 1.0 or is_revised
    ]


def write_portfolio_risk_report(report: dict[str, Any], *, report_root: Path) -> tuple[Path, Path]:
    """Write JSON and Markdown under <report_root>/<session>/<run_id>/."""
    directory = report_root / report["session"] / report["run_id"]
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "portfolio_risk.json"
    markdown_path = directory / "portfolio_risk.md"
    json_path.write_text(
        json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    markdown_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, markdown_path


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.2f}%"


def _num(value: float | None) -> str:
    return "-" if value is None else f"{value:,.2f}"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    return [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
        *("| " + " | ".join(row) + " |" for row in rows),
        "",
    ]


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# 持仓风险底稿 — {report['session']}",
        "",
        f"- 状态：`{report['status']}`",
        f"- 最近已完成交易日：`{report['session']}`",
        f"- 数据截止（UTC）：`{report['data_cutoff_utc']}`",
        f"- Run ID：`{report['run_id']}`",
        *(f"- 警告：{label(w)}" for w in report.get("warnings", [])),
        "",
        "## 阻断原因与违规项",
        "",
    ]
    if report["status"] == "BLOCKED":
        lines += [f"- **阻断**：`{reason}`" for reason in report["blocked_reasons"]]
        lines += ["", "存在阻断原因，不输出风险结论。", ""]
        return "\n".join(lines)
    lines += ["### 违规项", ""]
    violations = report["violations"]
    lines += (
        _table(
            ["规则", "对象", "上限/下限", "实际"],
            [
                [v["rule"], v["subject"] or "-", _pct(v["limit"]), _pct(v["actual"])]
                for v in violations
            ],
        )
        if violations
        else ["无违规项。", ""]
    )
    lines += [
        "### 未配置的规则（不检查）",
        "",
        *(
            [f"- **{name}**" for name in report["unconfigured_rules"]]
            if report["unconfigured_rules"]
            else ["无。"]
        ),
        "",
        "### 按 1 倍估算的标的（assumed_1x，杠杆倍数未知）",
        "",
        *([f"- **{name}**" for name in report["assumed_1x"]] if report["assumed_1x"] else ["无。"]),
        "",
    ]
    if tier := report.get("tier"):
        lines += ["## 档位", "", *(f"- {line}" for line in tier_lines(tier)), ""]
    summary = report["summary"]
    lines += ["## 汇总", ""]
    lines += _table(
        ["项目", "数值"],
        [
            ["总资产 equity", _num(summary["equity"])],
            ["现金（含 as-of 之后 fill 调整）", _num(summary["cash"])],
            ["现金类持仓（SGOV/BIL）", _num(summary["cash_equivalents"])],
            ["现金占比（含现金类）", _pct(summary["cash_pct"])],
            ["杠杆产品占比", _pct(summary["leveraged_product_pct"])],
            ["配置现金 / as-of", f"{_num(summary['configured_cash'])} / {summary['cash_as_of']}"],
            [
                "as-of 之后 fill 调整额（笔数）",
                f"{_num(summary['cash_adjustment_from_fills'])}"
                f"（{summary['cash_adjustment_fill_count']}）",
            ],
        ],
    )
    lines += ["## 持仓", ""]
    lines += _table(
        [
            "Symbol",
            "数量",
            "收盘价",
            "市值",
            "成本",
            "浮盈亏",
            "浮盈亏%",
            "占总资产",
            "Underlying",
            "倍数",
        ],
        [
            [
                r["symbol"],
                str(r["quantity"]),
                _num(r["close"]),
                _num(r["market_value"]),
                _num(r["cost_basis"]),
                _num(r["unrealized_pnl"]),
                _pct(r["unrealized_pnl_pct"]),
                _pct(r["weight"]),
                r["underlying"],
                f"{r['multiplier']:g}x",
            ]
            for r in report["positions"]
        ],
    )
    lines += ["## 标的方向敞口", ""]
    lines += _table(
        ["Underlying", "方向敞口", "占总资产"],
        [
            [r["underlying"], _num(r["direction_exposure"]), _pct(r["pct_of_equity"])]
            for r in report["underlying_exposure"]
        ],
    )
    lines += ["## 压力测试（线性一日近似、无 beta；单一持仓损失以市值为上限）", ""]
    names = sorted({n for s in report["stress_tests"] for n in s["loss_by_underlying"]})
    lines += _table(
        ["冲击", *names, "合计", "合计占总资产"],
        [
            [
                _pct(s["shock"]),
                *(_num(s["loss_by_underlying"].get(n)) for n in names),
                _num(s["total_loss"]),
                _pct(s["total_loss_pct_of_equity"]),
            ]
            for s in report["stress_tests"]
        ],
    )
    lines += [f"## 关键价位（{report['key_levels_note']}）", ""]
    lines += _table(
        [
            "Symbol",
            "最近交易日",
            "收盘",
            "前收",
            "20日高",
            "20日低",
            "252日高",
            "252日低",
            "MA20",
            "MA50",
            "MA200",
        ],
        [
            [
                k["symbol"],
                f"**{k['last_session']}（过期）**" if k["stale"] else k["last_session"],
                *(
                    _num(k[f])
                    for f in (
                        "close",
                        "prev_close",
                        "high20",
                        "low20",
                        "high252",
                        "low252",
                        "ma20",
                        "ma50",
                        "ma200",
                    )
                ),
            ]
            for k in report["key_levels"]
        ],
    )
    lines += [
        "说明：不支持反向产品（按多头计入）；浮盈亏不含佣金；"
        "关键价位为 null/“-” 表示窗口内有缺口或数据不足。",
        "",
    ]
    regime = report["market_regime"]
    lines += ["## 市场状态", "", f"- {regime['symbol']} regime：`{regime['regime']}`", ""]
    lines += ["## 公司行动（最近 10 个交易日）", ""]
    actions = report["corporate_actions"]
    lines += (
        _table(
            ["Symbol", "交易日", "split_factor", "provider_revision"],
            [
                [a["symbol"], a["session"], f"{a['split_factor']:g}", str(a["provider_revision"])]
                for a in actions
            ],
        )
        if actions
        else ["无。", ""]
    )
    return "\n".join(lines)
