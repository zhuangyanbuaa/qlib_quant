"""Read-only "today" summary of existing reports and the trade journal.

It creates no signal and recomputes no indicator. Anything that cannot be known is shown as
unknown, never as fine.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from quant_system.decision.journal import _parse_utc, reconstruct_open_positions
from quant_system.domain.clocks import NyseSessionClock

NOTE = (
    "汇总已有报告和本地日线指标，不构成买卖建议。持仓按用户 2026-12-27 的选择使用只上移的移动止损线"
    "（杠杆产品和 `buy_the_dip` 持仓按各自规则）；R1 移动出场规则和大盘开关检验没有通过；"
    "买点规则与随机日期相比没有显示出可靠优势。"
)
UNKNOWN = "未知"
_ACTION_LABELS = {
    "HOLD": "持有",
    "EXIT_STOP": "止损离场",
    "EXIT_TARGET": "目标离场",
    "EXIT_TIME": "到期离场",
    "EXIT_TRAIL": "移动止盈离场",
    "DEFENSIVE_ROTATION": "防御轮换",
    "REVIEW_MISSING_PLAN": "人工复核",
}
_UNVERIFIED = "stop_touched_on_entry_day_unverified"
_EXIT_RULES = {
    "trail": "移动止盈",
    "leveraged": "杠杆产品",
    "core": "指数底仓",
    "buy_the_dip": "抄底规则",
    "cash": "现金类",
}


def load_daily_summary(data_root: Path, session: str, now_utc: datetime) -> dict[str, Any]:
    """Read the files for one report date and apply the display rules."""
    daily_root = data_root / "reports" / "daily"
    date_root = daily_root / session
    skipped: list[str] = []

    def reports(root: Path, pattern: str, valid) -> list[dict[str, Any]]:
        found = []
        for path in sorted(root.glob(pattern)):
            try:
                report = json.loads(path.read_text(encoding="utf-8"))
                valid(report)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                skipped.append(str(path.relative_to(daily_root)))
                continue
            found.append(report)
        return found

    main = _latest(reports(date_root, "*/daily_index.json", _valid_index))
    main_broken = main is None and bool(skipped)
    blocks = [
        digest
        for digest in reports(date_root, "*/digest.json", _valid_digest)
        if digest.get("status") in {"BLOCKED", "FAILED"}
    ]
    check = _latest(reports(date_root, "*/positions.json", _valid_positions))
    risks = [
        risk
        for risk in reports(daily_root, "*/*/portfolio_risk.json", _valid_risk)
        if risk["session"] <= session
    ]
    return build_summary(
        session=session,
        latest_session=NyseSessionClock().latest_completed_session(now_utc).isoformat(),
        main=main,
        main_broken=main_broken,
        block=_latest(blocks),
        check=check,
        journal=read_journal(data_root / "db" / "operations.sqlite"),
        risk=max(risks, key=_risk_key, default=None),
        skipped=skipped,
    )


def build_summary(
    *,
    session: str,
    latest_session: str,
    main: dict[str, Any] | None,
    main_broken: bool,
    block: dict[str, Any] | None,
    check: dict[str, Any] | None,
    journal: dict[str, Any] | None,
    risk: dict[str, Any] | None,
    skipped: list[str],
) -> dict[str, Any]:
    """Pure rules. `journal` is None when the trade journal cannot be read."""
    holding = bool(journal and journal["positions"])
    # with a risk tier an all-cash account still needs its base target
    tiered = bool(journal and risk and risk.get("status") == "SUCCESS" and "tier" in risk)
    # A skipped file could have held anything, so it rules out green.
    broken = sum(
        path.startswith(f"{session}/") and (holding or not path.endswith("portfolio_risk.json"))
        for path in skipped
    )
    # After a run that skipped the check, only a later rerun counts.
    if (
        check
        and main
        and _dict(_dict(main.get("components")).get("positions")).get("status") == "SKIPPED"
        and _generated_at(check) <= _generated_at(main)
    ):
        check = None
    level, messages = _status(
        session, latest_session, main, main_broken, block, check, journal, broken
    )
    red = level == "red"
    return {
        "level": level,
        "messages": messages,
        "note": NOTE,
        "skipped": skipped,
        "positions": _positions_block(check, journal, red),
        "risk": _risk_block(risk, session, latest_session, journal)
        if (holding or tiered) and not red
        else None,
        "reminders": None if red or main is None else _reminders_block(main),
        "trend": None
        if red or main is None
        else _dict(_dict(main.get("digest")).get("trend_scan")),
        "trend_stale": session != latest_session,
        "data_status": None if main is None else _data_status_block(main),
    }


def _status(session, latest_session, main, main_broken, block, check, journal, broken):
    if block and (main is None or _generated_at(block) > _generated_at(main)):
        reasons = "、".join(map(str, block.get("blocked_reasons") or [])) or UNKNOWN
        return "red", [f"{session} 数据阻断，没有结论", f"原因：{reasons}"]
    if main is None:
        return "red", ["日报损坏" if main_broken else f"{session} 没有主日报"]

    yellow = []
    if session < latest_session:
        yellow.append(f"旧报告（{session}），最近收盘是 {latest_session}")
    elif session > latest_session:
        yellow.append(f"所选日期晚于最近收盘日（{latest_session}）")
    if main.get("status") not in {"COMPLETED", "DEGRADED"}:
        yellow.append("主日报状态未知")
    if broken:
        yellow.append(f"有 {broken} 个报告文件损坏，结论可能不完整")
    rows = check["positions"] if check else []
    if action := sum(row.get("recommended_action") != "HOLD" for row in rows):
        yellow.append(f"{action} 个持仓需要处理")
    if unverified := sum(
        row.get("recommended_action") == "HOLD" and bool(_hint(row)) for row in rows
    ):
        yellow.append(f"{unverified} 个持仓待核对")
    if check is None:
        yellow.append("持仓未检查")
    if rows and check["metadata"].get("market_regime") not in ("GREEN", "YELLOW", "RED"):
        yellow.append("市场状态未知，防御轮换未检查")
    if journal is None:
        yellow.append("交易日志不可读")
    elif check and _journal_changed(check, journal):
        yellow.append(
            f"检查后日志有变化，请重跑 `quant decision positions --date {session}`"
            if session == latest_session
            else "检查后日志有变化，下表以当天的检查为主，与现在的日志不同"
        )
    if yellow:
        return "yellow", yellow
    green = "没有需要处理的持仓" if journal["positions"] else "日志里没有持仓"
    if main["status"] == "DEGRADED":
        green += "；数据有缺，见下方“数据状态”"
    return "green", [green]


def _journal_changed(check: dict[str, Any], journal: dict[str, Any]) -> bool:
    recorded = journal["last_recorded_at"]
    if recorded and recorded > _generated_at(check):
        return True
    return {row["symbol"]: row.get("quantity") for row in check["positions"]} != {
        position.symbol: position.quantity for position in journal["positions"]
    }


def _positions_block(check, journal, red: bool) -> dict[str, Any]:
    block: dict[str, Any] = {"message": None, "rows": [], "check": None}
    held = {p.symbol: p for p in journal["positions"]} if journal else {}
    if check and not red:
        block["check"] = {key: check["metadata"].get(key) for key in ("generated_at_utc", "run_id")}
    if journal is None:
        block["message"] = "交易日志不可读"
    elif not held:
        last = journal["last_fill_date"]
        block["message"] = (
            f"交易日志里没有持仓（最后一笔成交 {last}）。"
            "这不等于券商账户为空；如有持仓，请先补录成交。"
            if last
            else "日志为空"
        )
    if red:
        block["rows"] = [
            {
                "代码": p.symbol,
                "股数": p.quantity,
                "成本": _number(p.average_entry_price),
                "止损（已录）": _number(p.stop_price),
            }
            for p in held.values()
        ]
        return block
    checked = check["positions"] if check else []
    block["rows"] = [_checked_row(row) for row in checked]
    seen = {row["symbol"] for row in checked}
    block["rows"] += [
        {
            "代码": p.symbol,
            "股数": p.quantity,
            "成本": _number(p.average_entry_price),
            "现价": UNKNOWN,
            "浮动盈亏 %": UNKNOWN,
            "止损": _number(p.stop_price),
            "处理": "未检查",
            "原因": "",
            "待核对": "",
        }
        for p in held.values()
        if p.symbol not in seen
    ]
    return block


def _checked_row(row: dict[str, Any]) -> dict[str, Any]:
    reason = str(row.get("primary_reason") or "")
    split = reason.startswith("split_since_recorded:")
    # The report fills the price with the cost here, so neither price nor PnL is real.
    no_price = split or reason == "missing_price_bar" or bool(row.get("price_missing"))
    action = row.get("recommended_action")
    stop = _number(row.get("stop_price"))
    if underlying := row.get("stop_symbol"):
        stop = f"{underlying} {_number(row.get('stop_line'))}"
    return {
        "代码": row["symbol"],
        "股数": row.get("quantity"),
        "成本": _number(row.get("average_entry_price")),
        "现价": UNKNOWN if no_price else _number(row.get("current_close")),
        "浮动盈亏 %": UNKNOWN if no_price else _number(row.get("unrealized_return_pct")),
        "止损": f"{stop}（拆股前数值）" if split else stop,
        "处理": f"{_ACTION_LABELS.get(action, UNKNOWN)}（{action}）",
        "原因": reason,
        "待核对": _hint(row),
        "规则": _EXIT_RULES.get(row.get("exit_rule"), UNKNOWN),
        "距止损 %": _number(row.get("stop_distance_pct")),
        "已持有/最长": f"{row.get('sessions_held', UNKNOWN)}/{row.get('max_sessions') or UNKNOWN}",
    }


def _hint(row: dict[str, Any]) -> str:
    hints = []
    if row.get("primary_reason") == _UNVERIFIED:
        hints.append("入场日触及止损，未核实")
    if notes := row.get("notes"):
        hints.append(str(notes))
    if unchecked := row.get("unchecked_sessions"):
        hints.append("未核对交易日：" + "、".join(map(str, unchecked)))
    return "；".join(hints)


def _risk_block(risk, session: str, latest_session: str, journal) -> dict[str, Any]:
    command = "quant portfolio risk" if session == latest_session else None
    if risk is None:
        return {"command": command, "status": None}
    recorded = journal["last_recorded_at"]
    success = risk.get("status") == "SUCCESS"
    # None means unknown; only a successful worksheet with every limit set may say "none".
    violations = risk.get("violations") if success else None
    return {
        "command": command,
        "session": risk["session"],
        "status": risk.get("status") or UNKNOWN,
        # recorded is None for a journal without fills
        "stale": risk["session"] != session
        or (recorded is not None and _risk_key(risk)[1] < recorded),
        "blocked_reasons": [] if success else list(risk.get("blocked_reasons") or []),
        "violations": violations,
        "notes": _risk_notes(violations, risk) if success else ["违规项：未知"],
        "stress_tests": risk.get("stress_tests") if success else None,
    } | ({"tier": risk["tier"]} if success and "tier" in risk else {})


def _risk_notes(violations: list | None, risk: dict[str, Any]) -> list[str]:
    from quant_system.decision.labels import label  # labels imports this module

    unconfigured, assumed = risk.get("unconfigured_rules"), risk.get("assumed_1x")
    notes = [str(label(w)) for w in risk.get("warnings") or []]
    if unconfigured:
        notes.append("未检查（未设置限额）：" + "、".join(map(str, unconfigured)))
    if violations is None or unconfigured is None:
        notes.append("违规项：未知")
    elif not violations and not unconfigured:
        notes.append("无违规项")
    if assumed is None:
        notes.append("按 1 倍估算的代码：未知")
    elif assumed:
        notes.append(
            "以下代码杠杆倍数未知，按 1 倍计算，损失可能被低估：" + "、".join(map(str, assumed))
        )
    return notes


def _reminders_block(main: dict[str, Any]) -> dict[str, Any]:
    summary = _dict(main.get("summary"))
    panic = _dict(main.get("panic_reentry"))
    section: dict[str, Any] = {"status": panic.get("status") or "未生成"}
    if panic.get("status") == "COMPLETED":
        counts = _dict(panic.get("counts"))
        blocked, symbols = counts.get("blocked"), counts.get("symbols")
        if not isinstance(blocked, int) or not isinstance(symbols, int):
            note = f"数据阻断的代码数：{UNKNOWN}"
        else:
            note = f"{blocked}/{symbols} 个代码数据阻断，未检查" if blocked > 0 else None
        section.update(
            triggered=counts.get("with_trigger", UNKNOWN),
            active_total=panic.get("active_total", UNKNOWN),
            blocked_note=note,
        )
    return {
        **{
            name: summary.get(name, UNKNOWN)
            for name in (
                "candidate_count",
                "execution_eligible_candidate_count",
                "research_candidate_count",
                "leverage_attention_count",
            )
        },
        "panic": section,
    }


def _data_status_block(main: dict[str, Any]) -> dict[str, Any]:
    metadata = main["metadata"]
    status = main.get("status") or UNKNOWN
    reasons: list[str] = []
    if status == "DEGRADED":
        digest_health = _dict(_dict(main.get("digest")).get("data_health"))
        news = _dict(_dict(main.get("data_health")).get("news"))
        if news.get("status") == "DEGRADED":
            reasons.append(
                f"新闻数据降级（{news.get('current_symbol_count', UNKNOWN)}/"
                f"{news.get('symbol_count', UNKNOWN)} 个代码为当前数据）"
            )
        context = _dict(digest_health.get("market_context"))
        for key, label in (("cnn_fear_greed", "CNN 恐惧贪婪指数"), ("vix", "VIX")):
            value = _dict(context.get(key))
            if value and value.get("status") != "AVAILABLE":
                reasons.append(f"{label}不可用：{value.get('reason') or UNKNOWN}")
        technical = _dict(digest_health.get("technical"))
        if technical.get("unavailable_market"):
            reasons.append("大盘技术分缺数")
        for key, label in (("unavailable_sectors", "板块"), ("unavailable_stocks", "个股")):
            if technical.get(key):
                reasons.append(f"{label}缺数：{technical[key]} 个")
        if not reasons:
            reasons = ["原因未知"]
    return {
        "status": status,
        "degraded_reasons": reasons,
        "market_regime": _dict(main.get("summary")).get("market_regime", UNKNOWN),
        **{
            name: metadata.get(name, UNKNOWN)
            for name in (
                "signal_session",
                "price_cutoff_utc",
                "earliest_order_session",
                "generated_at_utc",
                "run_id",
            )
        },
    }


def read_journal(database_path: Path) -> dict[str, Any] | None:
    """Read fills without OperationsRegistry, which would create the database and tables."""
    try:
        uri = database_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            connection.row_factory = sqlite3.Row
            fills = [dict(row) for row in connection.execute("SELECT * FROM fills_manual")]
        positions = reconstruct_open_positions(fills)
        filled = [_parse_utc(str(row["fill_time_utc"])) for row in fills]
        recorded = [_parse_utc(str(row["created_at_utc"])) for row in fills]
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, ArithmeticError):
        return None
    new_york = ZoneInfo("America/New_York")
    return {
        "positions": positions,
        "last_fill_date": max(filled).astimezone(new_york).date().isoformat() if fills else None,
        "last_recorded_at": max(recorded, default=None),
    }


def _latest(reports: list[dict[str, Any]]) -> dict[str, Any] | None:
    return max(reports, key=_generated_at, default=None)


def _generated_at(report: dict[str, Any]) -> datetime:
    return _parse_utc(report["metadata"]["generated_at_utc"])


def _require(value: Any, kind: type) -> None:
    if not isinstance(value, kind):
        raise TypeError(f"expected {kind.__name__}")


def _valid_index(report: dict[str, Any]) -> None:
    _generated_at(report)
    _require(report.get("status", ""), str)


def _valid_digest(report: dict[str, Any]) -> None:
    _generated_at(report)
    _require(report["status"], str)
    _require(report.get("blocked_reasons", []), list)


def _valid_positions(report: dict[str, Any]) -> None:
    _generated_at(report)
    _require(report["positions"], list)
    for row in report["positions"]:
        _require(row["symbol"], str)
        _require(row["recommended_action"], str)
        _require(row.get("unchecked_sessions", []), list)


def _valid_risk(report: dict[str, Any]) -> None:
    date.fromisoformat(report["session"])
    _risk_key(report)
    _require(report.get("status", ""), str)
    for key in (
        "blocked_reasons",
        "violations",
        "unconfigured_rules",
        "assumed_1x",
        "stress_tests",
        "warnings",
    ):
        _require(report.get(key, []), list)
    _require(report.get("tier", {}), dict)


def _risk_key(report: dict[str, Any]) -> tuple[str, datetime]:
    return str(report["session"]), _parse_utc(report["data_cutoff_utc"])


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: Any) -> str:
    return f"{value:,.2f}" if isinstance(value, int | float) else UNKNOWN
