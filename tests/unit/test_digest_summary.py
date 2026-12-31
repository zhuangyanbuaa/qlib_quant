# ruff: noqa: RUF001
"""Digest opening: can I buy, positions, data, rankings, reasons, coverage."""

from datetime import date
from pathlib import Path

import pandas as pd
import pytest
from test_daily_digest_reports import digest

from quant_system.decision.digest import (
    DailyDigest,
    DigestMarket,
    DigestSector,
    DigestStock,
    DigestValue,
    digest_positions,
)
from quant_system.decision.digest_reports import (
    _panic_lines,
    publish_digest,
    render_digest_summary,
    stock_reason,
)
from quant_system.decision.premarket import _regime_inputs
from quant_system.operations.digest_notifications import (
    notification_pages,
    render_digest_notifications,
)

INPUTS = {
    "symbol": "QQQ",
    "close": 680.84,
    "ma200": 688.16,
    "ma50_slope20": 0.01,
    "ma50_slope20_floor": -0.02,
}


def score(value):
    return DigestValue(status="AVAILABLE", value=value, reason="")


def stock(symbol="AAA", entry="NOT_CANDIDATE", status="ASSESSED", **kwargs):
    kwargs.setdefault("reason", "canonical_rules_not_passed")
    return DigestStock(
        symbol=symbol,
        resolved_symbol=symbol,
        status=status,
        entry_status=entry,
        technical_score=score(50),
        **kwargs,
    )


def summary(**updates):
    return render_digest_summary(digest(**updates))


def buy_line(**updates):
    lines = summary(**updates).splitlines()
    return next(line for line in lines if line.startswith("buy_the_dip 能不能买"))


def market(regime="RED", **inputs):
    return DigestMarket(regime=regime, regime_inputs=INPUTS | inputs)


def test_can_i_buy_takes_the_first_matching_answer():
    row = stock()
    everything = {
        "status": "BLOCKED",
        "blocked_reasons": ("bad_price",),
        "entry_candidates": (row,),
        "pending_candidates": (row,),
    }
    assert "数据异常，暂停入场建议" in buy_line(**everything)
    assert "有 1 个通过本次门禁" in buy_line(**everything | {"status": "DEGRADED"})
    assert "先别下单：1 个待确认" in buy_line(pending_candidates=(row,))
    real = {"rule_checks": {"is_candidate": True}}
    stopped = buy_line(
        stocks=(stock(entry="VETOED", **real), stock("B", "EXPIRED", **real)), market=market()
    )
    assert stopped == "buy_the_dip 能不能买：1 个被风险否决、1 个订单日已过期"
    # High news risk on a non-candidate must not hide why the market blocks buying.
    vetoed = stock(entry="VETOED", rule_checks={"is_candidate": False})
    assert "不能。市场红灯：QQQ" in buy_line(stocks=(vetoed,), market=market())
    assert "没有完成评估的股票" in buy_line(market=market())
    assert "市场状态未知" in buy_line(stocks=(row,))
    assert "没有符合条件的股票" in buy_line(stocks=(row,), market=market("GREEN"))


@pytest.mark.parametrize(
    ("inputs", "expected"),
    [
        ({}, "QQQ 收盘 680.84，低于 200 日均线 688.16（差 1.1%）"),
        ({"close": 700, "ma50_slope20": -0.03}, "斜率 -3.00% 低于下限 -2.00%"),
        ({"close": 700}, "原因数据缺失"),
        ({"ma50_slope20": None}, "原因数据缺失"),
        ({"ma200": float("nan")}, "原因数据缺失"),
    ],
)
def test_red_market_reason(inputs, expected):
    assert expected in buy_line(stocks=(stock(),), market=market(**inputs))


def test_regime_inputs_turn_nan_into_none():
    frame = pd.DataFrame(
        [{"symbol": "QQQ", "session_date_ny": date(2026, 6, 30), "close": 1.0, "ma200": None}]
    )
    frame["session_date_ny"] = pd.to_datetime(frame["session_date_ny"])
    kwargs = dict(benchmark_symbol="QQQ", yellow_maximum_ma50_decline=0.02)
    row = _regime_inputs(frame, signal_session=date(2026, 6, 30), **kwargs)
    assert row["close"] == 1.0 and row["ma200"] is None and row["ma50_slope20"] is None
    assert row["ma50_slope20_floor"] == -0.02
    assert _regime_inputs(frame, signal_session=date(2026, 7, 1), **kwargs)["close"] is None


def report(*rows, regime="RED"):
    return {
        "metadata": {"as_of": "2026-06-30", "market_regime": regime},
        "counts": {
            "open_position_count": len(rows),
            "action_required_count": 0,
            "hold_count": len(rows),
        },
        "positions": [
            {
                "symbol": symbol,
                "recommended_action": action,
                "primary_reason": reason,
                "quantity": 987,
                "average_entry_price": 123.45,
                "unrealized_pnl": 5,
                **extra,
            }
            for symbol, action, reason, extra in rows
        ],
    }


HOLD = ("AAA", "HOLD", "exit_rules_not_triggered", {})


def test_position_whitelist_never_carries_shares_or_prices():
    value = digest_positions(report(HOLD))
    assert set(value) == {"checked_session", "counts", "market_regime", "rows"}
    assert set(value["counts"]) == {"open_position_count", "action_required_count", "hold_count"}
    assert set(value["rows"][0]) == {"symbol", "action", "reason", "hint"}
    assert digest_positions(None) == {}


def test_position_lines():
    def text(*rows, regime="GREEN", **updates):
        return summary(positions=digest_positions(report(*rows, regime=regime)), **updates)

    assert "持仓：未检查" in summary()
    assert "交易日志里没有持仓（不等于券商账户为空）" in text()
    assert "持仓：1 个，没有触发离场规则\n" in text(HOLD)
    assert "防御轮换未检查" in text(HOLD, regime="UNKNOWN")
    stopped = ("BBB", "EXIT_STOP", "stop_touched_daily_bar", {})
    assert "1 个要看；市场状态未知，防御轮换未检查：" in text(stopped, regime="UNKNOWN")
    days = {"unchecked_sessions": [f"2026-06-{d}" for d in (22, 23, 24, 25, 26)]}
    assert "未核对交易日：2026-06-22、2026-06-23、2026-06-24 等 5 天\n" in text(
        ("CCC", "HOLD", "exit_rules_not_triggered", days)
    )
    rows = [
        HOLD,
        ("BBB", "EXIT_STOP", "stop_touched_daily_bar", {}),
        ("CCC", "HOLD", "exit_rules_not_triggered", {"unchecked_sessions": ["2026-06-29"]}),
        ("DDD", "HOLD", "stop_touched_on_entry_day_unverified", {}),
    ]
    lines = text(*rows).splitlines()
    start = lines.index("持仓：⚠️ 3 个要看：")
    assert lines[start + 1] == "BBB 止损离场｜日线触及止损"
    assert lines[start + 2] == "CCC 持有｜未核对交易日：2026-06-29"
    assert "入场日触及止损，未核实" in lines[start + 3]

    revision = digest(positions=digest_positions(report()))
    revision.metadata["publication_kind"] = "gate"
    assert "（06-30 收盘检查）" in render_digest_summary(revision)
    blocked = text(*rows, status="BLOCKED", blocked_reasons=("bad_price",))
    assert "BBB 止损离场" in blocked and "数据：bad_price" in blocked


def health(news="SUCCESS", vix="AVAILABLE", cnn="AVAILABLE", **technical):
    return {
        "news": {"status": news, "symbol_count": 2, "current_symbol_count": 0},
        "market_context": {
            "vix": {"status": vix, "reason": ""},
            "cnn_fear_greed": {"status": cnn, "reason": "no_observation_before_cutoff"},
        },
        "technical": {"unavailable_market": False, **technical},
    }


def data_line(health, **updates):
    text = summary(data_health=health, **updates)
    return next(line for line in text.splitlines() if line.startswith("数据："))


def test_data_line_separates_todays_problems_from_never_connected_sources():
    assert data_line(health(), status="COMPLETED") == "数据：正常"
    assert data_line({}) == "数据：新闻未检查、市场指标未检查、技术分未检查"
    for block in ("news", "market_context", "technical"):
        partial = {k: v for k, v in health().items() if k != block}
        assert "未检查" in data_line(partial)
    assert data_line(health()) == "数据：降级，原因不明"
    assert data_line(health(cnn="UNAVAILABLE")) == "数据：今天没有新问题｜长期未接入：CNN"
    assert data_line(health(cnn="UNAVAILABLE"), status="COMPLETED").startswith("数据：正常")
    assert "CNN 过期" in data_line(health(cnn="STALE"))
    assert "VIX 过期" in data_line(health(vix="STALE"))
    assert "VIX 缺失" in data_line(health(vix="UNAVAILABLE"))
    assert "新闻异常（0/2" in data_line(health(news="DEGRADED"))
    blocked = health() | {"panic_reentry": {"status": "BLOCKED"}}
    assert "恐慌小节 阻断（BLOCKED）" in data_line(blocked)

    stocks = (stock(entry="UNAVAILABLE"), stock("B", "UNAVAILABLE", "UNAVAILABLE"))
    sectors = (
        DigestSector(symbol="XLK", name="科技", group="sector"),
        DigestSector(symbol="theme:x", name="x", group="theme"),
    )
    line = data_line(health(unavailable_market=True), stocks=stocks, sectors=sectors)
    assert line == "数据：大盘技术分缺数、2 只股票无法评估、1 个板块缺数、1 个主题缺数"


def test_news_is_never_connected_only_when_every_channel_is():
    def line(observation, mode="MANUAL_RESEARCH"):
        value = digest(data_health=health(news="DEGRADED"))
        value.metadata["news_mode"] = mode
        channels = {"news": {"observation": None}, "sec": {"observation": observation}}
        value.data_health["news"]["symbols"] = {"A": {"source_coverage": {"channels": channels}}}
        return render_digest_summary(value)

    assert "长期未接入：新闻" in line(None)
    assert "长期未接入：新闻" in line({"reason": "source_not_configured"})
    assert "新闻异常" in line({"reason": "rate_limited"})
    assert "新闻异常" in line(None, mode="HISTORICAL_CUTOFF")


def sector(symbol, value, group="sector", name=None):
    return DigestSector(
        symbol=symbol, name=name or symbol, group=group, technical_score=score(value)
    )


def test_rankings_show_three_each_way_without_repeating():
    sectors = (
        *(sector(f"S{i}", i * 10) for i in range(1, 7)),
        sector("T1", 90, "theme"),
        sector("theme:exclude_or_review", 99, "theme", "exclude_or_review"),
    )
    text = summary(sectors=sectors)
    assert "\n最强：S6 S6 60、S5 S5 50、S4 S4 40\n最弱：S1 S1 10、S2 S2 20、S3 S3 30\n" in text
    assert "主题最强：T1 T1 90\n" in text and "主题最弱" not in text
    assert "排除" not in text


def test_rejection_reasons_and_coverage_add_up():
    checks = {"market_regime_open": False, "dip_yesterday": False, "is_candidate": False}
    stocks = (
        stock("A", rule_checks=checks),
        stock("B", rule_checks={"market_regime_open": False, "confirmation": True}),
        stock("C", rule_checks={"is_candidate": False}),
        stock("D", "UNAVAILABLE"),
        stock("E", "UNAVAILABLE", "UNAVAILABLE"),
        stock("F", "PENDING_VERIFICATION", "PENDING_VERIFICATION"),
        stock("G", "INACTIVE", "INACTIVE", reason="membership_ended"),
    )
    text = summary(stocks=stocks)
    assert "市场状态不允许 2、昨日没有回调 1、规则未通过 1（一只可有多个原因）" in text
    assert "覆盖：关注 7 = 完成评估 3 + 无法评估 2 + 待核验 1 + 不在有效名单 1" in text
    assert stock_reason(stocks[0]) == "市场状态不允许、昨日没有回调"
    assert stock_reason(stocks[-1]) == "已移出名单"


def test_old_json_renders_and_reading_entries_are_short(tmp_path):
    old = digest(stocks=(stock(),), pending_candidates=(stock(entry="PENDING_NEWS"),))
    payload = old.model_dump(mode="json")
    del payload["positions"], payload["market"]["regime_inputs"]
    loaded = DailyDigest.model_validate(payload | {"market": payload["market"] | {"regime": "RED"}})
    assert "持仓：未检查" in render_digest_summary(loaded)
    result = publish_digest(loaded, report_root=tmp_path, mode="live")
    for name in ("latest.md", "2026-06-30.md"):
        text = (tmp_path / name).read_text()
        assert "候选与待确认计划" in text and "digest.md)" in text
        assert "全部关注个股" not in text and "```json" not in text
        assert "```\n\n技术分表示趋势修复程度" in text
        assert len(text.splitlines()) < 150
    assert "全部关注个股" in Path(result["markdown"]).read_text()


def test_long_position_list_paginates_one_stock_per_line():
    rows = [(f"P{i:03}", "EXIT_STOP", "stop_touched_daily_bar", {}) for i in range(150)]
    value = digest(positions=digest_positions(report(*rows)))
    pages = render_digest_notifications(value, max_units=800)
    assert len(pages) > 1 and "\n".join(pages).count("止损离场") == 150


def test_fallback_notice_says_positions_were_not_checked():
    page = notification_pages({"status": "FAILED"}, "2026-06-30")
    assert "持仓：未检查" in page[0]


def test_panic_section_is_chinese_with_codes_and_no_trailing_separators():
    episode = {
        "alert_date": "2026-06-20",
        "state": "holding",
        "batches": "",
        "trigger": "",
        "decision": "",
        "exit_signal": "",
    }
    panic = {
        "status": "COMPLETED",
        "as_of": "2026-06-30",
        "market_regime": "RED",
        "signal_etf_states": {"SOXX": {"state": "ARMED"}},
        "active": [
            {
                "symbol": "AAA",
                "signal_etf": "SOXX",
                "route_mode": "panic_reentry",
                "episodes": [episode, episode | {"batches": "1", "exit_signal": "stop"}],
            }
        ],
    }
    lines = _panic_lines(panic)
    text = "\n".join(lines)
    assert "状态：完成（COMPLETED）" in text and "SOXX=待触发（ARMED）" in text
    assert "大盘状态：红灯（RED）" in text and "个股没有财报日期数据，不可执行" in text
    assert "earnings_data_available" not in text
    rows = [line for line in lines if line.startswith("- AAA")]
    assert rows[0].endswith("回合 2026-06-20 模拟持有（holding）")
    assert rows[1].endswith("模拟持有（holding），批次 1，止损（stop）")


@pytest.mark.parametrize(
    ("status", "value", "shown"),
    [
        ("AVAILABLE", 30.01, True),
        ("AVAILABLE", 30, False),
        ("AVAILABLE", 14.8, False),
        ("STALE", 35, True),
        ("UNAVAILABLE", None, False),
    ],
)
def test_vix_above_30_adds_a_reminder_that_does_not_change_the_answer(status, value, shown):
    vix = DigestValue(status=status, value=value, reason="" if value else "missing")
    text = summary(market=DigestMarket(vix=vix))
    assert ("VIX 高于 30，开始关注" in text) is shown
    assert ("旧值，先核对" in text) is (status == "STALE")
    assert buy_line(market=DigestMarket(vix=vix)) == buy_line(market=DigestMarket())
    blocked = summary(
        market=DigestMarket(vix=vix), status="BLOCKED", blocked_reasons=("bad_price",)
    )
    assert ("VIX 高于 30，开始关注" in blocked) is shown
