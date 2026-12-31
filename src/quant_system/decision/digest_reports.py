"""Versioned digest artifacts and atomic, ordered daily reading entries."""

# ruff: noqa: RUF001

import fcntl
import hashlib
import html
import json
import os
import re
import tempfile
from collections import Counter
from datetime import UTC, date, datetime
from math import isfinite
from pathlib import Path
from urllib.parse import quote
from uuid import UUID

from quant_system.decision.daily_summary import _ACTION_LABELS
from quant_system.decision.digest import DailyDigest
from quant_system.decision.labels import (
    GATE_NAMES,
    INDEX_PRODUCTS,
    RULE_FAILURES,
    TIER_NAMES,
    TRIGGER_NOTE,
    TRIGGERS,
    dropped_text,
    label,
    no_result_texts,
    panic_label,
    strength_text,
    trend_problem,
)
from quant_system.domain.clocks import NyseSessionClock

SCORE_NOTE = "技术分表示趋势修复程度，不是胜率或收益率；进场资格由原有策略与有效门禁决定。"
ENTRY_LABELS = {
    "GATE_PASSED": "本次门禁通过",
    "PENDING_NEWS": "待新闻审核",
    "PENDING_GATE": "待盘中确认",
    "PENDING_REVIEW": "待人工核验",
    "NOT_CANDIDATE": "规则未通过",
    "VETOED": "风险否决",
    "EXPIRED": "订单日已过期",
    "UNAVAILABLE": "无法评估",
    "INACTIVE": "不在有效范围",
    "PENDING_VERIFICATION": "标识待核验",
}
METRIC_LABELS = {
    "trend_state": "趋势状态",
    "return_5d": "5日动量",
    "return_20d": "20日动量",
    "relative_return_20d": "20日相对强弱",
    "above_ma20": "站上20日均线",
    "above_ma50": "站上50日均线",
    "ma20_slope_5d": "20日均线斜率",
    "reclaimed_previous_high": "突破前日高点",
    "rsi14": "RSI恢复",
    "drawdown_20d": "20日回撤惩罚",
    "drawdown_60d": "60日回撤惩罚",
    "down_day_ratio_20d": "连续下跌惩罚",
}

# Display names for the repository's internal watchlist theme identifiers.
THEME_LABELS = {
    "ai_hardware": "AI 硬件",
    "ai_software": "AI 软件",
    "ai_infrastructure": "AI 基础设施",
    "speculative_satellite": "高风险卫星关注池",
    "exclude_or_review": "排除或核验观察池",
    "ai_chips": "AI 芯片",
    "ai_platform_software": "AI 平台软件",
    "consumer_hardware_auto_platforms": "消费硬件与汽车",
    "crypto_beta": "加密资产相关",
    "crypto_compute_power": "加密算力与能源",
    "data_center_buildout": "数据中心建设",
    "data_center_compute": "数据中心计算",
    "data_center_power_cooling": "数据中心供电与散热",
    "defensive_financials": "防御金融",
    "defensive_healthcare": "防御医疗",
    "defensive_staples": "防御消费",
    "defensive_utilities": "防御公用事业",
    "edge_connectivity_semiconductors": "边缘连接半导体",
    "electrical_infrastructure_adr_review": "电气基建 ADR 核验",
    "high_beta_fintech": "高波动金融科技",
    "internet_consumer_platforms": "互联网消费平台",
    "internet_software_platforms": "互联网软件平台",
    "memory_storage": "存储芯片",
    "networking_optical": "网络与光通信",
    "power_analog_semiconductors": "功率与模拟芯片",
    "semiconductor_design_eda": "芯片设计与 EDA",
    "semiconductor_supply_chain": "半导体供应链",
    "space_satellite_technology": "太空与卫星",
    "uranium_nuclear_power": "铀与核电",
}


def sector_name(sector):
    return THEME_LABELS.get(sector.name, sector.name)


def _cell(value):
    if value is None:
        return "—"
    return (
        html.escape(str(value), quote=False)
        .replace("|", "&#124;")
        .replace("\n", " ")
        .replace("`", "&#96;")
    )


def _number(value):
    return "—" if value is None else f"{value:g}"


def _score(value):
    if value.value is None:
        return "暂不可用"
    return f"{value.value:g}" + ("（旧值）" if value.status == "STALE" else "")


def _points(value):
    return _score(value) + ("/100" if value.value is not None else "")


def _provenance(value):
    if not value.provenance:
        return []
    return [
        "",
        "输入来源与时点：",
        "```json",
        json.dumps(value.provenance, ensure_ascii=False, indent=2),
        "```",
        "",
    ]


def _link(path, base_dir, label):
    relative = os.path.relpath(Path(path).resolve(), Path(base_dir).resolve())
    return f"[{_cell(label)}]({quote(relative, safe='/.-_')})"


def _regime_reason(inputs):
    numbers = [inputs.get(k) for k in ("close", "ma200", "ma50_slope20", "ma50_slope20_floor")]
    if not all(isinstance(n, int | float) and isfinite(n) for n in numbers):
        return "原因数据缺失"
    close, ma200, slope, floor = numbers
    symbol = inputs.get("symbol", "基准")
    if close <= ma200:
        word = "低于" if close < ma200 else "不高于"
        return (
            f"{symbol} 收盘 {close:.2f}，{word} 200 日均线 {ma200:.2f}"
            f"（差 {(ma200 - close) / ma200:.1%}）"
        )
    if slope < floor:
        return (
            f"{symbol} 收盘在 200 日均线上方，但 50 日均线 20 日斜率 "
            f"{slope:.2%} 低于下限 {floor:.2%}"
        )
    return "原因数据缺失"


def _can_buy(value, assessed):
    if value.status in {"BLOCKED", "FAILED"}:
        return "数据异常，暂停入场建议"
    if value.entry_candidates:
        return f"有 {len(value.entry_candidates)} 个通过本次门禁，按计划和有效期人工复核"
    if value.pending_candidates:
        return f"先别下单：{len(value.pending_candidates)} 个待确认"
    # High news risk vetoes any stock; only real candidates say something about buying.
    counts = Counter(s.entry_status for s in value.stocks if s.rule_checks.get("is_candidate"))
    stopped = [
        f"{counts[status]} 个{text}"
        for status, text in (("VETOED", "被风险否决"), ("EXPIRED", "订单日已过期"))
        if counts[status]
    ]
    if stopped:
        return "、".join(stopped)
    if not assessed:
        return "不能判断：没有完成评估的股票"
    if value.market.regime == "UNKNOWN":
        return "不能判断：市场状态未知"
    if value.market.regime == "RED":
        return "不能。市场红灯：" + _regime_reason(value.market.regime_inputs)
    return "没有符合条件的股票"


def _position_lines(value):
    checked = value.positions
    if not checked:
        return ["持仓：未检查"]
    # A revision repeats the parent's check, so say when it was made.
    stamp = (
        ""
        if value.metadata.get("publication_kind", "daily") == "daily"
        else f"（{checked['checked_session'][5:]} 收盘检查）"
    )
    rows = checked["rows"]
    if not rows:
        return [f"持仓：交易日志里没有持仓（不等于券商账户为空）{stamp}"]
    unknown = checked["market_regime"] not in {"GREEN", "YELLOW", "RED"}
    note = "；市场状态未知，防御轮换未检查" if unknown else ""
    attention = [r for r in rows if r["action"] != "HOLD" or r["hint"]]
    if not attention:
        return [f"持仓：{len(rows)} 个，没有触发离场规则{note}{stamp}"]
    lines = [f"持仓：⚠️ {len(attention)} 个要看{note}：{stamp}"]
    for r in attention:
        reason = "" if r["reason"] == "exit_rules_not_triggered" else label(r["reason"])
        parts = (_ACTION_LABELS.get(r["action"], r["action"]), reason, r["hint"])
        lines.append(f"{r['symbol']} " + "｜".join(p for p in parts if p))
    return lines


def _news_unconnected(value, news):
    symbols = news.get("symbols")
    if value.metadata.get("news_mode") != "MANUAL_RESEARCH" or not symbols:
        return False
    for row in symbols.values():
        channels = row.get("source_coverage", {}).get("channels")
        if not channels or any(
            c.get("observation") and c["observation"].get("reason") != "source_not_configured"
            for c in channels.values()
        ):
            return False
    return True


def _data_line(value, unassessed):
    health = value.data_health
    problems, unconnected = [], []

    news = health.get("news") or {}
    if _news_unconnected(value, news):
        unconnected.append("新闻")
    elif news.get("status") in {None, "DISABLED"}:
        problems.append("新闻未检查")
    elif news["status"] != "SUCCESS":
        problems.append(
            f"新闻异常（{news.get('current_symbol_count', '?')}/"
            f"{news.get('symbol_count', '?')} 为当前数据）"
        )

    context = health.get("market_context")
    if not context:
        problems.append("市场指标未检查")
    else:
        for key, name in (("vix", "VIX "), ("cnn_fear_greed", "CNN ")):
            item = context.get(key) or {}
            status = item.get("status")
            if status == "AVAILABLE":
                continue
            if key == "cnn_fear_greed" and (status, item.get("reason")) == (
                "UNAVAILABLE",
                "no_observation_before_cutoff",
            ):
                unconnected.append("CNN")
            else:
                problems.append(name + {"STALE": "过期", None: "未检查"}.get(status, "缺失"))

    technical = health.get("technical")
    if not technical:
        problems.append("技术分未检查")
    else:
        if technical.get("unavailable_market"):
            problems.append("大盘技术分缺数")
        if unassessed:
            problems.append(f"{unassessed} 只股票无法评估")
        for group, text in (("sector", "个板块缺数"), ("theme", "个主题缺数")):
            missing = sum(
                s.group == group and s.technical_score.status != "AVAILABLE" for s in value.sectors
            )
            if missing:
                problems.append(f"{missing} {text}")

    panic = health.get("panic_reentry") or {}
    if panic.get("status") in {"BLOCKED", "UNAVAILABLE"}:
        problems.append(f"恐慌小节 {panic_label(panic['status'])}")
    if problems:
        text = "、".join(problems)
    elif value.status != "DEGRADED":
        text = "正常"
    else:
        # A source that was never connected also degrades the report.
        text = "今天没有新问题" if unconnected else "降级，原因不明"
    line = "数据：" + text
    return line + (f"｜长期未接入：{'、'.join(unconnected)}" if unconnected else "")


def _ranking_lines(sectors, group, prefix):
    scored = sorted(
        (
            s
            for s in sectors
            if s.group == group
            and s.name != "exclude_or_review"
            and s.technical_score.value is not None
        ),
        key=lambda s: (-s.technical_score.value, s.symbol),
    )
    if not scored:
        return [f"{prefix}最强：暂无可用分数"]

    def row(s):
        symbol = f" {s.symbol}" if s.proxy_kind == "ETF" else ""
        return f"{sector_name(s)}{symbol} {_score(s.technical_score)}"

    if len(scored) < 6:
        return [f"{prefix}最强：" + "、".join(map(row, scored))]
    return [
        f"{prefix}最强：" + "、".join(map(row, scored[:3])),
        f"{prefix}最弱：" + "、".join(map(row, scored[::-1][:3])),
    ]


def stock_reason(stock):
    if stock.status == "ASSESSED" and stock.entry_status == "NOT_CANDIDATE":
        failed = [k for k, ok in stock.rule_checks.items() if not ok and k != "is_candidate"]
        if failed:
            return "、".join(RULE_FAILURES.get(k, k) for k in failed)
    return label(stock.reason)


def _vix_alert(vix):
    """Display only: no gate or strategy reads this."""
    if vix.value is None or vix.value <= 30:
        return []
    stale = "（旧值，先核对最新数据）" if vix.status == "STALE" else ""
    return [f"⚠️ VIX 高于 30，开始关注{stale}；仅提醒，不是买入信号"]


def entry_text(row, *, expired=False):
    if expired:
        state = "已过期"
    elif row["status"] == "ACTIONABLE":
        state = "可买（未检查仓位）"
    else:
        state = f"不可买：{label(row['reason'])}"
    stop = "未知" if row["S"] is None else f"{row['S']:.2f}"
    gate = row.get("gate")
    gate = f"｜买点：{GATE_NAMES.get(gate, gate)}" if gate else ""
    return (
        f"{row['symbol']} {TRIGGERS.get(row['trigger'], row['trigger'])}{gate}｜{state}"
        f"｜收盘 {row['signal_close']:.2f}｜S {stop}｜放弃线 {row['abandon_above']:.2f}"
        + (f"｜两倍产品 {'/'.join(row['products'])}" if row.get("products") else "")
    )


def index_lines(trend, *, expired=False):
    """One line per leveraged index product every day, triggered or not."""
    lines = []
    for index, product in INDEX_PRODUCTS.items():
        rows = [r for r in trend["index"]["entries"] if r["symbol"] == index]
        texts = [entry_text(r, expired=expired) for r in rows]
        if not texts and any(d["symbol"] == index for d in trend.get("dropped") or []):
            texts = ["缺数据，不能判断"]
        lines += [f"{product}（看 {index}）：{text}" for text in texts or ["没有触发"]]
    return lines


def _trend_lines(value):
    """Today's trend_pullback entries, then the research list by sector."""
    trend, meta = value.trend_scan, value.metadata
    # A revision repeats the parent's scan, so say when it was made.
    stamp = (
        ""
        if meta.get("publication_kind", "daily") == "daily"
        else f"（{meta['signal_session'][5:]} 收盘检查）"
    )
    if tier := trend.get("active_tier"):
        stamp += f"｜档位：{TIER_NAMES.get(tier, tier)}"
    lines = [f"🎯 今天的买点（trend_pullback）{stamp}"]
    dropped = dropped_text(trend, limit=10)
    if problem := trend_problem(trend):
        return [*lines, problem, *([dropped] if dropped else [])]
    order = date.fromisoformat(meta["earliest_order_session"])
    expired = _instant(meta["evaluated_at_utc"]) >= NyseSessionClock().session_close_utc(order)
    no_entry, no_research = no_result_texts(trend)
    lines += [
        f"{entry_text(row, expired=expired)}｜{strength_text(row)}" for row in trend["entries"]
    ] or [no_entry]
    lines += [*index_lines(trend, expired=expired), trend["index"]["note"]]
    if dropped:
        lines.append(dropped)
    lines += [TRIGGER_NOTE.replace("`", ""), "", "🔎 研究名单（过了全部过滤，不是买点）"]
    lines += [
        f"{strength_text(group)}：{' '.join(group['symbols'])}" for group in trend["research"]
    ] or [no_research]
    return [*lines, "板块后的数字：板块 ETF 近 60 日相对 SPY 的强弱（百分点）"]


def render_digest_summary(digest):
    """The opening of the reading entries and of Telegram: holdings, entries, research, market,
    then buy_the_dip."""
    value = DailyDigest.model_validate(digest) if isinstance(digest, dict) else digest
    m = value.metadata
    states = Counter(
        "UNAVAILABLE" if s.entry_status == "UNAVAILABLE" and s.status == "ASSESSED" else s.status
        for s in value.stocks
    )
    lines = [
        f"美股日报｜信号日 {m['signal_session']}"
        f" → 计划进场日 {m.get('earliest_order_session', '—')}",
        "",
        *_position_lines(value),
    ]
    can_buy = "buy_the_dip 能不能买：" + _can_buy(value, states["ASSESSED"])
    if value.status in {"BLOCKED", "FAILED"}:
        first, *rest = value.blocked_reasons or ("原因未记录",)
        lines += [can_buy, f"数据：{first}", *rest, *_vix_alert(value.market.vix)]
        return "\n".join(lines)
    cnn = value.market.cnn_fear_greed
    lines += [
        "",
        *_trend_lines(value),
        "",
        "🌐 大盘",
        _data_line(value, states["UNAVAILABLE"]),
        f"系统技术分：{_points(value.market.technical_score)}"
        f"｜市场状态：{label(value.market.regime)}",
        f"VIX：{_score(value.market.vix)}｜CNN 恐惧与贪婪："
        + ("未接入" if cnn.reason == "no_observation_before_cutoff" else _points(cnn)),
        *_vix_alert(value.market.vix),
        "",
        "🏭 板块（技术分，满分 100）",
        *_ranking_lines(value.sectors, "sector", ""),
    ]
    if any(s.group == "theme" for s in value.sectors):
        lines += _ranking_lines(value.sectors, "theme", "主题")
    lines += ["", can_buy, "buy_the_dip 关注股入场筛选"]
    lines += [f"本次门禁通过：{len(value.entry_candidates)}"]
    lines += [
        f"{r.symbol} {_points(r.technical_score)}｜有效至 {r.gate.get('valid_until_utc', '—')}"
        for r in value.entry_candidates
    ]
    lines += [f"技术条件符合、待确认：{len(value.pending_candidates)}"]
    lines += [
        f"{r.symbol} {_points(r.technical_score)}｜"
        f"{ENTRY_LABELS.get(r.entry_status, r.entry_status)}"
        for r in value.pending_candidates
    ]
    reasons = Counter()
    for stock in value.stocks:
        if stock.status == "ASSESSED" and stock.entry_status == "NOT_CANDIDATE":
            reasons.update(stock_reason(stock).split("、"))
    if reasons:
        lines.append(
            "没通过的原因："
            + "、".join(f"{text} {count}" for text, count in reasons.most_common())
            + "（一只可有多个原因）"
        )
    lines.append(
        f"覆盖：关注 {len(value.stocks)} = 完成评估 {states['ASSESSED']}"
        f" + 无法评估 {states['UNAVAILABLE']} + 待核验 {states['PENDING_VERIFICATION']}"
        f" + 不在有效名单 {states['INACTIVE']}"
    )
    return "\n".join(lines)


PLAN_COLUMNS = (
    ("limit_price", "限价"),
    ("max_gap_up_price", "跳空上限价"),
    ("gap_down_cancel_below", "低开取消价"),
    ("stop_price", "止损价"),
    ("target_price", "目标价"),
)


def render_digest_short(digest, *, base_dir, previous_success=None):
    """The fixed reading entries; the run's digest.md keeps the full evidence."""
    value = DailyDigest.model_validate(digest) if isinstance(digest, dict) else digest
    meta = value.metadata
    lines = [
        f"# 美股日报 · {meta['signal_session']}",
        "",
        f"报告时间：{_cell(meta.get('generated_at_utc'))}；"
        f"评估时点：{_cell(meta.get('evaluated_at_utc'))}。",
        "",
        "```text",
        render_digest_summary(value),
        "```",
        "",
        SCORE_NOTE,
        "",
    ]
    if previous_success and value.status in {"BLOCKED", "FAILED"}:
        lines += [
            "最近成功报告（旧结果，不是本次建议）："
            + _link(previous_success["markdown"], base_dir, previous_success["signal_session"]),
            "",
        ]
    planned = (*value.entry_candidates, *value.pending_candidates)
    if planned:
        heads = ["代码", "状态", *(name for _, name in PLAN_COLUMNS), "有效至"]
        lines += [
            "## 候选与待确认计划（不是成交记录）",
            "",
            "| " + " | ".join(heads) + " |",
            "|" + "---|" * len(heads),
        ]
        for stock in planned:
            cells = [
                stock.symbol,
                ENTRY_LABELS.get(stock.entry_status, stock.entry_status),
                *(stock.plan.get(key) for key, _ in PLAN_COLUMNS),
                stock.gate.get("valid_until_utc"),
            ]
            lines.append("| " + " | ".join(map(_cell, cells)) + " |")
        lines.append("")
    if value.status not in {"BLOCKED", "FAILED"}:
        lines += _panic_lines(value.panic_reentry)
    if full := value.artifacts.get("digest_markdown"):
        lines.append(_link(full, base_dir, "全文与核对明细"))
    return "\n".join(lines) + "\n"


def _details(details):
    lines = ["| 维度 | 输入 | 条件 / 阈值 | 原始贡献（0–10分制） |", "|---|---|---|---:|"]
    for part in details.get("score_components") or []:
        lines.append(
            f"| {_cell(METRIC_LABELS.get(part['metric'], part['metric']))} | "
            f"{_cell(part.get('value'))} | {_cell(part.get('condition'))} "
            f"{_cell(part.get('threshold'))} | {_number(part.get('contribution'))} |"
        )
    lines += [
        "",
        f"截断前：{_number(details.get('score_raw'))}；"
        f"截断调整：{_number(details.get('score_clamp_adjustment'))}；"
        "最终技术分 = 截断后原始分 × 10。",
        "",
    ]
    return lines


def render_digest_markdown(digest, *, base_dir, previous_success=None):
    value = DailyDigest.model_validate(digest) if isinstance(digest, dict) else digest
    meta = value.metadata
    lines = [
        f"# 美股日报 · {meta['signal_session']}",
        "",
        f"状态：{_cell(value.status)}",
        "",
        f"报告时间：{_cell(meta.get('generated_at_utc'))}；评估时点：{_cell(meta.get('evaluated_at_utc'))}。",
        f"价格截止：{_cell(meta.get('price_cutoff_utc'))}；市场指标截止：{_cell(meta.get('market_context_cutoff_utc'))}。",
        f"最早订单日：{_cell(meta.get('earliest_order_session'))}；"
        f"阶段：{_cell(meta.get('publication_kind', 'daily'))}。",
        "",
    ]
    if value.status in {"BLOCKED", "FAILED"}:
        lines += [
            "**数据异常，暂停入场建议。**",
            "",
            *[f"- {_cell(reason)}" for reason in value.blocked_reasons],
        ]
        if previous_success:
            lines += [
                "",
                "最近成功报告（旧结果，不是本次建议）："
                + _link(previous_success["markdown"], base_dir, previous_success["signal_session"]),
            ]
        return "\n".join(lines) + "\n"
    lines += [
        "## 今日摘要",
        "",
        "```text",
        render_digest_summary(value),
        "```",
        "",
        SCORE_NOTE,
        "",
        "## 大盘指标与来源",
        "",
        "| 指标 | 数值 | 状态 | 来源 / 观测日 |",
        "|---|---:|---|---|",
    ]
    observations = (
        ("CNN 恐惧与贪婪", value.market.cnn_fear_greed),
        ("VIX", value.market.vix),
    )
    for name, observed in observations:
        provenance = observed.provenance
        lines.append(
            f"| {name} | {_score(observed)} | {_cell(observed.status)} | "
            f"{_cell(provenance.get('source', observed.reason))} / "
            f"{_cell(provenance.get('observation_date', '—'))} |"
        )
    for name, observed in observations:
        if observed.provenance:
            lines += ["", f"### {name} 来源", *_provenance(observed)]
    lines += [
        "",
        "### 系统大盘技术分",
        "",
        f"总分：{_points(value.market.technical_score)}。"
        "SPY、QQQ 等权，各占 50%；缺项不重新分配权重。",
        "",
    ]
    for symbol, score in value.market.benchmark_scores.items():
        lines += [f"#### {symbol}：{_points(score)}", ""]
        if score.value is None:
            lines += ["缺失原因：" + _cell(score.reason), ""]
        details = value.market.benchmark_details.get(symbol, {})
        if details.get("score_components"):
            lines += _details(details)
        lines += _provenance(score)
    lines += ["", "## 板块与主题明细", ""]
    for sector in value.sectors:
        proxy = "关注池等权代理，非全市场板块" if sector.proxy_kind == "WATCHLIST" else "ETF"
        lines += [
            f"### {_cell(sector_name(sector))} · {_cell(sector.symbol)}",
            "",
            f"技术分：{_points(sector.technical_score)}；"
            f"代理：{proxy}；"
            f"覆盖：{sector.valid_count}/{sector.total_count}。",
            "",
        ]
        if sector.members:
            lines += ["成员：" + ", ".join(_cell(s) for s in sector.members), ""]
        if sector.technical_score.value is None:
            lines += ["缺失原因：" + _cell(sector.technical_score.reason), ""]
        if sector.score_details.get("score_components"):
            lines += _details(sector.score_details)
        lines += _provenance(sector.technical_score)
    lines += [
        "## 全部关注个股",
        "",
        "| 代码 | 公司 | 技术分 /100 | 60日相对收益 | 入场状态 | 原因 |",
        "|---|---|---:|---:|---|---|",
    ]
    for stock in value.stocks:
        raw = "—" if stock.strategy_score is None else f"{stock.strategy_score:.2%}"
        lines.append(
            f"| {_cell(stock.symbol)} | {_cell(stock.company_name)} | "
            f"{_score(stock.technical_score)} | {raw} | "
            f"{_cell(ENTRY_LABELS.get(stock.entry_status, stock.entry_status))} | "
            f"{_cell(stock_reason(stock))} |"
        )
    for stock in value.stocks:
        lines += [
            "",
            f"### {_cell(stock.symbol)} 评分与规则",
            "",
            "规则检查：" + _cell(stock.rule_checks),
            "",
            "新闻风险："
            + _cell(stock.news_risk)
            + "；模型状态 / 排名："
            + _cell(stock.model_context),
            "",
        ]
        if stock.score_details.get("score_components"):
            lines += _details(stock.score_details)
        if stock.plan:
            lines += ["计划参考（不是成交记录）：", "", "| 项目 | 数值 |", "|---|---|"]
            for key in (
                "signal_id",
                "signal_session",
                "earliest_order_time_utc",
                "limit_price",
                "max_gap_up_price",
                "gap_down_cancel_below",
                "stop_price",
                "target_price",
            ):
                lines.append(f"| {_cell(key)} | {_cell(stock.plan.get(key, '—'))} |")
        if stock.gate:
            lines += [
                "",
                "本次门禁证据（过期后须重新确认）：",
                "```json",
                json.dumps(stock.gate, ensure_ascii=False, indent=2),
                "```",
            ]
        if stock.technical_score.provenance:
            lines += [
                "",
                "价格输入来源：",
                "```json",
                json.dumps(stock.technical_score.provenance, ensure_ascii=False, indent=2),
                "```",
            ]
    if value.data_health.get("latest_gate"):
        lines += [
            "",
            "## 本次门禁检查（入场资格仍以筛选状态为准）",
            "",
            "```json",
            json.dumps(value.data_health["latest_gate"], ensure_ascii=False, indent=2),
            "```",
        ]
    lines += [
        "",
        "## LLM 联网研究 prompt",
        "",
        "按批复制以下完整内容。未知信息必须保留未知；研究结果不能覆盖原始分数或硬规则。",
        "",
    ]
    for index, prompt in enumerate(value.research.get("prompts", []), 1):
        text = prompt["text"]
        fence = "`" * max(4, max((len(s) + 1 for s in re.findall(r"`+", text)), default=4))
        lines += [
            f"### 第 {index} 批：{_cell(', '.join(prompt['symbols']))}",
            "",
            fence + "text",
            text,
            fence,
            "",
        ]
    if not value.research.get("prompts"):
        lines += ["本报告无待运行的研究 prompt。", ""]
    if value.research.get("import_instructions"):
        lines += ["导入方式：", "```text", value.research["import_instructions"], "```", ""]
    if value.research.get("review"):
        lines += [
            "### 已导入的人工研究（仅研究用途）",
            "",
            "```json",
            json.dumps(value.research["review"], ensure_ascii=False, indent=2),
            "```",
            "",
        ]
    lines += _panic_lines(value.panic_reentry)
    lines += [
        "## 覆盖与审计",
        "",
        "```json",
        json.dumps(meta, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    for row in value.coverage:
        lines.append(
            f"- {_cell(row.symbol)} → {_cell(row.resolved_symbol)}："
            f"{_cell(row.status)} / {_cell(row.reason)}；"
            f"来源：{_cell(', '.join(row.source_lists))}；主题：{_cell(', '.join(row.themes))}"
        )
    for name, path in value.artifacts.items():
        if path:
            lines += ["", _link(path, base_dir, name)]
    return "\n".join(lines) + "\n"


def _panic_lines(panic):
    """Separate simulated-state section; never merged into the buy-the-dip candidates."""
    if not panic:
        return []
    lines = [
        "## 恐慌再入场（模拟）",
        "",
        "**模拟状态，非真实持仓，不作为下单依据。**与 buy-the-dip 候选分开。",
        "",
        f"状态：{_cell(panic_label(panic.get('status')))}；截至：{_cell(panic.get('as_of'))}。",
        "",
    ]
    gaps = panic.get("blocked_critical_sessions") or []
    if panic.get("status") == "UNAVAILABLE":
        detail = f"{panic.get('error_type', '')}: {panic.get('error', '')}"
        return [*lines, f"本节不可用（运行出错）：{_cell(detail)}", ""]
    if panic.get("status") == "BLOCKED":
        reasons = ", ".join(panic.get("blocked_reasons") or [])
        return [
            *lines, f"本节被价格门阻断：{_cell(reasons)}",
            f"历史关键价缺口：{len(gaps)} 个", "",
        ]  # fmt: skip
    if gaps:
        lines += [f"历史关键价缺口（不阻断）：{len(gaps)} 个，最近 {_cell(gaps[-1])}", ""]
    if not panic.get("earnings_data_available"):
        lines += [
            "**个股没有财报日期数据，不可执行。**",
            "",
        ]
    states = "、".join(
        f"{etf}={panic_label(v['state'])}" for etf, v in panic.get("signal_etf_states", {}).items()
    )
    regime = _cell(label(panic.get("market_regime") or "UNKNOWN"))
    lines += [f"大盘状态：{regime}；信号 ETF：{_cell(states)}", ""]
    for row in panic.get("active", []):
        for ep in row.get("episodes", []):
            events = (ep["trigger"], ep["decision"], ep["exit_signal"])
            parts = [
                f"- {_cell(row['symbol'])}（信号 {_cell(row['signal_etf'])}，路由 "
                f"{_cell(panic_label(row.get('route_mode')))}）：回合 {_cell(ep['alert_date'])} "
                f"{_cell(panic_label(ep['state']))}",
                f"批次 {_cell(ep['batches'])}" if ep["batches"] else "",
                " ".join(_cell(panic_label(code)) for code in events if code),
            ]
            lines.append("，".join(part for part in parts if part))
    if not panic.get("active"):
        lines.append("今日没有存活回合或触发。")
    return [*lines, ""]


def _instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("digest timestamps must be aware")
    return parsed.astimezone(UTC)


def _validate(digest):
    meta = digest.metadata
    UUID(meta["run_id"])
    signal = date.fromisoformat(meta["signal_session"])
    clock = NyseSessionClock()
    generated = _instant(meta["generated_at_utc"])
    cutoff = _instant(meta["price_cutoff_utc"])
    if cutoff != clock.available_at_utc(signal) or cutoff > generated:
        raise ValueError("digest signal/cutoff/generation mismatch")
    if meta.get("earliest_order_session") != clock.next_session(signal).isoformat():
        raise ValueError("digest order session mismatch")
    for key in ("market_context_cutoff_utc", "evaluated_at_utc", "canonical_generated_at_utc"):
        if meta.get(key) and _instant(meta[key]) > generated:
            raise ValueError("digest contains future context")
    if digest.status in {"BLOCKED", "FAILED"} and (
        digest.entry_candidates or digest.pending_candidates
    ):
        raise ValueError("blocked digest cannot contain recommendations")


def _rank(digest):
    m = digest.metadata
    return (
        m["signal_session"],
        _instant(m.get("canonical_generated_at_utc", m["generated_at_utc"])),
        _instant(m.get("evaluated_at_utc", m["generated_at_utc"])),
        int(digest.status in {"BLOCKED", "FAILED"}),
    )


def _atomic(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".digest-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _immutable(path, text):
    if path.exists():
        if path.read_text(encoding="utf-8") != text:
            raise ValueError("digest run artifact conflict")
    else:
        _atomic(path, text)


def publish_digest(digest, *, report_root, mode):
    """Write complete immutable run evidence, then advance ordered reading aliases."""
    if mode not in {"live", "replay"}:
        raise ValueError("unsupported digest publication mode")
    digest = (
        DailyDigest.model_validate(digest)
        if isinstance(digest, dict)
        else digest.model_copy(deep=True)
    )
    digest.metadata["publication_mode"] = mode
    _validate(digest)
    root = Path(report_root).resolve()
    directory = root / digest.metadata["signal_session"] / digest.metadata["run_id"]
    paths = {"json": str(directory / "digest.json"), "markdown": str(directory / "digest.md")}
    digest.artifacts.update(digest_json=paths["json"], digest_markdown=paths["markdown"])
    payload = digest.model_dump_json(indent=2)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".digest-publish.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Validate all conflicts before changing any run artifact or alias.
        for path, content in (
            (Path(paths["json"]), payload),
            (Path(paths["markdown"]), render_digest_markdown(digest, base_dir=directory)),
        ):
            if path.exists() and path.read_text() != content:
                raise ValueError("digest run artifact conflict")
        _immutable(Path(paths["json"]), payload)
        _immutable(Path(paths["markdown"]), render_digest_markdown(digest, base_dir=directory))
        if mode == "live":
            for stem in (digest.metadata["signal_session"], "latest"):
                manifest_path = root / f"{stem}.json"
                previous = None
                if manifest_path.exists():
                    previous = json.loads(manifest_path.read_text())
                    raw = Path(previous["json"]).read_bytes()
                    if hashlib.sha256(raw).hexdigest() != previous["sha256"]:
                        raise ValueError("published digest checksum mismatch")
                    prior = DailyDigest.model_validate_json(raw)
                    _validate(prior)
                    if _rank(prior) > _rank(digest) or (
                        _rank(prior) == _rank(digest)
                        and prior.metadata["run_id"] != digest.metadata["run_id"]
                    ):
                        _atomic(
                            root / f"{stem}.md",
                            render_digest_short(
                                prior, base_dir=root, previous_success=previous.get("last_success")
                            ),
                        )
                        continue
                success = (
                    {**paths, "signal_session": digest.metadata["signal_session"]}
                    if digest.status not in {"BLOCKED", "FAILED"}
                    else (previous or {}).get("last_success")
                )
                manifest = {
                    **paths,
                    "sha256": hashlib.sha256(payload.encode()).hexdigest(),
                    "last_success": success,
                }
                _atomic(manifest_path, json.dumps(manifest, indent=2))
                _atomic(
                    root / f"{stem}.md",
                    render_digest_short(digest, base_dir=root, previous_success=success),
                )
    return paths


def refresh_digest_after_event(*, report_root, premarket_path, event, kind):
    """Publish a new reading revision after gate/research evidence; never edit the parent."""
    from copy import deepcopy
    from uuid import uuid5

    from quant_system.backtest.workflow import load_price_snapshot
    from quant_system.decision.digest import classify_digest_entry
    from quant_system.quality.prices import PriceDataBlocked, price_quality_mask
    from quant_system.storage.parquet import ParquetRepository

    path = Path(premarket_path)
    index = path.parent / "daily_index.json"
    if not index.is_file():
        return None  # Legacy/standalone gate without a full daily digest.
    parent = json.loads(index.read_text()).get("digest")
    if not parent or parent.get("schema_version") != "2":
        return None
    digest = DailyDigest.model_validate(parent).model_copy(deep=True)
    meta = digest.metadata
    now = _instant(event["metadata"]["generated_at_utc"])
    if now < _instant(meta["generated_at_utc"]):
        return None
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != meta.get("premarket_sha256"):
        raise ValueError("digest canonical plan changed")
    premarket = json.loads(raw)
    if premarket["metadata"]["run_id"] != meta["canonical_run_id"]:
        raise ValueError("digest parent run mismatch")
    scope = Path(report_root) / meta["signal_session"]
    gates = []
    for candidate_path in scope.glob("*/open_gate_*.json"):
        try:
            gates.append(json.loads(candidate_path.read_text()))
        except (ValueError, OSError):
            continue
    if kind == "gate":
        gates.append(event)
        digest.data_health["latest_gate"] = {
            "metadata": deepcopy(event["metadata"]),
            "rows": deepcopy(event.get("rows", [])),
        }
    # Select only matching research revisions available at the evaluation instant.
    reviews = []
    for candidate_path in (path.parent / "manual_research").glob("*/combined_report.json"):
        try:
            review = json.loads(candidate_path.read_text())
            if (
                review["metadata"]["parent_run_id"] == meta["canonical_run_id"]
                and _instant(review["metadata"]["generated_at_utc"]) <= now
                and (
                    not review.get("observation")
                    or _instant(review["observation"]["available_at_utc"]) <= now
                )
            ):
                reviews.append(review)
        except (ValueError, KeyError, OSError):
            continue
    manual_risks = {}
    if reviews:
        review = max(reviews, key=lambda r: _instant(r["metadata"]["generated_at_utc"]))
        digest.research["review"] = {
            key: deepcopy(review[key])
            for key in (
                "metadata",
                "status",
                "overview",
                "evidence",
                "observation",
            )
        }
        digest.research["review"]["symbols"] = [
            {
                key: row.get(key)
                for key in (
                    "symbol",
                    "review",
                    "news_risk",
                    "review_status",
                )
            }
            for row in review["symbols"]
        ]
        manual_risks = {row["symbol"]: row["news_risk"] for row in review["symbols"]}
    assessments = {row["symbol"]: deepcopy(row) for row in premarket.get("symbol_assessments", [])}
    plans = {row["symbol"]: deepcopy(row) for row in premarket.get("candidates", [])}
    blocked = ()
    try:
        repository = ParquetRepository(Path(meta["data_root"]))
        session = date.fromisoformat(meta["signal_session"])
        frame = load_price_snapshot(
            repository=repository,
            database_path=repository.data_root / "db/analytics.duckdb",
            symbols=tuple(assessments),
            start=session,
            end=session,
        )
        valid = set(frame.loc[price_quality_mask(frame), "symbol"])
        for symbol, row in assessments.items():
            if symbol not in valid:
                row["price_status"] = "UNAVAILABLE"
    except PriceDataBlocked as error:
        blocked = tuple(error.report["blocked_reasons"])
    stocks = []
    for stock in digest.stocks:
        assessment = assessments.get(stock.resolved_symbol, {})
        candidate = plans.get(stock.resolved_symbol)
        risk = manual_risks.get(stock.resolved_symbol)
        if risk in {"HIGH", "MEDIUM"}:
            assessment = assessment | {"news_risk": risk}
            if candidate:
                candidate = candidate | {"news_risk": risk, "execution_eligible": False}
        entry, reason, gate = classify_digest_entry(
            candidate, assessment, premarket=premarket, now=now, gate_reports=gates
        )
        if stock.status != "ASSESSED":
            entry, reason = stock.entry_status, stock.reason
        if blocked:
            entry, reason, gate = "UNAVAILABLE", "critical_prices_blocked", {}
        stocks.append(
            stock.model_copy(
                update={
                    "entry_status": entry,
                    "reason": reason,
                    "gate": gate,
                    "news_risk": assessment.get("news_risk", stock.news_risk),
                }
            )
        )
    meta.update(
        generated_at_utc=now.isoformat(), evaluated_at_utc=now.isoformat(), publication_kind=kind
    )
    payload = {
        "metadata": meta,
        "stocks": [s.model_dump(mode="json") for s in stocks],
        "event": event,
        "blocked": blocked,
        "render": 3,  # pre-upgrade files of the same event are immutable, so take a new run id
    }
    new_run = uuid5(
        UUID(meta["canonical_run_id"]), json.dumps(payload, sort_keys=True, default=str)
    )
    meta["run_id"] = str(new_run)
    # New immutable revision owns its own paths; retain original canonical sources.
    digest.artifacts.pop("digest_json", None)
    digest.artifacts.pop("digest_markdown", None)
    digest = digest.model_copy(
        update={
            "stocks": tuple(stocks),
            "blocked_reasons": blocked,
            "status": "BLOCKED" if blocked else digest.status,
            "entry_candidates": tuple(s for s in stocks if s.entry_status == "GATE_PASSED"),
            "pending_candidates": tuple(
                s
                for s in stocks
                if s.entry_status.startswith("PENDING_") and s.status == "ASSESSED"
            ),
        }
    )
    return publish_digest(digest, report_root=report_root, mode=meta["publication_mode"])
