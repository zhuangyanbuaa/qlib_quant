# ruff: noqa: RUF001
"""Entry scan in the digest, Telegram and the summary page: order, wording and privacy."""

import json
from datetime import date
from pathlib import Path

import pytest
from test_daily_digest_reports import digest
from test_daily_summary import CHECKED_AT, DATE, index, put
from test_digest_summary import HOLD, market, report, stock

from quant_system.decision import trend_scan
from quant_system.decision.digest import DailyDigest, digest_positions, digest_trend
from quant_system.decision.digest_reports import entry_text, index_lines, render_digest_summary
from quant_system.operations.digest_notifications import render_digest_notifications, utf16_units


def entry(symbol="AAA", status="ACTIONABLE", reason="", **extra):
    return {
        "symbol": symbol,
        "trigger": "breakout",
        "decision": "accepted",
        "status": status,
        "reason": reason,
        "signal_close": 10.0,
        "S": 9.0,
        "atr14": 0.5,
        "stop_distance_pct": 0.1,
        "abandon_above": 10.3,
        "sector_etf": "XLK",
        "sector_name": "科技",
        "strength": 3.14,
    } | extra


def group(etf, name, strength, *symbols):
    return {"sector_etf": etf, "sector_name": name, "strength": strength, "symbols": list(symbols)}


def section(
    tmp_path, *entries, status="COMPLETED", research=(), index=(), reasons=(), dropped=None
):
    path = tmp_path / "trend_scan.json"
    path.write_text(
        json.dumps(
            {
                "status": status,
                "blocked_reasons": list(reasons),
                "entries": list(entries),
                "index": {"note": trend_scan.INDEX_NOTE, "entries": list(index)},
                "research": list(research),
                "dropped": dropped or {},
            }
        )
    )
    return {"status": status, "as_of": DATE, "artifact": str(path)}


def text(trend, **updates):
    return render_digest_summary(digest(trend_scan=trend, **updates))


def test_sector_fields_and_group_order() -> None:
    names = {"XLK": "科技", "SOXX": "半导体广泛", "XLE": "能源"}
    returns = {"XLK": 0.05, "SOXX": 0.12, "SPY": 0.02}
    fields = {
        symbol: trend_scan._sector_fields(etf, "QQQ", returns, names)
        for symbol, etf in (("ZZ", "XLK"), ("AA", "XLK"), ("NO", "QQQ"), ("OIL", "XLE"),
                            ("CHIP", "SOXX"))
    }  # fmt: skip
    assert fields["CHIP"]["strength"] == pytest.approx(10.0)
    assert fields["OIL"]["strength"] is None  # no ETF data
    groups = trend_scan._group_by_sector(fields)
    assert [(g["sector_etf"], g["symbols"]) for g in groups] == [
        ("SOXX", ["CHIP"]), ("XLK", ["AA", "ZZ"]), ("XLE", ["OIL"]), (None, ["NO"]),
    ]  # fmt: skip
    assert groups[-1]["sector_name"] == "无对应板块"


def test_order_red_market_actionable_first_and_note_once(tmp_path) -> None:
    trend = digest_trend(
        section(
            tmp_path,
            entry("AAA", "BLOCKED", "regime_red"),
            entry("BBB", strength=None),
            research=[
                group("XLK", "科技", 3.0, "AAA", "BBB"),
                group(None, "无对应板块", None, "C"),
            ],
            index=[entry("QQQ", "BLOCKED", "filtered:ma200", sector_etf=None)],
        )
    )
    body = text(
        trend, positions=digest_positions(report(HOLD)), market=market(), stocks=(stock(),)
    )
    marks = ["持仓：1 个", "今天的买点", "研究名单", "🌐 大盘"]
    marks.append("buy_the_dip 能不能买：不能。市场红灯")
    assert [body.index(m) for m in marks] == sorted(body.index(m) for m in marks)
    assert body.index("BBB 突破｜可买") < body.index("AAA 突破｜不可买：大盘红灯")
    assert "收盘 10.00｜S 9.00｜放弃线 10.30｜科技 XLK 未知" in body
    assert "科技 XLK +3.0：AAA BBB\n无对应板块：C\n" in body
    (line,) = [row for row in body.splitlines() if row.startswith("TQQQ（看 QQQ）：QQQ 突破")]
    assert "不在 200 日均线上方" in line and trend_scan.INDEX_NOTE in body
    assert "SOXL（看 SOXX）：没有触发" in body
    assert body.count("quant trade check --symbol X") == 1


def test_no_entries_and_no_holdings(tmp_path) -> None:
    body = text(digest_trend(section(tmp_path)), positions=digest_positions(report()))
    assert "今天没有个股买点" in body and "交易日志里没有持仓" in body
    assert "TQQQ（看 QQQ）：没有触发\nSOXL（看 SOXX）：没有触发\n" in body


def test_index_products_say_buyable_unknown_or_expired_and_stocks_name_their_products(tmp_path):
    trend = digest_trend(
        section(
            tmp_path,
            entry("NVDA", products=["NVDL", "NVDU"]),
            index=[entry("QQQ")],
            dropped={"SOXX": ["price_unavailable:SOXX"]},
        )
    )
    assert index_lines(trend)[0].startswith("TQQQ（看 QQQ）：QQQ 突破｜可买（未检查仓位）")
    assert index_lines(trend)[1] == "SOXL（看 SOXX）：缺数据，不能判断"  # not "没有触发"
    assert "已过期" in index_lines(trend, expired=True)[0]
    assert "放弃线 10.30｜两倍产品 NVDL/NVDU｜科技" in text(trend)


@pytest.mark.parametrize("status", ["BLOCKED", "UNAVAILABLE", None])
def test_unjudged_scan_never_says_there_are_no_entries(tmp_path, status) -> None:
    if status == "BLOCKED":
        trend = digest_trend(
            section(tmp_path, status=status, reasons=["critical_price_unavailable:SPY"])
        )
        why = "关键价格缺失或不可靠:SPY"
    elif status:
        failed = {"status": status, "as_of": DATE, "error_type": "KeyError", "error": "/secret"}
        trend, why = digest_trend(failed), "KeyError"
        assert "/secret" not in json.dumps(trend)
    else:
        trend, why = {}, "本次没有结果"
    body = text(trend)
    assert "不能判断" in body and why in body and "没有个股买点" not in body
    assert "没有触发" not in body


def test_old_digest_loads_and_digest_keeps_only_whitelisted_keys(tmp_path) -> None:
    payload = digest().model_dump(mode="json")
    del payload["trend_scan"]
    assert DailyDigest.model_validate(payload).trend_scan == {}
    private = {"quantity": 987, "average_entry_price": 123.45, "account_cash": 5000}
    trend = digest_trend(section(tmp_path, entry(**private)))
    assert not set(private) & set(trend["entries"][0])
    checked = report(("AAA", "EXIT_TRAIL", "trail_broken", {"stop_line": 77.77}))
    body = text(trend, positions=digest_positions(checked))
    for secret in ("987", "123.45", "5000", "77.77"):
        assert secret not in body


def test_long_research_list_stays_within_the_page_limit(tmp_path) -> None:
    research = [
        group(f"E{i:02}", "行业", float(-i), *(f"S{i:02}{j:02}" for j in range(20)))
        for i in range(12)
    ]
    value = digest(trend_scan=digest_trend(section(tmp_path, research=research)))
    pages = render_digest_notifications(value)
    assert len(pages) <= 2 and all(utf16_units(page) <= 3800 for page in pages)
    assert "\n".join(pages).count("行业 E") == 12  # one line per sector


def page(tmp_path: Path, date=DATE):
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_daily_summary\n"
        f"_render_daily_summary(Path({str(tmp_path)!r}), {date!r})\n",
        default_timeout=30,
    ).run()
    assert not app.exception
    return app


def test_page_order_and_entries(tmp_path, monkeypatch) -> None:
    from quant_system.domain.clocks import NyseSessionClock

    monkeypatch.setattr(
        NyseSessionClock, "latest_completed_session", lambda *a: date.fromisoformat(DATE)
    )
    trend = digest_trend(
        section(tmp_path, entry(), research=[group("XLK", "科技", 3.0, "AAA")])
    )
    index(tmp_path, at=CHECKED_AT, digest={"trend_scan": trend})
    app = page(tmp_path)
    titles = [s.value for s in app.subheader]
    order = ["持仓", "今天的买点（`trend_pullback`）", "研究名单（过了全部过滤，不是买点）",
             "大盘", "重要指标（收盘）", "数据状态"]  # fmt: skip
    assert [t for t in titles if t in order] == order
    assert titles.index("`buy_the_dip` 与现有提醒（不是买入许可）") > titles.index("大盘")
    shown = " ".join(m.value for m in app.markdown)
    assert "可买（未检查仓位）" in shown and "科技 XLK +3.0：AAA" in shown


def test_page_shows_the_holding_stop_line(tmp_path) -> None:
    index(tmp_path)
    row = {
        "symbol": "AAA",
        "recommended_action": "HOLD",
        "quantity": 1,
        "exit_rule": "trail",
        "stop_line": 9.5,
        "stop_distance_pct": 4.0,
        "sessions_held": 3,
        "max_sessions": 60,
    }
    check = {
        "metadata": {"generated_at_utc": CHECKED_AT, "run_id": "r", "market_regime": "GREEN"},
        "positions": [row | {"stop_price": 9.5}],
    }
    put(tmp_path, "main", "positions.json", check)
    frames = " ".join(f.value.to_string() for f in page(tmp_path).dataframe)
    for shown in ("移动止盈", "9.50", "4.00", "3/60"):
        assert shown in frames


@pytest.mark.parametrize("main", [True, False])
def test_page_without_a_scan_does_not_say_no_entries(tmp_path, main) -> None:
    if main:
        index(tmp_path)
    app = page(tmp_path)
    shown = [e.value for e in (*app.warning, *app.markdown)]
    assert any("不能判断" in v for v in shown) and "今天没有个股买点" not in shown


def test_dropped_stocks_are_listed_and_never_read_as_no_entry(tmp_path) -> None:
    dropped = {f"S{i:02}": [f"price_unavailable:S{i:02}"] for i in range(12, 0, -1)}
    trend = digest_trend(section(tmp_path, dropped=dropped))
    assert trend["dropped"][0] == {"symbol": "S01", "reason": "price_unavailable"}
    body = text(trend)
    assert "12 只缺数据，没有检查：S01、" in body and "S10 等 12 只" in body and "S11" not in body
    assert "已检查的股票里没有买点" in body and "已检查的股票里没有通过全部过滤的" in body
    assert "今天没有" not in body
    index(tmp_path, digest={"trend_scan": trend})
    app = page(tmp_path)
    shown = " ".join(e.value for e in (*app.markdown, *app.warning, *app.caption))
    assert "S12" in shown and "S12 价格缺失" in shown and "今天没有" not in shown


def test_stale_page_marks_every_entry_expired(tmp_path) -> None:
    trend = digest_trend(section(tmp_path, entry(), index=[entry("QQQ")]))
    index(tmp_path, digest={"trend_scan": trend})
    shown = " ".join(m.value for m in page(tmp_path).markdown)  # DATE is now in the past
    assert shown.count("已过期") == 2 and "可买" not in shown


def test_revision_is_stamped_and_expires_after_the_order_session(tmp_path) -> None:
    trend = digest_trend(section(tmp_path, entry()))
    value = digest(trend_scan=trend, generated="2026-07-01T14:00:00+00:00")
    value.metadata["publication_kind"] = "gate"
    body = render_digest_summary(value)
    assert "今天的买点（trend_pullback）（06-30 收盘检查）" in body and "可买" in body
    value.metadata["evaluated_at_utc"] = "2026-07-01T20:00:00+00:00"
    body = render_digest_summary(value)
    assert "AAA 突破｜已过期" in body and "可买" not in body


def test_tier_shows_both_rows_of_a_symbol_with_gates_and_no_account_figures(tmp_path, monkeypatch):
    from quant_system.domain.clocks import NyseSessionClock

    rows = [entry(status="BLOCKED", reason="regime_red"), entry()]
    plain = digest_trend(section(tmp_path, *rows))
    assert "active_tier" not in plain and all("gate" not in r for r in plain["entries"])
    assert entry_text(plain["entries"][0]).startswith("AAA 突破｜可买（未检查仓位）｜收盘")
    assert "档位" not in text(plain) and "买点：" not in text(plain)

    path = Path(section(tmp_path, *rows)["artifact"])
    scan = json.loads(path.read_text()) | {"active_tier": "high"}
    scan["entries"][0]["gate"], scan["entries"][1]["gate"] = "strict", "loose"
    path.write_text(json.dumps(scan))
    trend = digest_trend({"status": "COMPLETED", "as_of": DATE, "artifact": str(path)})
    body = text(trend, positions=digest_positions(report(HOLD)))
    assert "AAA 突破｜买点：放宽，未见改善｜可买" in body
    assert "AAA 突破｜买点：现行｜不可买：大盘红灯" in body
    assert body.count("档位：高") == 1 and "底仓" not in body and "个股合计" not in body

    monkeypatch.setattr(
        NyseSessionClock, "latest_completed_session", lambda *a: date.fromisoformat(DATE)
    )
    index(tmp_path, at=CHECKED_AT, digest={"trend_scan": trend})
    app = page(tmp_path)
    shown = "\n".join(m.value for m in app.markdown)
    assert "买点：放宽，未见改善" in shown and "买点：现行" in shown
    assert [c.value for c in app.caption].count("档位：高") == 1
