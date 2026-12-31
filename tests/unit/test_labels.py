# ruff: noqa: RUF001
import json
import re
from dataclasses import fields
from pathlib import Path

import yaml
from streamlit.testing.v1 import AppTest
from test_daily_summary import BUY, journal
from test_dashboard_macro import item, payload, write

from quant_system.board.macro import METRICS
from quant_system.decision.journal import OpenPosition
from quant_system.decision.labels import COLUMNS, TEXT, label
from quant_system.settings import get_settings

ROOT = Path(__file__).parents[2]


def test_unknown_values_stay_as_is():
    sentence = "Some new sentence, with a comma; and more."
    for value in ("NVDA", "BRAND_NEW_CODE", sentence, 1.5, None):
        assert label(value) == value
    assert label("2026-12-24T21:00:00+00:00") == "2026-12-24T21:00:00+00:00"


def test_codes_and_composite_reasons():
    assert label("RED") == "红灯（RED）"
    assert label("ai_alpha") == "AI 主线"
    assert label("EXIT_STOP") == "止损离场（EXIT_STOP）"
    assert label("split_since_recorded:2026-12-01") == "记录后发生拆股:2026-12-01"
    assert label("reversal:CONFIRMED_REPAIR;model_rank:3;action:HOLD;new_one") == (
        "反转阶段:修复确认（CONFIRMED_REPAIR）;模型排名:3;建议:持有（HOLD）;new_one"
    )
    assert label("split_since_recorded:LOW:2026-12-01") == "记录后发生拆股:LOW:2026-12-01"
    assert label("quote_time_unverified,run_failed") == "报价时间未核实,抓取失败"


def test_translations_are_distinct_within_a_field():
    groups = (
        "PREPARE_MANUAL_CONDITIONAL_ORDER WATCH_ONLY_NEWS_COVERAGE DEFER_FOR_MANUAL_NEWS_REVIEW "
        "REVIEW_AS_DEFENSIVE_OVERLAY REVIEW_AS_AI_SATELLITE DEFER_AI_ALPHA_DEFENSIVE_CONTEXT "
        "WATCH_ONLY_DEFENSIVE_OVERLAY_QUALITY_GATE WATCH_ONLY_DEFENSIVE_QUALITY_GATE "
        "WATCH_ONLY_DEFENSIVE_OVERLAY_CONTEXT WATCH_ONLY_SECTOR_CONFIRMATION_GATE "
        "WATCH_ONLY_STRICT_CONTEXT WATCH_ONLY_RELAXED_QUALITY_GATE "
        "WATCH_ONLY_RELAXED_CALIBRATION RELAXED_WATCHLIST_REVIEW_ONLY",
        "ai_alpha ai_satellite hedge_overlay benchmark unclassified internet_platform_satellite "
        "crypto_compute_satellite space_satellite semiconductor_sector",
        "ACTIONABLE_CANDIDATE RESEARCH_WATCHLIST BLOCKED_BUT_INTERESTING DEFENSIVE_RESEARCH",
    )
    for field in groups:
        codes = field.split()
        assert len({TEXT[code] for code in codes}) == len(codes)


def test_every_journal_position_field_has_a_column_name():
    assert [f.name for f in fields(OpenPosition) if f.name not in COLUMNS] == []


def test_every_configured_2x_note_is_translated():
    path = ROOT / "configs/universe/leverage_overlay_universe.yaml"
    pairs = yaml.safe_load(path.read_text(encoding="utf-8"))["pairs"]
    assert [p["notes"] for p in pairs if p["notes"] not in TEXT] == []


# Proper names kept on purpose (plan rule 7), plus column-name-like tokens.
ALLOWED = set(
    "VIX SEC CNN MA IV Rank UTC ID ETF ATR RSI AI BTC COT NAAIM AAII Parquet SQLite HTML Markdown "  # noqa: SIM905
    "SPY QQQ SOXX HYG IEF Codex LightGBM run_id VVIX NVDA AAA json md x bp R premarket "
    "TrendForce DRAM Silicon Data CPI PCE FRED".split()
)


def english(text: str) -> list[str]:
    # Commands, file names and codes shown after their translation are kept.
    text = re.sub(r"`[^`]*`|（[A-Z0-9_]+）|\S+\.(json|md|yaml)|/\S+|<[^>]+>", " ", text)
    return [w for w in re.findall(r"[A-Za-z_]{2,}", text) if w not in ALLOWED]


# Columns holding symbols or file names; every other cell must be Chinese.
RAW_COLUMNS = {
    "symbol", "代码", "underlying_symbol", "subject", "run_id", "signal_id",
    "entry_time_utc", "last_fill_time_utc", "first_recorded_at_utc", "last_recorded_at_utc",
}  # fmt: skip


def run_dashboard():
    get_settings.cache_clear()
    try:
        script = str(ROOT / "apps/decision_dashboard.py")
        return AppTest.from_file(script, default_timeout=30).run()
    finally:
        get_settings.cache_clear()


def assert_no_english(app):
    assert not app.exception
    shown = [e.value for e in (*app.title, *app.header, *app.subheader, *app.caption, *app.info,
                               *app.warning, *app.success, *app.error, *app.markdown)
             if not e.value.startswith("<style")]  # fmt: skip
    shown += [e.label for e in (*app.tabs, *app.metric, *app.multiselect, *app.selectbox,
                                *app.slider, *app.expander)]  # fmt: skip
    shown += [str(m.value) for m in app.metric]
    for table in app.dataframe:
        config = json.loads(table.proto.columns or "{}")
        frame = table.value
        shown += [config.get(c, {}).get("label") or c for c in frame.columns]
        for column in set(frame.columns) - RAW_COLUMNS:
            shown += [v for v in frame[column] if isinstance(v, str) and not re.match(r"\d{4}-", v)]
    assert {text: english(text) for text in shown if english(text)} == {}


def test_dashboard_shows_no_english_and_keeps_values(tmp_path, monkeypatch):
    run = tmp_path / "reports/daily/2026-12-22/r1"
    run.mkdir(parents=True)
    candidate = {
        "symbol": "LOW", "universe_role": "ai_alpha", "news_risk": "LOW", "score": 1.25,
        "recommended_action": "PREPARE_MANUAL_CONDITIONAL_ORDER",
    }  # fmt: skip
    metadata = {
        "run_id": "r1", "generated_at_utc": "2026-12-22T22:00:00+00:00",
        "signal_session": "2026-12-22", "news_mode": "MANUAL_RESEARCH",
        "news_risk_enabled": True, "report_stem": "premarket",
        "model_status": "RULES_ONLY_WITH_CALIBRATION_CONTEXT_NO_MODEL_ATTACHED",
    }  # fmt: skip
    position = {
        "symbol": "NVDA", "quantity": 1, "recommended_action": "HOLD", "unrealized_pnl": 1.0,
        "primary_reason": "exit_rules_not_triggered",
    }  # fmt: skip
    leverage_row = {"underlying_symbol": "NVDA", "action": "NO_2X_TRADE", "tier": "primary"}
    reports = {
        "premarket": {
            "metadata": metadata,
            "counts": {"candidate_count": 1},
            "portfolio_posture": {
                "market_regime": "RED",
                "status": "DEFENSIVE_REVIEW",
                "message": "Benchmark regime is RED. Do not add new Buy-the-Dip alpha exposure; "
                "review cash, stops, and hedge overlay manually.",
            },
            "model_rank_context": {"status": "DISABLED"},
            "candidates": [candidate],
            "calibration_candidate_tiers": [candidate | {"calibration_tier": "STRICT"}],
        },
        "research": {"counts": {}, "research_candidates": [
            {"symbol": "NVDA", "research_bucket": "RESEARCH_WATCHLIST"}]},
        "leverage_overlay_universe": {
            "metadata": {"attention_counts": {"NO_LEVERAGE_ATTENTION": 1}},
            "assessments": [
                leverage_row | {"attention_status": "NO_LEVERAGE_ATTENTION"},
                leverage_row | {"attention_status": "FORMAL_2X_REVIEW"},
            ],
        },
        "positions": {
            "metadata": {"run_id": "r1", "market_regime": "RED"},
            "counts": {"open_position_count": 1, "action_required_count": 0, "hold_count": 1},
            "positions": [position],
        },
        "daily_index": {
            "metadata": metadata,
            "summary": {},
            "next_steps": ["Review position actions before considering new exposure."],
        },
    }  # fmt: skip
    reports["portfolio_risk"] = {
        "session": "2026-12-22", "data_cutoff_utc": "2026-12-22T22:00:00+00:00",
        "status": "SUCCESS", "unconfigured_rules": ["min_cash_pct"], "assumed_1x": [],
        "violations": [{"rule": "max_single_position_pct", "subject": "AAA",
                        "limit": 0.1, "actual": 0.5}],
    }  # fmt: skip
    journal(tmp_path, BUY)
    for name, report in reports.items():
        (run / f"{name}.json").write_text(json.dumps(report), encoding="utf-8")
    macro = [item(m[0], 1.0, stale=True, flags=["latest_period_missing"]) for m in METRICS]
    write(tmp_path, payload([*macro[:-1], item(METRICS[-1][0])]), "2026-12-22")
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    app = run_dashboard()
    assert any(s.value == "持仓" for s in app.subheader) and len(app.dataframe) > 5
    assert_no_english(app)
    # Without a position check the Portfolio tab shows the SQLite journal instead.
    (run / "positions.json").unlink()
    fallback = run_dashboard()
    assert any(s.value == "SQLite 交易日志当前持仓" for s in fallback.subheader)
    assert_no_english(fallback)

    tables = [t.value for t in app.dataframe]
    ranked = next(t for t in tables if "score" in t.columns)
    assert ranked["symbol"].tolist() == ["LOW"] and ranked["score"].tolist() == [1.25]
    assert ranked["news_risk"].tolist() == ["低（LOW）"]
    # HOLD is judged on the raw value, so no manual-review warning appears.
    assert not any("人工复核" in w.value for w in app.warning)
    # The default 2x filter still drops NO_LEVERAGE_ATTENTION.
    overlay = next(t for t in tables if "attention_status" in t.columns)
    assert overlay["attention_status"].tolist() == ["2x 正式复核项（FORMAL_2X_REVIEW）"]
