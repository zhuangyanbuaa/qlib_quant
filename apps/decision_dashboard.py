"""Local Streamlit dashboard for daily decision-support reports.

Run from the project root:

    streamlit run apps/decision_dashboard.py
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = PROJECT_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from quant_system.decision.journal import reconstruct_open_positions  # noqa: E402
from quant_system.domain.clocks import NyseSessionClock  # noqa: E402
from quant_system.operations.info_refresh import info_refresh_status  # noqa: E402
from quant_system.settings import get_settings  # noqa: E402
from quant_system.storage.duckdb import DuckDBAnalytics  # noqa: E402
from quant_system.storage.parquet import ParquetRepository  # noqa: E402
from quant_system.storage.sqlite import OperationsRegistry  # noqa: E402

CALENDAR_WINDOWS = {"3 sessions": "next_3_sessions", "1 week": "1_week", "1 month": "1_month"}


def main() -> None:
    st.set_page_config(page_title="Qlib Quant Daily Workbench", layout="wide")
    _inject_style()
    st.title("Qlib Quant Daily Workbench")
    settings = get_settings()
    data_root = settings.resolved_data_dir
    daily_root = data_root / "reports" / "daily"

    dates = _available_report_dates(daily_root)
    views = available_views(data_root)
    if not dates:
        st.info("No daily reports found yet. Run `quant decision premarket` first.")
        _render_live_journal(data_root)
        renderers = {
            "Sentiment": _render_sentiment,
            "Options": _render_options,
            "Calendar": _render_calendar,
        }
        names = [n for n in renderers if views[n.lower()]]
        if names:
            for name, tab in zip(names, st.tabs(names), strict=True):
                with tab:
                    renderers[name](data_root)
        return

    selected_date = st.sidebar.selectbox("Report date", dates, index=0)
    date_root = daily_root / selected_date
    index_report = _latest_json(date_root, "daily_index.json")
    premarket = _latest_json(date_root, "premarket.json")
    research = _latest_json(date_root, "research.json")
    leverage = _latest_json(date_root, "leverage_overlay_universe.json")
    positions = _latest_json(date_root, "positions.json")

    (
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
    ) = st.tabs(
        [
            "Today",
            "Candidates",
            "Research",
            "News",
            "2x Overlay",
            "Portfolio",
            "Reports",
            "Data Health",
            "Sentiment",
            "Options",
            "Calendar",
        ]
    )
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
    with tab_calendar:
        _render_calendar(data_root)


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


def available_views(data_root: Path) -> dict[str, Any]:
    """Which views have files: daily and sentiment are gated independently (D-S7)."""
    daily = _available_report_dates(data_root / "reports" / "daily")
    sentiment = _sentiment_sessions(data_root)
    options = _options_sessions(data_root)
    calendar = _calendar_sessions(data_root)
    return {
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
        rows.append(
            {
                "kind": "indicator",
                "name": item.get("name"),
                "value": item.get("value"),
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
                "kind": item.get("kind"),
                "title": item.get("title"),
                "implied_move": "" if move is None else f"{move:.1%}",
                "stale": "STALE" if item.get("stale") else "",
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
        column_config={"link": st.column_config.LinkColumn("link")},
    )


def _render_calendar(data_root: Path) -> None:
    st.header("Calendar")
    sessions = _calendar_sessions(data_root)
    if not sessions:
        st.info("No calendar yet. Run `quant events calendar` first.")
        return
    selected = st.selectbox("Calendar session", sessions, index=0, key="calendar_session")
    label = st.radio("Window", list(CALENDAR_WINDOWS), horizontal=True, key="calendar_window")
    path = data_root / "reports" / "events" / selected / "calendar.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        cutoff = payload["cutoff_utc"]
        window = payload["windows"][CALENDAR_WINDOWS[label]]
        events = calendar_to_rows(window["rows"])
        documents = calendar_to_rows(payload["recent_federal_register"]["rows"])
        missing = [str(item) for item in payload["missing_sources"]]
        warnings = [str(item) for item in payload["warnings"]]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        st.error(f"Cannot read {path}: {type(error).__name__}: {error}")
        return
    st.caption(f"Cutoff {cutoff}; display only, not used by any strategy or rule.")
    if missing:
        st.warning(f"Missing sources: {', '.join(missing)}")
    for warning in warnings:
        st.warning(warning)
    st.subheader(f"Events {window.get('start')} to {window.get('end')}")
    _calendar_table(events, "No events in this window.")
    st.subheader("Recent Federal Register documents")
    columns = ("local_date", "title", "stale", "link")
    _calendar_table(
        [{key: row[key] for key in columns} for row in documents],
        "No recent Federal Register documents.",
    )


def _render_options(data_root: Path) -> None:
    st.header("Options")
    sessions = _options_sessions(data_root)
    if not sessions:
        st.info("No options board yet. Run `quant options board` first.")
        return
    selected = st.selectbox("Options session", sessions, index=0, key="options_session")
    path = data_root / "reports" / "options" / selected / "options.json"
    report = json.loads(path.read_text(encoding="utf-8"))
    st.caption(
        f"Cutoff {report.get('cutoff_utc')}; quote times unverified; "
        "iv_rank and iv_percentile use own history only; display only, no rule reads this."
    )
    rows = options_to_rows(report)
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch")


def _render_sentiment(data_root: Path) -> None:
    st.header("Sentiment")
    sessions = _sentiment_sessions(data_root)
    if not sessions:
        st.info("No sentiment board yet. Run `quant sentiment board` first.")
        return
    selected = st.selectbox("Sentiment session", sessions, index=0, key="sentiment_session")
    path = data_root / "reports" / "sentiment" / selected / "board.json"
    board = json.loads(path.read_text(encoding="utf-8"))
    st.caption(f"Cutoff {board.get('cutoff_utc')}; display only, no rule reads this board.")
    rows = board_to_rows(board)
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch")


def _available_report_dates(daily_root: Path) -> list[str]:
    if not daily_root.exists():
        return []
    return sorted(
        [path.name for path in daily_root.iterdir() if path.is_dir()],
        reverse=True,
    )


def _latest_json(date_root: Path, filename: str) -> dict[str, Any] | None:
    paths = sorted(date_root.glob(f"*/{filename}"), key=lambda p: p.stat().st_mtime)
    if not paths:
        return None
    return json.loads(paths[-1].read_text(encoding="utf-8"))


def _inject_style() -> None:
    st.markdown(
        """
        <style>
        .block-container {padding-top: 2rem;}
        div[data-testid="stMetric"] {
            background: linear-gradient(135deg, rgba(13, 24, 38, .96), rgba(24, 35, 49, .86));
            border: 1px solid rgba(93, 185, 255, .20);
            border-radius: 18px;
            padding: 14px 16px;
            box-shadow: 0 12px 36px rgba(0,0,0,.22);
        }
        div[data-testid="stMetricLabel"] {color: #9fb4c9;}
        div[data-testid="stMetricValue"] {color: #f5f7fb;}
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


def _render_today(
    index_report: dict[str, Any] | None,
    premarket: dict[str, Any] | None,
    positions: dict[str, Any] | None,
    leverage: dict[str, Any] | None,
) -> None:
    st.header("Today")
    if index_report is not None:
        _render_daily_index_summary(index_report)
    if premarket is None:
        st.warning("No premarket report for this date.")
        return
    metadata = premarket["metadata"]
    counts = premarket["counts"]
    posture = premarket["portfolio_posture"]
    col1, col2, col3, col4 = st.columns(4)
    col1.metric("Signal Session", metadata["signal_session"])
    col2.metric("Market Regime", posture["market_regime"])
    col3.metric("Posture", posture["status"])
    col4.metric("Candidates", counts["candidate_count"])
    st.info(posture["message"])
    _render_model_rank_context(premarket)
    if leverage is not None:
        attention = leverage.get("metadata", {}).get("attention_counts", {})
        if attention:
            st.markdown(
                '<div class="workbench-callout">2x overlay attention is available. '
                "Open the 2x Overlay tab before considering tactical leverage.</div>",
                unsafe_allow_html=True,
            )
            st.json(attention)
    if positions is not None:
        position_counts = positions["counts"]
        col1, col2, col3 = st.columns(3)
        col1.metric("Open Positions", position_counts["open_position_count"])
        col2.metric("Action Required", position_counts["action_required_count"])
        col3.metric("Hold", position_counts["hold_count"])


def _render_daily_index_summary(index_report: dict[str, Any]) -> None:
    summary = index_report.get("summary", {})
    metadata = index_report.get("metadata", {})
    st.caption(f"Run ID: {metadata.get('run_id', '')}")
    col1, col2, col3, col4, col5 = st.columns(5)
    col1.metric("Main", summary.get("candidate_count", 0))
    col2.metric("Research", summary.get("research_candidate_count", 0))
    col3.metric("2x Attention", summary.get("leverage_attention_count", 0))
    col4.metric("Positions", summary.get("open_position_count", 0))
    col5.metric("Actions", summary.get("position_action_required_count", 0))
    next_steps = index_report.get("next_steps", [])
    if next_steps:
        st.subheader("Next steps")
        for step in next_steps:
            st.write(f"- {step}")


def _render_candidates(premarket: dict[str, Any] | None) -> None:
    st.header("Candidates")
    if premarket is None:
        st.warning("No candidate report available.")
        return
    candidates = pd.DataFrame(premarket.get("candidates", []))
    calibration = pd.DataFrame(premarket.get("calibration_candidate_tiers", []))
    _render_model_rank_context(premarket)
    if not calibration.empty:
        st.subheader("Calibration candidates")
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
        st.dataframe(calibration[display_columns], width="stretch")
    if candidates.empty:
        st.info("No rules-approved candidates in this report.")
        return
    st.subheader("Rules-approved candidates")
    st.dataframe(candidates, width="stretch")
    col1, col2 = st.columns(2)
    with col1:
        st.subheader("By Universe Role")
        st.bar_chart(candidates["universe_role"].value_counts())
    with col2:
        st.subheader("By Recommended Action")
        st.bar_chart(candidates["recommended_action"].value_counts())


def _render_research(
    research: dict[str, Any] | None,
    index_report: dict[str, Any] | None,
) -> None:
    st.header("Research List")
    rows = []
    if research is not None:
        rows = research.get("research_candidates", [])
        counts = research.get("counts", {})
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Research", counts.get("research_candidate_count", 0))
        col2.metric("Actionable", counts.get("actionable_count", 0))
        col3.metric("Watchlist", counts.get("research_watchlist_count", 0))
        col4.metric("Blocked", counts.get("blocked_but_interesting_count", 0))
    elif index_report is not None:
        rows = index_report.get("top_research", [])
        st.info("No research.json found; showing daily_index top_research snapshot.")
    else:
        st.warning("No research report found.")
        return
    frame = pd.DataFrame(rows)
    if frame.empty:
        st.info("No research candidates.")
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
    st.dataframe(frame[display_columns], width="stretch")
    if "research_bucket" in frame.columns:
        st.subheader("Research buckets")
        st.bar_chart(frame["research_bucket"].value_counts())


def _render_leverage(
    leverage: dict[str, Any] | None,
    index_report: dict[str, Any] | None,
) -> None:
    st.header("2x Overlay")
    rows = []
    if leverage is not None:
        rows = leverage.get("assessments", [])
        metadata = leverage.get("metadata", {})
        col1, col2, col3 = st.columns(3)
        col1.metric("Pairs", metadata.get("pair_count", 0))
        col2.metric("Formal Review", metadata.get("review_candidate_count", 0))
        col3.metric(
            "Attention",
            sum(
                count
                for status, count in metadata.get("attention_counts", {}).items()
                if status != "NO_LEVERAGE_ATTENTION"
            ),
        )
        if metadata.get("attention_counts"):
            st.json(metadata["attention_counts"])
    elif index_report is not None:
        rows = index_report.get("leverage_attention", [])
        st.info("No leverage_overlay_universe.json found; showing daily_index snapshot.")
    else:
        st.warning("No leverage overlay report found.")
        return
    frame = pd.DataFrame(rows)
    if frame.empty:
        st.info("No leverage attention rows.")
        return
    if "attention_status" in frame.columns:
        selected = st.multiselect(
            "Attention status",
            sorted(frame["attention_status"].dropna().unique()),
            default=[
                status
                for status in sorted(frame["attention_status"].dropna().unique())
                if status != "NO_LEVERAGE_ATTENTION"
            ],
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
    st.dataframe(frame[display_columns], width="stretch")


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
    st.header("News")
    st.caption(
        "Local point-in-time news and SEC events already stored in Parquet. "
        "If this is empty, run `quant data update-news` first."
    )
    symbols = _symbols_for_news(
        index_report=index_report,
        premarket=premarket,
        research=research,
        leverage=leverage,
        positions=positions,
    )
    if not symbols:
        st.info("No report symbols available for news lookup.")
        return
    default_symbols = symbols[: min(20, len(symbols))]
    selected_symbols = st.multiselect("Symbols", symbols, default=default_symbols)
    lookback_hours = st.slider("Lookback hours", min_value=24, max_value=336, value=168, step=24)
    if not selected_symbols:
        st.info("Select at least one symbol.")
        return
    articles, events = _load_local_news(
        data_root=data_root,
        selected_date=selected_date,
        symbols=tuple(selected_symbols),
        lookback_hours=lookback_hours,
    )
    col1, col2, col3 = st.columns(3)
    col1.metric("Symbols", len(selected_symbols))
    col2.metric("Articles", len(articles))
    col3.metric("SEC events", len(events))

    if articles.empty and events.empty:
        st.warning(
            "No local news/events found for these symbols and cutoff. "
            "Fetch news with `quant data update-news --symbols ...` or run the "
            "daily workbench with `--news-risk` after configuring providers."
        )
        return

    if not articles.empty:
        st.subheader("Articles")
        article_frame = _prepare_news_frame(articles)
        severities = sorted(article_frame["severity"].dropna().unique())
        selected_severities = st.multiselect(
            "Article severity",
            severities,
            default=severities,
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
        st.dataframe(article_frame[display_columns], width="stretch")

    if not events.empty:
        st.subheader("SEC / company events")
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
        st.dataframe(event_frame[display_columns], width="stretch")


def _render_model_rank_context(premarket: dict[str, Any]) -> None:
    context = premarket.get("model_rank_context", {})
    if not context:
        return
    with st.expander("Model rank context", expanded=False):
        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Status", context.get("status", "DISABLED"))
        col2.metric("Training rows", context.get("training_rows", 0))
        col3.metric("Minimum rows", context.get("minimum_train_rows", "n/a"))
        col4.metric("Scored rows", context.get("scored_rows", 0))
        st.caption(context.get("decision_scope", "RANK_CONTEXT_ONLY"))
        st.json({key: value for key, value in context.items() if key not in {"feature_columns"}})


def _render_portfolio(positions: dict[str, Any] | None, data_root: Path) -> None:
    st.header("Portfolio")
    if positions is None:
        st.info(
            "No position-check report for this date. Run "
            "`quant decision positions --date YYYY-MM-DD`."
        )
        _render_live_journal(data_root)
        return
    rows = pd.DataFrame(positions.get("positions", []))
    if rows.empty:
        st.success("No open positions are recorded.")
        return
    st.dataframe(rows, width="stretch")
    required = rows.loc[rows["recommended_action"] != "HOLD"]
    if not required.empty:
        st.warning("Some positions require manual review.")
        st.dataframe(
            required[["symbol", "recommended_action", "primary_reason"]],
            width="stretch",
        )
    st.subheader("Unrealized PnL")
    st.bar_chart(rows.set_index("symbol")["unrealized_pnl"])


def _render_reports(date_root: Path) -> None:
    st.header("Reports")
    report_files = sorted(date_root.glob("*/*.md"), key=lambda p: p.stat().st_mtime)
    if not report_files:
        st.info("No Markdown reports found.")
        return
    selected = st.selectbox("Markdown report", report_files, format_func=lambda p: p.name)
    st.markdown(selected.read_text(encoding="utf-8"))
    st.caption(str(selected))
    html_peer = selected.with_suffix(".html")
    if html_peer.exists():
        st.caption(f"HTML artifact: {html_peer}")


def _render_data_health(
    premarket: dict[str, Any] | None,
    positions: dict[str, Any] | None,
    data_root: Path,
) -> None:
    st.header("Data Health")
    info = info_refresh_status(data_root)
    if info is not None:
        st.subheader("info_refresh")
        st.dataframe(
            pd.DataFrame([info | {"failed_steps": ", ".join(info["failed_steps"])}]),
            width="stretch",
        )
    if premarket is not None:
        st.json(premarket.get("metadata", {}))
    if positions is not None:
        st.json(positions.get("metadata", {}))
    quality_root = data_root / "reports" / "quality"
    quality_files = sorted(quality_root.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if quality_files:
        st.subheader("Latest Quality Report")
        st.caption(str(quality_files[-1]))
        st.json(json.loads(quality_files[-1].read_text(encoding="utf-8")))


def _render_live_journal(data_root: Path) -> None:
    database_path = data_root / "db" / "operations.sqlite"
    with OperationsRegistry(database_path) as store:
        open_positions = reconstruct_open_positions(store.manual_fills())
    rows = pd.DataFrame(position.to_dict() for position in open_positions)
    if rows.empty:
        st.info("No open manual positions in the SQLite journal.")
    else:
        st.subheader("Current SQLite Journal Positions")
        st.dataframe(rows, width="stretch")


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
    database_path = data_root / "db" / "analytics.duckdb"
    cutoff = _news_cutoff(selected_date)
    with DuckDBAnalytics(
        database_path,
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
