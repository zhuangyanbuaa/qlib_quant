"""Local Streamlit dashboard for daily decision-support reports.

Run from the project root:

    streamlit run apps/decision_dashboard.py
"""

# ruff: noqa: RUF001

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from quant_system.board.brief_news import brief_news, safe_markdown  # noqa: E402
from quant_system.board.market_snapshot import SNAPSHOT_SYMBOLS, market_snapshot  # noqa: E402
from quant_system.board.rebound import rebound_card  # noqa: E402
from quant_system.decision.daily_summary import load_daily_summary, read_journal  # noqa: E402
from quant_system.decision.digest_reports import entry_text, index_lines  # noqa: E402
from quant_system.decision.labels import (  # noqa: E402
    COLUMNS,
    TEXT,
    TIER_FORWARD_DIFFERENCES,
    TIER_FORWARD_NAMES,
    TIER_NAMES,
    TRIGGER_NOTE,
    dropped_text,
    label,
    no_result_texts,
    strength_text,
    tier_lines,
    trend_problem,
)
from quant_system.decision.tier_forward import tier_forward_summary  # noqa: E402
from quant_system.domain.clocks import NyseSessionClock  # noqa: E402
from quant_system.operations.info_refresh import info_refresh_status  # noqa: E402
from quant_system.settings import get_settings  # noqa: E402
from quant_system.storage.duckdb import DuckDBAnalytics  # noqa: E402
from quant_system.storage.parquet import ParquetRepository  # noqa: E402

# Board names live here: the decision layer must not reference macro data (test_layer_boundaries).
TEXT.update({
    "indicator": "指标", "survey": "调查", "EXTREME": "极端",
    "vix_term": "VIX 期限结构", "credit_ratio": "信用比率", "breadth": "市场广度",
    "xly_xlp": "可选/必需消费比", "sphb_splv": "高贝塔/低波比", "soxx_spy": "半导体/大盘比",
    "vvix": "VVIX（VIX 的波动率）", "skew": "偏斜指数",
    "gex": "GEX 做市商 Gamma（十亿美元，估算）", "dix": "DIX 场外卖空占比（估算）",
    "COT_ES_LEV_NET": "COT 标普杠杆基金净持仓", "COT_ES_AM_NET": "COT 标普资管净持仓",
    "COT_ES_LEV_NET_PCT_OI": "COT 标普杠杆基金净持仓占比",
    "COT_VIX_LEV_NET": "COT VIX 杠杆基金净持仓", "COT_VIX_AM_NET": "COT VIX 资管净持仓",
    "COT_VIX_LEV_NET_PCT_OI": "COT VIX 杠杆基金净持仓占比",
    "NAAIM_EXPOSURE": "NAAIM 仓位", "AAII_BULLISH": "AAII 看多", "AAII_NEUTRAL": "AAII 中性",
    "AAII_BEARISH": "AAII 看空", "CNN_FEAR_GREED": "CNN 恐惧贪婪指数",
})  # fmt: skip

# Columns whose cells hold codes; symbols, names and titles are never translated (LOW is a ticker).
CODE_COLUMNS = {
    "universe_role", "market_regime", "news_risk", "recommended_action", "calibration_action",
    "calibration_tier", "context_tier", "passed_tiers", "reasons", "sector_confirmation_reasons",
    "relaxed_quality_reasons", "defensive_overlay_quality_reasons", "reversal_phase",
    "reversal_reasons", "model_rank_status", "research_bucket", "research_reason",
    "attention_status", "action", "tier", "product_type", "setup_type", "notes", "severity",
    "sentiment_label", "event_type", "primary_reason", "exit_rule", "原因", "rule", "kind", "name",
    "extreme", "flags", "strategy",
}  # fmt: skip


def _table(data: Any, **kwargs: Any) -> None:
    """Show a translated copy; callers keep filtering and counting on the raw values."""
    frame = pd.DataFrame(data).copy()
    for column in frame.columns:
        if column in CODE_COLUMNS:
            frame[column] = frame[column].map(label)
    if "technical_score_components" in frame.columns:  # mixed list cells crash Arrow
        frame["technical_score_components"] = frame["technical_score_components"].map(
            str, na_action="ignore"
        )
    config = {column: COLUMNS.get(column, column) for column in frame.columns}
    st.dataframe(frame, column_config=config, width="stretch", **kwargs)


def _count_chart(values: pd.Series, x_label: str) -> None:
    counts = values.value_counts().rename(index=lambda code: TEXT.get(code, code))
    st.bar_chart(counts, x_label=x_label, y_label="数量")

CALENDAR_WINDOWS = {"3 个交易日": "next_3_sessions", "1 周": "1_week", "1 个月": "1_month"}
CALENDAR_KINDS = {
    "macro_release": "宏观数据", "fomc": "FOMC", "manual": "手动事件", "earnings": "财报",
    "federal_register": "联邦公报", "option_expiration": "期权到期",
}  # fmt: skip
CALENDAR_COLUMNS = {
    "local_date": "当地日期", "local_time": "当地时间", "timezone": "时区",
    "tokyo_time": "东京时间", "kind": "类别", "title": "标题", "implied_move": "隐含波动幅度",
    "stale": "状态",
}
INDUSTRY_GROUPS = {"demand": "需求", "supply": "供给", "data_center": "数据中心", "power": "电力"}
# stored units -> (divisor, display unit)
INDUSTRY_UNITS = {
    "usd": (1e9, "十亿美元"),
    "usd_billions": (1, "十亿美元"),
    "usd_millions_saar": (1e3, "十亿美元（年化）"),
    "thousand_twd": (1e6, "十亿新台币"),
    "MW": (1e3, "GW"),
    "GW": (1, "GW"),
    "count": (1, "个"),
}
INDUSTRY_LINKS = (
    "[TrendForce DRAM 现货页](<https://www.trendforce.com/price/dram/dram_spot>)",
    "[Silicon Data H100 指数页](<https://www.silicondata.com/products/silicon-index/h100>)",
)


def main() -> None:
    st.set_page_config(page_title="美股每日看板", layout="wide")
    _inject_style()
    st.title("美股每日看板")
    settings = get_settings()
    data_root = settings.resolved_data_dir
    daily_root = data_root / "reports" / "daily"

    dates = _available_report_dates(daily_root)
    views = available_views(data_root)
    if not dates:
        st.info("还没有日报。请先运行 `quant decision premarket`。")
        _render_live_journal(data_root)
        renderers = {
            "sentiment": _render_sentiment,
            "options": _render_options,
            "calendar": _render_calendar,
            "macro": _render_macro,
            "industry": _render_industry,
        }
        titles = {
            "sentiment": "市场情绪", "options": "期权", "calendar": "财经日历",
            "macro": "宏观", "industry": "行业",
        }  # fmt: skip
        names = [n for n in renderers if views[n]]
        if names:
            for name, tab in zip(names, st.tabs([titles[n] for n in names]), strict=True):
                with tab:
                    renderers[name](data_root)
        return

    selected_date = st.sidebar.selectbox("报告日期", dates, index=0)
    date_root = daily_root / selected_date
    index_report = _latest_json(date_root, "daily_index.json")
    premarket = _latest_json(date_root, "premarket.json")
    research = _latest_json(date_root, "research.json")
    leverage = _latest_json(date_root, "leverage_overlay_universe.json")
    positions = _latest_json(date_root, "positions.json")
    watchlist = _latest_json(date_root, "watchlist.json")

    (
        tab_summary,
        tab_today,
        tab_candidates,
        tab_research,
        tab_news,
        tab_leverage,
        tab_portfolio,
        tab_reports,
        tab_data,
        tab_sentiment,
        tab_options,
        tab_calendar,
        tab_macro,
        tab_industry,
        tab_watchlist,
    ) = st.tabs(
        [
            "今日结论",
            "候选概览",
            "候选股",
            "研究名单",
            "新闻",
            "2x 杠杆",
            "持仓",
            "报告",
            "数据检查",
            "市场情绪",
            "期权",
            "财经日历",
            "宏观",
            "行业",
            "自选",
        ]
    )
    with tab_summary:
        try:
            _render_daily_summary(data_root, selected_date)
        except Exception as error:  # the other tabs must still render
            st.error(f"今日结论生成失败，状态未知：{type(error).__name__}")
    with tab_today:
        _render_today(index_report, premarket, positions, leverage)
    with tab_candidates:
        _render_candidates(premarket)
    with tab_research:
        _render_research(research, index_report)
    with tab_news:
        _render_news(
            index_report=index_report,
            premarket=premarket,
            research=research,
            leverage=leverage,
            positions=positions,
            data_root=data_root,
            selected_date=selected_date,
        )
    with tab_leverage:
        _render_leverage(leverage, index_report)
    with tab_portfolio:
        _render_portfolio(positions, data_root)
    with tab_reports:
        _render_reports(date_root)
    with tab_data:
        _render_data_health(premarket, positions, data_root)
    with tab_sentiment:
        _render_sentiment(data_root)
    with tab_options:
        _render_options(data_root)
    with tab_watchlist:
        _render_watchlist(watchlist, index_report)
    with tab_calendar:
        _render_calendar(data_root)
    with tab_macro:
        _render_macro(data_root)
    with tab_industry:
        _render_industry(data_root)


def _industry_sessions(data_root: Path) -> list[str]:
    root = data_root / "reports" / "industry"
    if not root.exists():
        return []
    return sorted(
        (path.name for path in root.iterdir() if (path / "industry.json").is_file()),
        reverse=True,
    )


def _options_sessions(data_root: Path) -> list[str]:
    root = data_root / "reports" / "options"
    if not root.exists():
        return []
    return sorted(
        (path.name for path in root.iterdir() if (path / "options.json").is_file()),
        reverse=True,
    )


def _sentiment_sessions(data_root: Path) -> list[str]:
    root = data_root / "reports" / "sentiment"
    if not root.exists():
        return []
    return sorted(
        (path.name for path in root.iterdir() if (path / "board.json").is_file()),
        reverse=True,
    )


def _calendar_sessions(data_root: Path) -> list[str]:
    root = data_root / "reports" / "events"
    if not root.exists():
        return []
    return sorted(
        (path.name for path in root.iterdir() if (path / "calendar.json").is_file()),
        reverse=True,
    )


def _macro_sessions(data_root: Path) -> list[str]:
    root = data_root / "reports" / "macro"
    if not root.exists():
        return []
    return sorted(
        (path.name for path in root.iterdir() if (path / "macro.json").is_file()),
        reverse=True,
    )


def available_views(data_root: Path) -> dict[str, Any]:
    """Which views have files: daily and sentiment are gated independently (D-S7)."""
    daily = _available_report_dates(data_root / "reports" / "daily")
    sentiment = _sentiment_sessions(data_root)
    options = _options_sessions(data_root)
    calendar = _calendar_sessions(data_root)
    macro = _macro_sessions(data_root)
    industry = _industry_sessions(data_root)
    return {
        "macro": bool(macro),
        "macro_sessions": macro,
        "industry": bool(industry),
        "industry_sessions": industry,
        "daily": bool(daily),
        "sentiment": bool(sentiment),
        "daily_dates": daily,
        "sentiment_sessions": sentiment,
        "options": bool(options),
        "options_sessions": options,
        "calendar": bool(calendar),
        "calendar_sessions": calendar,
    }


def board_to_rows(board: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten board.json into display rows; pure, reads nothing."""
    rows: list[dict[str, Any]] = []
    for item in board.get("indicators", []):
        flags = list(item.get("flags", []))
        value = item.get("value")
        if item.get("name") == "gex" and value is not None:
            value = round(value / 1e9, 2)  # board.json keeps dollars
        rows.append(
            {
                "kind": "indicator",
                "name": item.get("name"),
                "value": value,
                "as_of": item.get("as_of_date"),
                "percentile": item.get("percentile_5y"),
                "extreme": "EXTREME" if item.get("extreme") else "",
                "source": item.get("source"),
                "flags": ",".join(flags),
            }
        )
    for item in board.get("surveys", []):
        rows.append(
            {
                "kind": "survey",
                "name": item.get("series"),
                "value": item.get("value"),
                "as_of": item.get("observation_date"),
                "percentile": item.get("percentile_own_history"),
                "extreme": "",
                "source": item.get("fetched_at_utc"),
                "flags": ",".join(item.get("flags", [])),
            }
        )
    cnn = board.get("cnn_fear_greed")
    if cnn:
        rows.append(
            {
                "kind": "survey",
                "name": cnn.get("series"),
                "value": cnn.get("value"),
                "as_of": cnn.get("observed_at_utc"),
                "percentile": None,
                "extreme": "",
                "source": cnn.get("fetched_at_utc"),
                "flags": "",
            }
        )
    return rows


def options_to_rows(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten options.json into display rows; pure, reads nothing."""
    return [
        {
            "symbol": item.get("symbol"),
            "quote_session": item.get("quote_session"),
            "atm_iv": item.get("atm_iv"),
            "iv_rank": item.get("iv_rank"),
            "iv_percentile": item.get("iv_percentile"),
            "earnings_date": item.get("earnings_date"),
            "post_earnings_expiry": item.get("post_earnings_expiry"),
            "implied_move_pct": item.get("implied_move_pct"),
            "flags": ",".join(item.get("flags", [])),
            "fetched_at_utc": item.get("fetched_at_utc"),
        }
        for item in report.get("rows", [])
    ]


def calendar_to_rows(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format calendar.json event rows for display; pure, reads nothing."""
    rows: list[dict[str, Any]] = []
    for item in events:
        start = item.get("start_utc")
        tokyo = datetime.fromisoformat(start).astimezone(ZoneInfo("Asia/Tokyo")) if start else None
        move = item.get("implied_move_pct")  # a fraction: straddle mid / underlying
        rows.append(
            {
                "local_date": item.get("local_date"),
                "local_time": item.get("local_time") or "",
                "timezone": item.get("timezone"),
                "tokyo_time": tokyo.strftime("%Y-%m-%d %H:%M") if tokyo else "",
                "kind": CALENDAR_KINDS.get(item.get("kind"), item.get("kind")),
                "title": item.get("title"),
                "implied_move": "" if move is None else f"{move:.1%}",
                "stale": "过期" if item.get("stale") else "",
                "link": item.get("url"),
            }
        )
    return rows


def _calendar_table(rows: list[dict[str, Any]], empty_message: str) -> None:
    if not rows:
        st.info(empty_message)
        return
    st.dataframe(
        pd.DataFrame(rows),
        width="stretch",
        hide_index=True,
        column_config=CALENDAR_COLUMNS | {"link": st.column_config.LinkColumn("链接")},
    )


def _render_calendar(data_root: Path) -> None:
    st.header("财经日历")
    sessions = _calendar_sessions(data_root)
    if not sessions:
        st.info("还没有财经日历。请先运行 `quant events calendar`。")
        return
    selected = st.selectbox("日历数据日", sessions, index=0, key="calendar_session")
    chosen = st.radio("时间范围", list(CALENDAR_WINDOWS), horizontal=True, key="calendar_window")
    path = data_root / "reports" / "events" / selected / "calendar.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        cutoff = payload["cutoff_utc"]
        window = payload["windows"][CALENDAR_WINDOWS[chosen]]
        events = calendar_to_rows(window["rows"])
        documents = calendar_to_rows(payload["recent_federal_register"]["rows"])
        missing = [str(item) for item in payload["missing_sources"]]
        warnings = [str(item) for item in payload["warnings"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        st.error(f"无法读取 {path}：{type(error).__name__}: {error}")
        return
    st.caption(f"数据截止 {cutoff}；仅供显示，没有策略或规则读取它。")
    if missing:
        st.warning(f"缺失的数据源：{'、'.join(missing)}")
    for warning in warnings:
        st.warning(warning)
    st.subheader(f"事件（{window.get('start')} 至 {window.get('end')}）")
    _calendar_table(events, "这个时间范围内没有事件。")
    st.subheader("最近的联邦公报文件")
    columns = ("local_date", "title", "stale", "link")
    _calendar_table(
        [{key: row[key] for key in columns} for row in documents],
        "最近没有联邦公报文件。",
    )


def industry_to_rows(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format industry.json series for display; a series without data shows no number."""

    def scaled(item: dict[str, Any], key: str, form: str = "{:,.2f}") -> str:
        value = item.get(key)
        if value is None:
            return ""
        divisor = INDUSTRY_UNITS.get(item["units"], (1, ""))[0]
        return form.format(value / divisor)

    rows = []
    for item in series:
        yoy = item.get("year_on_year")
        checked = item.get("last_checked_utc") or ""
        missing = item.get("value") is None
        rows.append(
            {
                "指标": item["name"],
                "最新值": "缺失" if missing else scaled(item, "value"),
                "单位": INDUSTRY_UNITS.get(item["units"], (1, item["units"]))[1],
                "期间截止": item.get("period_end") or "",
                "前值": scaled(item, "previous_value"),
                "变化": scaled(item, "change", "{:+,.2f}"),
                "同比": "" if yoy is None else f"{yoy:+.1%}",
                "发布日": item.get("published_date") or "",
                "最近检查（UTC）": checked[:16].replace("T", " "),
                "状态": "缺失" if missing else "过期" if item.get("stale") else "",
                "录入方式": "代理录入" if item.get("entry_method") == "agent" else "接口",
                "来源": item.get("source_url"),
                "说明": "；".join(filter(None, (item.get("attribution"), item.get("note")))),
            }
        )
    return rows


def _industry_chart(item: dict[str, Any]) -> pd.DataFrame:
    divisor, unit = INDUSTRY_UNITS.get(item["units"], (1, item["units"]))
    return pd.DataFrame(
        {unit: [point["value"] / divisor for point in item["points"]]},
        index=pd.to_datetime([point["period_end"] for point in item["points"]]),
    )


def _render_industry(data_root: Path) -> None:
    st.header("行业")
    st.markdown(f"仅供显示，以下只是外部链接，本看板不保存其内容：{'，'.join(INDUSTRY_LINKS)}")
    sessions = _industry_sessions(data_root)
    if not sessions:
        st.info("还没有行业看板。请先运行 `quant industry board`。")
        return
    selected = st.selectbox("行业数据日", sessions, index=0, key="industry_session")
    path = data_root / "reports" / "industry" / selected / "industry.json"
    try:
        board = json.loads(path.read_text(encoding="utf-8"))
        cutoff = board["cutoff_utc"]
        groups = []
        for key, title in INDUSTRY_GROUPS.items():
            series = [item for item in board["series"] if item["group"] == key]
            charts = [
                (item["name"], _industry_chart(item))
                for item in series
                if len(item["points"]) >= 3
            ]
            groups.append((title, industry_to_rows(series), charts))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        st.error(f"无法读取 {path}：{type(error).__name__}: {error}")
        return
    st.caption(f"数据截止 {cutoff}；仅供显示，没有策略或规则读取它。")
    for title, rows, charts in groups:
        st.subheader(title)
        if not rows:
            continue
        st.dataframe(
            pd.DataFrame(rows),
            width="stretch",
            hide_index=True,
            column_config={"来源": st.column_config.LinkColumn("来源")},
        )
        for start in range(0, len(charts), 3):
            row = charts[start : start + 3]
            for (name, frame), column in zip(row, st.columns(3), strict=False):
                column.caption(f"{name}（{frame.columns[0]}）")
                column.line_chart(frame)


def macro_to_rows(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Format macro.json series for display; pure, reads nothing."""
    rows = []
    for item in series:
        real = item["key"] == "real_10y"
        digits = 2 if real else 1

        def shown(key: str, item=item, digits=digits) -> str:
            value = item.get(key)
            return "" if value is None else f"{value:.{digits}f}"

        status = [
            "最新月缺失" if "latest_period_missing" in item.get("flags", []) else "",
            "过期" if item.get("stale") else "",
        ]
        missing = item.get("value") is None
        change = ""
        if item.get("change") is not None:  # from the shown numbers, so the row adds up
            shown_change = round(item["value"], digits) - round(item["previous_value"], digits)
            change = f"{shown_change:+.{digits}f}"
        rows.append(
            {
                "指标": item["name"],
                "最新值": "缺失" if missing else shown("value"),
                "单位": item["units"],
                "期间": (item.get("period") or "")[: 10 if real else 7],
                "前值": shown("previous_value"),
                "变化": change,
                "发布日": item.get("released_date") or "",
                "状态": "缺失" if missing else "、".join(filter(None, status)),
            }
        )
    return rows


def _macro_chart(item: dict[str, Any]) -> pd.DataFrame:
    frame = pd.DataFrame(
        {item["units"]: [point["value"] for point in item["points"]]},
        index=pd.to_datetime([point["period"] for point in item["points"]]),
    )
    # an unpublished month must show as a gap, not as a straight line across it
    return frame if item["key"] == "real_10y" else frame.asfreq("MS")


def _render_macro(data_root: Path) -> None:
    st.header("宏观")
    sessions = _macro_sessions(data_root)
    if not sessions:
        st.info("还没有宏观看板。请先运行 `quant data macro-board`。")
        return
    selected = st.selectbox("宏观数据日", sessions, index=0, key="macro_session")
    path = data_root / "reports" / "macro" / selected / "macro.json"
    try:
        board = json.loads(path.read_text(encoding="utf-8"))
        cutoff = board["cutoff_utc"]
        rows = macro_to_rows(board["series"])
        charts = [
            (item["name"], _macro_chart(item))
            for item in board["series"]
            if len(item["points"]) >= 3
        ]
        empty = all(item.get("value") is None for item in board["series"])
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        st.error(f"无法读取 {path}：{type(error).__name__}: {error}")
        return
    st.caption(
        f"数据截止 {cutoff}；仅供显示，没有规则读取它。数值在每周最后一个交易日更新，手动更新用 "
        "`quant data fred-backfill` 和 `quant data macro-board`。某月未公布时，依赖它的同比、"
        "环比显示为空。来源 FRED。"
    )
    if empty:
        st.info("没有任何宏观数据。请在 `.env` 配置 `QUANT_FRED_API_KEY` 后抓取。")
    st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    for start in range(0, len(charts), 3):
        row = charts[start : start + 3]
        for (name, frame), column in zip(row, st.columns(3), strict=False):
            column.caption(f"{name}（{frame.columns[0]}）")
            column.line_chart(frame)


def _render_options(data_root: Path) -> None:
    st.header("期权")
    sessions = _options_sessions(data_root)
    if not sessions:
        st.info("还没有期权看板。请先运行 `quant options board`。")
        return
    selected = st.selectbox("期权数据日", sessions, index=0, key="options_session")
    path = data_root / "reports" / "options" / selected / "options.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    st.caption(
        f"数据截止 {report.get('cutoff_utc')}；报价时间未核实；"
        "IV Rank 和 IV 百分位只用自身历史；仅供显示，没有规则读取它。"
    )
    rows = options_to_rows(report)
    if rows:
        _table(rows)


def _render_sentiment(data_root: Path) -> None:
    st.header("市场情绪")
    sessions = _sentiment_sessions(data_root)
    if not sessions:
        st.info("还没有市场情绪看板。请先运行 `quant sentiment board`。")
        return
    selected = st.selectbox("情绪数据日", sessions, index=0, key="sentiment_session")
    path = data_root / "reports" / "sentiment" / selected / "board.json"
    board = json.loads(path.read_text(encoding="utf-8"))
    st.caption(f"数据截止 {board.get('cutoff_utc')}；仅供显示，没有规则读取这个看板。")
    st.caption(
        "GEX 低或为负时，未来几天波动往往更大，不代表涨跌方向；DIX 只供参考。"
        "来源：[SqueezeMetrics](https://squeezemetrics.com/monitor/static/DIX.csv)。"
    )
    rows = board_to_rows(board)
    if rows:
        _table(rows)


def _available_report_dates(daily_root: Path) -> list[str]:
    if not daily_root.exists():
        return []
    return sorted(
        [path.name for path in daily_root.iterdir() if path.is_dir()],
        reverse=True,
    )


def _latest_json(date_root: Path, filename: str) -> dict[str, Any] | None:
    paths = sorted(date_root.glob(f"*/{filename}"), key=lambda p: p.stat().st_mtime)
    for path in reversed(paths):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            report = None
        if isinstance(report, dict):
            return report
        st.warning(f"跳过无法读取的报告文件：{path.relative_to(date_root.parent)}")
    return None


def _inject_style() -> None:
    st.markdown(
        """
        <style>
        .block-container {padding-top: 2rem;}
        div[data-testid="stMetric"] {
            background: rgba(93, 185, 255, .08);
            border: 1px solid rgba(93, 185, 255, .35);
            border-radius: 18px;
            padding: 14px 16px;
        }
        div[data-testid="stMetricValue"] {font-size: 1.4rem;}
        [data-testid="stMetricLabel"], [data-testid="stMetricLabel"] *,
        [data-testid="stMetricValue"], [data-testid="stMetricValue"] * {
            white-space: normal !important; overflow: visible !important;
            text-overflow: clip !important; overflow-wrap: anywhere;
        }
        .workbench-callout {
            border-left: 4px solid #4cc9f0;
            padding: .8rem 1rem;
            border-radius: 12px;
            background: rgba(76, 201, 240, .08);
            margin: .75rem 0 1rem 0;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def _render_daily_summary(data_root: Path, selected_date: str) -> None:
    summary = load_daily_summary(data_root, selected_date, datetime.now(UTC))
    show = {"red": st.error, "yellow": st.warning, "green": st.success}[summary["level"]]
    messages = [_translate_reasons(message, "原因：") for message in summary["messages"]]
    if summary["level"] == "yellow":
        for message in messages:
            show(message)
    else:
        show("  \n".join(messages))
    st.caption(summary["note"])
    if summary["skipped"]:
        st.caption("跳过无法读取的文件：" + "、".join(summary["skipped"]))

    positions = summary["positions"]
    st.subheader("持仓")
    if check := positions["check"]:
        st.caption(f"持仓检查：{check['generated_at_utc']} · run_id {check['run_id']}")
    if positions["message"]:
        st.info(positions["message"])
    if positions["rows"]:
        _table(positions["rows"], hide_index=True)
    if risk := summary["risk"]:
        _render_summary_risk(risk)

    _render_trend(summary["trend"], summary["trend_stale"])
    _render_tier_forward(data_root)

    st.subheader("大盘")
    try:
        _render_market_snapshot(data_root, selected_date)
    except Exception as error:  # positions below must still render
        st.warning(f"重要指标读取失败，状态未知：{type(error).__name__}")
    try:
        _render_rebound_card(data_root, selected_date)
    except Exception as error:
        st.warning(f"反弹观察读取失败，状态未知：{type(error).__name__}")
    _render_brief_news(data_root, selected_date)

    if reminders := summary["reminders"]:
        st.subheader("`buy_the_dip` 与现有提醒（不是买入许可）")
        st.write(
            f"- 规则通过的候选：{reminders['candidate_count']} 个，"
            f"新闻风控未拦截 {reminders['execution_eligible_candidate_count']} 个（候选股）\n"
            f"- 研究名单：{reminders['research_candidate_count']} 个（研究名单）\n"
            f"- 2x 关注：{reminders['leverage_attention_count']} 个（2x 杠杆）"
        )
        panic = reminders["panic"]
        if panic["status"] == "COMPLETED":
            st.write(
                f"恐慌再入场：今日触发 {panic['triggered']} 个，在跟踪的回合 "
                f"{panic['active_total']} 个（模拟状态，不是真实持仓；报告）"
            )
            if panic["blocked_note"]:
                st.write(f"恐慌再入场：{panic['blocked_note']}")
        else:
            st.write(f"恐慌再入场：{label(panic['status'])}")

    st.subheader("数据状态")
    data = summary["data_status"]
    if data is None:
        st.write("未知")
        return
    st.write(
        f"- 状态：{label(data['status'])}\n"
        f"- 信号日：{data['signal_session']}\n"
        f"- 价格截止：{data['price_cutoff_utc']}\n"
        f"- 最早可下单日：{data['earliest_order_session']}\n"
        f"- 生成时间：{data['generated_at_utc']}\n"
        f"- run_id：{data['run_id']}\n"
        f"- 市场状态：{label(data['market_regime'])}（沿用现有市场状态规则）"
    )
    for reason in data["degraded_reasons"]:
        name, found, code = reason.partition("不可用：")
        st.write(f"降级原因：{name}{found}{label(code)}")


def _render_tier_forward(data_root: Path) -> None:
    record = tier_forward_summary(data_root / "db" / "operations.sqlite")
    if record is None:
        return
    st.subheader("三档模拟净值（前向记录）")
    st.caption(record["note"])
    start, last = record["series_start"], record["last_session"]
    st.caption(f"起点 {start}｜最新 {last}｜{record['sessions']} 个交易日")
    lines = [
        f"- {TIER_FORWARD_NAMES[k]}：累计 {record['cumulative_return'][k]:+.2%}"
        for k in TIER_FORWARD_NAMES
    ]
    lines += [
        f"- 差异 {name}：{record['differences'][k] * 100:+.2f} 个百分点"
        for k, name in TIER_FORWARD_DIFFERENCES.items()
    ]
    st.markdown("\n".join(lines))
    for message in (*record["messages"], *record["revision_warnings"]):
        st.warning(message)


def _render_trend(trend: dict[str, Any] | None, stale: bool) -> None:
    st.subheader("今天的买点（`trend_pullback`）")
    if trend is None:
        st.warning("没有可用的日报，买点不能判断")
        return
    if tier := trend.get("active_tier"):
        st.caption(f"档位：{TIER_NAMES.get(tier, tier)}")
    dropped = dropped_text(trend)
    reasons = "；".join(
        f"{r['symbol']} {label(r['reason'])}" for r in trend.get("dropped") or []
    )
    if problem := trend_problem(trend):
        st.warning(problem)
        if dropped:
            st.warning(dropped)
            st.caption(reasons)
        return
    if stale:
        st.warning("这是旧报告，下面的买点已经过期，不能照此买入")
    st.caption(TRIGGER_NOTE)
    no_entry, no_research = no_result_texts(trend)

    # markdown rows wrap, so nothing is cut off at normal widths
    def rows(entries: list[dict[str, Any]]) -> None:
        lines = []
        for r in entries:
            distance = r["stop_distance_pct"]
            distance = "未知" if distance is None else f"{100 * distance:.2f}%"
            lines.append(
                f"- {entry_text(r, expired=stale)}｜止损距离 {distance}｜{strength_text(r)}"
            )
        st.markdown("\n".join(lines))

    if trend["entries"]:
        rows(trend["entries"])
    else:
        st.write(no_entry)
    st.markdown("\n".join(f"- {line}" for line in index_lines(trend, expired=stale)))
    st.caption(trend["index"]["note"])
    if dropped:
        st.warning(dropped)
        st.caption(reasons)

    st.subheader("研究名单（过了全部过滤，不是买点）")
    st.caption("按板块分组；数字是板块 ETF 近 60 日相对 SPY 的强弱（百分点），只作显示")
    if trend["research"]:
        st.markdown(
            "\n".join(
                f"- {strength_text(g)}：{' '.join(g['symbols'])}" for g in trend["research"]
            )
        )
    else:
        st.write(no_research)


@st.cache_data(ttl=300, show_spinner="正在读取日线数据…")  # reading all price files takes seconds
def _load_board_prices(
    data_root: Path, selected_date: str
) -> tuple[pd.DataFrame, pd.DatetimeIndex]:
    session = date.fromisoformat(selected_date)
    start = session - timedelta(days=560)  # the rebound card looks back over 252-session highs
    sessions = NyseSessionClock().calendar.sessions_in_range(start, session).tz_localize(None)
    # Private database, as in _load_local_news.
    with TemporaryDirectory() as scratch, DuckDBAnalytics(
        Path(scratch) / "prices.duckdb", ParquetRepository(data_root).daily_prices_root
    ) as analytics:
        analytics.refresh_views()
        prices = analytics.query_price_history(
            SNAPSHOT_SYMBOLS,
            start_date=start,
            end_date=session,
            cutoff_utc=_news_cutoff(selected_date),
        )
    return prices, sessions


def _render_market_snapshot(data_root: Path, selected_date: str) -> None:
    st.subheader("重要指标（收盘）")
    prices, sessions = _load_board_prices(data_root, selected_date)
    # Two weeks only: an older last bar reads as missing, not as a stale value.
    recent = sessions[sessions >= pd.Timestamp(selected_date) - timedelta(days=14)]
    rows = market_snapshot(prices, recent)
    st.caption(f"{selected_date} 收盘，与前一交易日相比；仅供查看，不影响买入规则")
    formats = {
        "percent": ("{:,.2f}", "{:+.2f}%"),
        "points": ("{:.2f}", "{:+.2f} 点"),
        "ratio": ("{:.3f}", "{:+.3f}"),
        "rate": ("{:.3f}", "{:+.3f}"),
    }
    for group in (rows[:4], rows[4:]):
        for row, column in zip(group, st.columns(4), strict=False):
            value, change = formats[row["unit"]]
            column.metric(
                row["name"],
                "暂无数据" if row["value"] is None else value.format(row["value"]),
                None if row["change"] is None else change.format(row["change"]),
                delta_color="off",  # red means up in Futu but down here, so use neither
            )
            if row["stale"]:
                column.caption(f"旧值，数据日 {row['as_of']}")
            elif row["price_break"]:
                column.caption("疑似拆股造成的价格断层，不算涨跌")
            elif row["value"] is not None and row["change"] is None:
                column.caption("缺前一日数据，不算涨跌")
    vix = next(row for row in rows if row["symbol"] == "^VIX" and row["divisor"] is None)
    if vix["value"] is not None and vix["value"] > 30:
        st.warning(f"VIX 高于 30，开始关注（{vix['as_of']} 收盘）；仅提醒，不是买入信号")


def _render_rebound_card(data_root: Path, selected_date: str) -> None:
    card = rebound_card(*_load_board_prices(data_root, selected_date))
    if card is None:
        return

    def percent(value: float | None, form: str = "{:.0%}") -> str:
        return "未知" if value is None else form.format(value)

    def yes_no(value: bool | None) -> str:
        return "未知" if value is None else "是" if value else "否"

    st.subheader("反弹观察卡")
    st.markdown(
        f"- 状态：**{card['status']}**\n"
        f"- 低点：{card['low_date']}，QQQ 收盘 {card['low_close']:.2f}\n"
        f"- 触发日：{card['trigger_date']}\n"
        f"- 低点至今：{card['days']} 个交易日\n"
        f"- 收回跌幅：{percent(card['recovered'])}\n"
        f"- QQQ 站上 20 / 50 / 200 日均线："
        f"{' / '.join(yes_no(card[f'above_{n}']) for n in (20, 50, 200))}\n"
        f"- VIX 比高点：{percent(card['vix_off_peak'], '{:+.0%}')}\n"
        f"- SOXX 离自己 252 日最高收盘：{percent(card['soxx_off_high'])}\n"
        f"- SOXX 站上 50 日均线：{yes_no(card['soxx_above_50'])}"
    )
    news = brief_news(data_root, card["low_date"])
    st.markdown("**低点当日的新闻**")
    if news["why"] is None:
        st.write(news["error"] or "当天的简报没有单列这一条")
    else:
        st.markdown(safe_markdown(news["why"]))
        st.caption(_news_time(news["generated_at"]))
    st.caption("这些观察项未经检验或未通过检验，不是买入信号")


def _news_time(generated_at: str | None) -> str:
    # Backticked so a hand-edited time line cannot turn into markup.
    return f"生成时间（UTC）：`{generated_at}`" if generated_at else "生成时间未知"


def _render_brief_news(data_root: Path, selected_date: str) -> None:
    st.subheader("当天新闻")
    news = brief_news(data_root, selected_date)
    if news["error"]:
        st.write(news["error"])
        return
    st.caption(_news_time(news["generated_at"]))
    st.markdown(safe_markdown(news["section"]))


def _render_summary_risk(risk: dict[str, Any]) -> None:
    st.markdown("**风险底稿**")
    if risk["command"]:
        st.caption(f"生成底稿：`{risk['command']}`")
    if risk["status"] is None:
        st.write("没有风险底稿，风险未知。")
        return
    st.write(f"日期：{risk['session']} · 状态：{label(risk['status'])}")
    if risk["stale"]:
        st.warning("旧底稿，仅供参考")
    if risk["status"] == "BLOCKED":
        reasons = "、".join(str(label(reason)) for reason in risk["blocked_reasons"])
        st.write("阻断原因：" + (reasons or "未知"))
        return
    if risk["violations"]:
        st.write("违规项")
        _table(risk["violations"], hide_index=True)
    if tier := risk.get("tier"):
        st.markdown("\n".join(f"- {line}" for line in tier_lines(tier)))
    for note in risk["notes"]:
        st.write(_translate_reasons(note, "未检查（未设置限额）："))
    if rows := risk["stress_tests"]:
        st.write("压力测试")
        _table(rows, hide_index=True)
    else:
        st.write("压力测试：未知" if rows is None else "无压力测试结果")


def _translate_reasons(text: str, prefix: str) -> str:
    """Translate the 、-separated codes daily_summary puts after `prefix`."""
    if not text.startswith(prefix):
        return text
    return prefix + "、".join(str(label(code)) for code in text[len(prefix) :].split("、"))


def _render_today(
    index_report: dict[str, Any] | None,
    premarket: dict[str, Any] | None,
    positions: dict[str, Any] | None,
    leverage: dict[str, Any] | None,
) -> None:
    st.header("候选概览")
    if index_report is not None:
        _render_daily_index_summary(index_report)
    if premarket is None:
        st.warning("本日没有盘前报告。")
        return
    metadata = premarket["metadata"]
    counts = premarket["counts"]
    posture = premarket["portfolio_posture"]
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("信号日", metadata["signal_session"])
    regime, stance = posture["market_regime"], posture["status"]
    col2.metric("市场状态", TEXT.get(regime, regime))
    col3.metric("组合姿态", TEXT.get(stance, stance))
    col4.metric("候选股", counts["candidate_count"])
    st.caption(
        f"市场状态（{regime}）· 组合姿态（{stance}）。市场状态为红灯时，抄底策略不开新仓。"
    )
    st.info(label(posture["message"]))
    _render_model_rank_context(premarket)
    if leverage is not None:
        attention = leverage.get("metadata", {}).get("attention_counts", {})
        if attention:
            st.markdown(
                '<div class="workbench-callout">有 2x 关注项。'
                "考虑战术杠杆前请先看“2x 杠杆”标签。</div>",
                unsafe_allow_html=True,
            )
            with st.expander("2x 关注计数"):
                st.json(attention)
    if positions is not None:
        position_counts = positions["counts"]
        col1, col2, col3 = st.columns(3)
        col1.metric("持仓数", position_counts["open_position_count"])
        col2.metric("需要处理", position_counts["action_required_count"])
        col3.metric("持有", position_counts["hold_count"])


def _render_daily_index_summary(index_report: dict[str, Any]) -> None:
    summary = index_report.get("summary", {})
    metadata = index_report.get("metadata", {})
    st.caption(f"run_id：{metadata.get('run_id', '')}")
    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("主策略候选", summary.get("candidate_count", 0))
    col2.metric("研究名单", summary.get("research_candidate_count", 0))
    col3.metric("2x 关注", summary.get("leverage_attention_count", 0))
    col4.metric("持仓", summary.get("open_position_count", 0))
    col5.metric("待处理", summary.get("position_action_required_count", 0))
    next_steps = index_report.get("next_steps", [])
    if next_steps:
        st.subheader("下一步")
        for step in next_steps:
            st.write(f"- {label(step)}")


def _render_candidates(premarket: dict[str, Any] | None) -> None:
    st.header("候选股")
    if premarket is None:
        st.warning("没有候选报告。")
        return
    candidates = pd.DataFrame(premarket.get("candidates", []))
    calibration = pd.DataFrame(premarket.get("calibration_candidate_tiers", []))
    _render_model_rank_context(premarket)
    if not calibration.empty:
        st.subheader("分档校准名单")
        display_columns = [
            column
            for column in (
                "calibration_rank",
                "symbol",
                "universe_role",
                "calibration_tier",
                "context_tier",
                "manual_review_allowed",
                "calibration_action",
                "benchmark_etf",
                "sector_confirmation_pass",
                "sector_confirmation_reasons",
                "model_rank",
                "model_score",
                "model_rank_status",
            )
            if column in calibration.columns
        ]
        _table(calibration[display_columns])
    if candidates.empty:
        st.info("本报告没有通过规则的候选。")
        return
    st.subheader("通过规则的候选")
    _table(candidates)
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("按标的池角色")
        _count_chart(candidates["universe_role"], "标的池角色")
    with col2:
        st.subheader("按规则建议")
        _count_chart(candidates["recommended_action"], "规则建议")


def _render_research(
    research: dict[str, Any] | None,
    index_report: dict[str, Any] | None,
) -> None:
    st.header("研究名单")
    rows = []
    if research is not None:
        rows = research.get("research_candidates", [])
        counts = research.get("counts", {})
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("研究名单", counts.get("research_candidate_count", 0))
        col2.metric("优先研究", counts.get("actionable_count", 0))
        col3.metric("研究观察", counts.get("research_watchlist_count", 0))
        col4.metric("受限关注", counts.get("blocked_but_interesting_count", 0))
        st.caption("“优先研究”不是买入许可。")
    elif index_report is not None:
        rows = index_report.get("top_research", [])
        st.info("没有 research.json；显示 daily_index 里的研究快照。")
    else:
        st.warning("没有研究报告。")
        return
    frame = pd.DataFrame(rows)
    if frame.empty:
        st.info("没有研究候选。")
        return
    display_columns = [
        column
        for column in (
            "research_rank",
            "symbol",
            "research_bucket",
            "universe_role",
            "context_tier",
            "reversal_phase",
            "sector_confirmation_pass",
            "model_rank",
            "model_score",
            "research_reason",
        )
        if column in frame.columns
    ]
    _table(frame[display_columns])
    if "research_bucket" in frame.columns:
        st.subheader("研究分组")
        _count_chart(frame["research_bucket"], "研究分组")


def _render_leverage(
    leverage: dict[str, Any] | None,
    index_report: dict[str, Any] | None,
) -> None:
    st.header("2x 杠杆")
    rows = []
    if leverage is not None:
        rows = leverage.get("assessments", [])
        metadata = leverage.get("metadata", {})
        col1, col2, col3 = st.columns(3)
        col1.metric("标的对数", metadata.get("pair_count", 0))
        col2.metric("正式复核", metadata.get("review_candidate_count", 0))
        col3.metric(
            "关注",
            sum(
                count
                for status, count in metadata.get("attention_counts", {}).items()
                if status != "NO_LEVERAGE_ATTENTION"
            ),
        )
        if metadata.get("attention_counts"):
            with st.expander("关注状态计数"):
                st.json(metadata["attention_counts"])
    elif index_report is not None:
        rows = index_report.get("leverage_attention", [])
        st.info("没有 leverage_overlay_universe.json；显示 daily_index 快照。")
    else:
        st.warning("没有 2x 杠杆报告。")
        return
    frame = pd.DataFrame(rows)
    if frame.empty:
        st.info("没有 2x 关注项。")
        return
    if "attention_status" in frame.columns:
        selected = st.multiselect(
            "关注状态",
            sorted(frame["attention_status"].dropna().unique()),
            default=[
                status
                for status in sorted(frame["attention_status"].dropna().unique())
                if status != "NO_LEVERAGE_ATTENTION"
            ],
            format_func=label,
            placeholder="请选择",
        )
        if selected:
            frame = frame.loc[frame["attention_status"].isin(selected)]
    display_columns = [
        column
        for column in (
            "attention_status",
            "action",
            "score",
            "max_score",
            "tier",
            "underlying_symbol",
            "leveraged_etf_symbol",
            "product_type",
            "sector_etf",
            "setup_type",
            "stop_pct",
            "risk_reward_estimate",
            "notes",
        )
        if column in frame.columns
    ]
    _table(frame[display_columns])


def _render_news(
    *,
    index_report: dict[str, Any] | None,
    premarket: dict[str, Any] | None,
    research: dict[str, Any] | None,
    leverage: dict[str, Any] | None,
    positions: dict[str, Any] | None,
    data_root: Path,
    selected_date: str,
) -> None:
    st.header("新闻")
    st.caption(
        "本地 Parquet 里已有的按时点新闻和 SEC 事件。"
        "如果为空，请先运行 `quant data update-news`。"
    )
    symbols = _symbols_for_news(
        index_report=index_report,
        premarket=premarket,
        research=research,
        leverage=leverage,
        positions=positions,
    )
    if not symbols:
        st.info("报告里没有可查新闻的代码。")
        return
    default_symbols = symbols[: min(20, len(symbols))]
    selected_symbols = st.multiselect(
        "代码", symbols, default=default_symbols, placeholder="请选择"
    )
    lookback_hours = st.slider("回看小时数", min_value=24, max_value=336, value=168, step=24)
    if not selected_symbols:
        st.info("请至少选一个代码。")
        return
    articles, events = _load_local_news(
        data_root=data_root,
        selected_date=selected_date,
        symbols=tuple(selected_symbols),
        lookback_hours=lookback_hours,
    )
    col1, col2, col3 = st.columns(3)
    col1.metric("代码数", len(selected_symbols))
    col2.metric("新闻条数", len(articles))
    col3.metric("SEC 事件", len(events))

    if articles.empty and events.empty:
        st.warning(
            "这些代码在截止时间内没有本地新闻或事件。"
            "请运行 `quant data update-news --symbols ...`，或在配置好数据源后"
            "带 `--news-risk` 运行日报。"
        )
        return

    if not articles.empty:
        st.subheader("新闻报道")
        article_frame = _prepare_news_frame(articles)
        severities = sorted(article_frame["severity"].dropna().unique())
        selected_severities = st.multiselect(
            "新闻严重度",
            severities,
            default=severities,
            format_func=label,
            placeholder="请选择",
        )
        if selected_severities:
            article_frame = article_frame.loc[article_frame["severity"].isin(selected_severities)]
        display_columns = [
            column
            for column in (
                "published_at_utc",
                "matched_symbols",
                "severity",
                "sentiment_label",
                "sentiment_score",
                "event_type",
                "title",
                "source_domain",
                "url",
            )
            if column in article_frame.columns
        ]
        _table(article_frame[display_columns])

    if not events.empty:
        st.subheader("SEC / 公司事件")
        event_frame = _prepare_events_frame(events)
        display_columns = [
            column
            for column in (
                "accepted_at_utc",
                "symbol",
                "form_type",
                "severity",
                "event_type",
                "filing_url",
            )
            if column in event_frame.columns
        ]
        _table(event_frame[display_columns])


def _render_model_rank_context(premarket: dict[str, Any]) -> None:
    context = premarket.get("model_rank_context", {})
    if not context:
        return
    with st.expander("模型排序信息", expanded=False):
        col1, col2, col3, col4 = st.columns(4)
        status = context.get("status", "DISABLED")
        col1.metric("模型状态", TEXT.get(status, status))
        col2.metric("训练样本", context.get("training_rows", 0))
        col3.metric("最少样本", context.get("minimum_train_rows", "无"))
        col4.metric("已打分", context.get("scored_rows", 0))
        st.caption(
            f"模型状态（{status}）· {label(context.get('decision_scope', 'RANK_CONTEXT_ONLY'))}"
        )
        st.json({key: value for key, value in context.items() if key not in {"feature_columns"}})


def _render_portfolio(positions: dict[str, Any] | None, data_root: Path) -> None:
    st.header("持仓")
    if positions is None:
        st.info(
            "本日没有持仓检查报告。请运行 "
            "`quant decision positions --date YYYY-MM-DD`。"
        )
        _render_live_journal(data_root)
        return
    rows = pd.DataFrame(positions.get("positions", []))
    if rows.empty:
        st.success("没有记录到持仓。")
        return
    _table(rows)
    required = rows.loc[rows["recommended_action"] != "HOLD"]
    if not required.empty:
        st.warning("部分持仓需要人工复核。")
        _table(required[["symbol", "recommended_action", "primary_reason"]])
    st.subheader("未实现盈亏")
    pnl = rows.set_index("symbol")["unrealized_pnl"].astype(float).dropna()  # no price, no bar
    st.bar_chart(pnl, x_label="代码", y_label="未实现盈亏")


def _render_reports(date_root: Path) -> None:
    st.header("报告")
    report_files = sorted(date_root.glob("*/*.md"), key=lambda p: p.stat().st_mtime)
    if not report_files:
        st.info("没有 Markdown 报告。")
        return
    selected = st.selectbox("Markdown 报告", report_files, format_func=lambda p: p.name)
    st.markdown(selected.read_text(encoding="utf-8"))
    st.caption(str(selected))
    html_peer = selected.with_suffix(".html")
    if html_peer.exists():
        st.caption(f"HTML 文件：{html_peer}")


def _render_data_health(
    premarket: dict[str, Any] | None,
    positions: dict[str, Any] | None,
    data_root: Path,
) -> None:
    st.header("数据检查")
    info = info_refresh_status(data_root)
    if info is not None:
        st.subheader("信息刷新")
        _table(
            [info | {
                "status": label(info["status"]),
                "failed_steps": "、".join(info["failed_steps"]),
            }],
            hide_index=True,
        )
    if premarket is not None:
        _render_metadata("盘前报告信息", premarket.get("metadata", {}))
    if positions is not None:
        _render_metadata("持仓检查信息", positions.get("metadata", {}))
    quality_root = data_root / "reports" / "quality"
    quality_files = sorted(quality_root.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if quality_files:
        st.subheader("最新数据质量报告")
        st.caption(str(quality_files[-1]))
        with st.expander("质量报告原始数据"):
            st.json(json.loads(quality_files[-1].read_text(encoding="utf-8")))


def _metadata_value(key: str, value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value if key == "report_stem" else label(value))  # report_stem is a file name


def _render_metadata(title: str, metadata: dict[str, Any]) -> None:
    st.subheader(title)
    nested = {k: v for k, v in metadata.items() if isinstance(v, dict | list)}
    records = [
        {"项目": COLUMNS.get(k, k), "值": _metadata_value(k, v)}
        for k, v in metadata.items()
        if k not in nested
    ]
    st.dataframe(pd.DataFrame(records), hide_index=True, width="stretch")
    if nested:
        with st.expander("原始数据"):
            st.json(nested)


WATCHLIST_COMMAND = "quant decision watchlist"
_STATE_LABELS = {"above": "站上", "below": "跌破"}
_STATUS_LABELS = {
    "ok": "正常",
    "stale": "过期",
    "price_break": "价格断层",
    "insufficient_history": "历史不足",
    "no_mapping": "仅富途",
    "no_data": "无数据",
}


def _watchlist_run_mismatch(
    report: dict[str, Any], main_report: dict[str, Any] | None
) -> str | None:
    """Return the watchlist's run_id when it differs from the main report's run_id."""
    main_id = ((main_report or {}).get("metadata") or {}).get("run_id")
    watch_id = report.get("metadata", {}).get("run_id")
    return str(watch_id) if main_id and watch_id and main_id != watch_id else None


def _render_watchlist(
    report: dict[str, Any] | None, main_report: dict[str, Any] | None = None
) -> None:
    st.header("自选")
    if report is None:
        st.info(f"本日没有 watchlist.json。请运行 `{WATCHLIST_COMMAND}`。")
        return
    metadata = report["metadata"]
    if _watchlist_run_mismatch(report, main_report):
        st.warning("自选数据来自另一次运行 (run_id 与主日报不同), 请核对生成时间。")
    fetch_status = metadata.get("watchlist_prices_status")  # absent in older reports
    if fetch_status in {"BLOCKED", "FAILED", "UNAVAILABLE"}:
        st.warning("自选行情抓取异常, 数据可能不是最新")
    stale_leaders = metadata.get("leader_review_warnings")  # absent in older reports
    if stale_leaders:
        translated = (
            re.sub(
                r"^(.+) (\S+): review_date (\S+) is (\d+) days old$",
                r"\1 \2：复核日期 \3，已过 \4 天",
                warning,
            )  # the one format of RotationLeaders.stale_reviews
            for warning in stale_leaders
        )
        st.warning("轮动龙头名单待复核: " + "; ".join(translated))
    counts = report.get("counts", {})
    st.caption(
        f"run_id：{metadata.get('run_id', '')} · 生成 {metadata.get('generated_at_utc', '')} · "
        f"截至 {metadata.get('as_of_session', '')} · 上下文行情 "
        f"{label(metadata.get('context_prices_status') or '未知')} · "
        f"自选行情 {label(fetch_status or '未知')}"
    )
    col1, col2, col3 = st.columns(3)
    col1.metric("过期", counts.get("stale", 0))
    col2.metric("无数据", counts.get("no_data", 0))
    col3.metric("历史不足", counts.get("insufficient_history", 0))
    breaks = {  # every group, once per code; older reports lack the field
        row["futu_code"]: row["price_break_session"]
        for row in report.get("rows", [])
        if row.get("price_break_session")
    }
    if breaks:
        listed = "、".join(f"{code} ({session})" for code, session in breaks.items())
        st.warning(
            f"价格断层: {listed}。涨跌幅、均线和距高点可能有误, 请重新下载历史价格; "
            "已重新下载的, 修订只进入下载之后的交易日报告。"
        )
    groups = report.get("groups", [])
    keys = [g["key"] for g in groups]
    names = {g["key"]: g["name"] for g in groups}
    if not keys:
        st.info("报告中没有分组。")
        return
    key = st.selectbox("分组", keys, index=0, format_func=lambda k: label(names.get(k, k)))
    note = next((g.get("note") for g in groups if g["key"] == key), "")
    if note:
        st.caption(note)
    st.caption("R = 轮动龙头 | 近似 = 非美股, 按纽约日期对齐, 仅供参考 | 仅富途 = 无行情映射")
    frame = _prepare_watchlist_frame(report, key)
    st.dataframe(
        frame,
        hide_index=True,
        width="stretch",
        placeholder="—",
        column_config={
            "走势": st.column_config.LineChartColumn("走势(60)"),
            "1D": st.column_config.NumberColumn("1日", format="%.2f"),
            "5D": st.column_config.NumberColumn("5日", format="%.2f"),
            "20D": st.column_config.NumberColumn("20日", format="%.2f"),
            "收盘": st.column_config.NumberColumn(format="%.2f"),
            "距52周高%": st.column_config.NumberColumn(format="%.1f"),
        },
    )


def _prepare_watchlist_frame(report: dict[str, Any], group_key: str) -> pd.DataFrame:
    """Pure table builder: numbers pass through unchanged, only labels are derived."""
    rows = [row for row in report.get("rows", []) if row["group"] == group_key]
    records = []
    for row in rows:
        badges = []
        if row.get("rotation_leader"):
            badges.append("R")
        if row.get("approximate"):
            badges.append("近似")
        if row.get("kind") == "futu_only":
            badges.append("仅富途")
        records.append(
            {
                "名称": f"{row['name']} ({row['futu_code']})",
                "收盘": row.get("close"),
                "1D": row.get("change_1d"),
                "5D": row.get("change_5d"),
                "20D": row.get("change_20d"),
                "涨跌幅单位": "bp" if row.get("change_unit") == "bp" else "%",
                "MA50": _STATE_LABELS.get(row.get("ma50_state")),
                "MA200": _STATE_LABELS.get(row.get("ma200_state")),
                "距52周高%": row.get("dist_high_252_pct"),
                "走势": list(row.get("spark") or []),
                "状态": _STATUS_LABELS.get(row.get("data_status"), row.get("data_status", "")),
                "滞后(日)": row.get("lag_sessions"),
                "标记": " ".join(badges),
            }
        )
    return pd.DataFrame(records)


def _render_live_journal(data_root: Path) -> None:
    journal = read_journal(data_root / "db" / "operations.sqlite")
    if journal is None:
        st.warning("交易日志不可读")
        return
    rows = pd.DataFrame(position.to_dict() for position in journal["positions"])
    if rows.empty:
        st.info("SQLite 交易日志里没有未平仓的手工持仓。")
    else:
        st.subheader("SQLite 交易日志当前持仓")
        _table(rows)


def _symbols_for_news(
    *,
    index_report: dict[str, Any] | None,
    premarket: dict[str, Any] | None,
    research: dict[str, Any] | None,
    leverage: dict[str, Any] | None,
    positions: dict[str, Any] | None,
) -> list[str]:
    symbols: list[str] = []
    if research is not None:
        symbols.extend(row.get("symbol", "") for row in research.get("research_candidates", []))
    if premarket is not None:
        symbols.extend(row.get("symbol", "") for row in premarket.get("candidates", []))
        symbols.extend(
            row.get("symbol", "") for row in premarket.get("calibration_candidate_tiers", [])[:20]
        )
    if leverage is not None:
        symbols.extend(
            row.get("underlying_symbol", "")
            for row in leverage.get("assessments", [])
            if row.get("attention_status") != "NO_LEVERAGE_ATTENTION"
        )
    if positions is not None:
        symbols.extend(row.get("symbol", "") for row in positions.get("positions", []))
    if index_report is not None:
        symbols.extend(row.get("symbol", "") for row in index_report.get("top_research", []))
        symbols.extend(
            row.get("underlying_symbol", "") for row in index_report.get("leverage_attention", [])
        )
        symbols.extend(row.get("symbol", "") for row in index_report.get("position_actions", []))
    normalized = [
        str(symbol).upper().replace(".", "-")
        for symbol in symbols
        if symbol is not None and str(symbol).strip()
    ]
    return sorted(dict.fromkeys(normalized))


def _load_local_news(
    *,
    data_root: Path,
    selected_date: str,
    symbols: tuple[str, ...],
    lookback_hours: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    repository = ParquetRepository(data_root)
    cutoff = _news_cutoff(selected_date)
    # Private database: the shared one allows one writer, so page and daily job would collide.
    with TemporaryDirectory() as scratch, DuckDBAnalytics(
        Path(scratch) / "news.duckdb",
        repository.daily_prices_root,
        repository.news_articles_root,
        repository.company_events_root,
    ) as analytics:
        analytics.refresh_views()
        articles = analytics.query_news_articles(
            symbols,
            cutoff_utc=cutoff,
            lookback_hours=lookback_hours,
        )
        events = analytics.query_company_events(
            symbols,
            cutoff_utc=cutoff,
            lookback_hours=lookback_hours,
        )
    return articles, events


def _news_cutoff(selected_date: str) -> datetime:
    session = date.fromisoformat(selected_date)
    try:
        return NyseSessionClock().available_at_utc(session)
    except Exception:
        return datetime.fromisoformat(f"{selected_date}T23:59:59+00:00").astimezone(UTC)


def _prepare_news_frame(frame: pd.DataFrame) -> pd.DataFrame:
    prepared = frame.copy()
    if "matched_symbols" in prepared.columns:
        prepared["matched_symbols"] = prepared["matched_symbols"].map(_join_list_value)
    if "raw_topics" in prepared.columns:
        prepared["raw_topics"] = prepared["raw_topics"].map(_join_list_value)
    return prepared.sort_values(["published_at_utc", "title"], ascending=[False, True])


def _prepare_events_frame(frame: pd.DataFrame) -> pd.DataFrame:
    return frame.copy().sort_values(["accepted_at_utc", "symbol"], ascending=[False, True])


def _join_list_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list | tuple):
        return ",".join(str(item) for item in value)
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value)


if __name__ == "__main__":
    main()
