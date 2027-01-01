# ruff: noqa: RUF001
import json
import os
import sqlite3
from datetime import UTC, datetime
from datetime import date as date_type
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from quant_system.decision.daily_summary import load_daily_summary
from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import get_settings
from quant_system.storage.sqlite import OperationsRegistry

DATE = "2026-12-23"
NOW = datetime(2026, 12, 23, 23, tzinfo=UTC)  # DATE has closed, the next session has not
CHECKED_AT = f"{DATE}T22:00:00+00:00"


def put(root, run, name, data, date=DATE):
    path = root / "reports/daily" / date / run / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def index(root, at=CHECKED_AT, run="main", **extra):
    meta = {"generated_at_utc": at, "signal_session": DATE, "run_id": run}
    data = {"metadata": meta, "status": "COMPLETED", "summary": {"candidate_count": 3}} | extra
    return put(root, run, "daily_index.json", data)


def digest(root, status, at, run="d", reason="why"):
    data = {"metadata": {"generated_at_utc": at}, "status": status, "blocked_reasons": [reason]}
    put(root, run, "digest.json", data)


def row(symbol="AAA", **extra):
    base = {
        "symbol": symbol,
        "quantity": 5,
        "average_entry_price": 10.0,
        "current_close": 11.0,
        "unrealized_return_pct": 10.0,
        "unrealized_pnl": 5.0,
        "stop_price": 9.0,
        "recommended_action": "HOLD",
        "primary_reason": "exit_rules_not_triggered",
        "unchecked_sessions": [],
    }
    return base | extra


def positions(root, *rows, at=CHECKED_AT, run="main", regime="GREEN"):
    meta = {"generated_at_utc": at, "run_id": run, "market_regime": regime}
    return put(root, run, "positions.json", {"metadata": meta, "positions": list(rows)})


def journal(root, *fills):
    """fills: (symbol, side, quantity, recorded_at)."""
    path = root / "db/operations.sqlite"
    with OperationsRegistry(path) as registry:
        registry.initialize_journal()
    with sqlite3.connect(path) as connection:
        for i, (symbol, side, quantity, recorded) in enumerate(fills):
            connection.execute(
                "INSERT INTO fills_manual (fill_id, symbol, side, quantity, price, commission,"
                " fill_time_utc, stop_price, created_at_utc) VALUES (?,?,?,?,10,0,?,9,?)",
                (f"{recorded}-{i}", symbol, side, quantity, "2026-12-22T01:00:00+00:00", recorded),
            )
    connection.close()


BUY = ("AAA", "BUY", 5, f"{DATE}T21:00:00+00:00")


def healthy(root):
    index(root)
    positions(root, row())
    journal(root, BUY)


def load(root, date=DATE):
    return load_daily_summary(root, date, NOW)


def text(result):
    return "\n".join(result["messages"])


def test_green_needs_report_check_and_journal(tmp_path):
    healthy(tmp_path)
    result = load(tmp_path)
    assert (result["level"], result["messages"]) == ("green", ["没有需要处理的持仓"])
    assert result["positions"]["rows"][0]["处理"] == "持有（HOLD）"
    assert result["reminders"]["candidate_count"] == 3


def test_green_with_empty_journal_says_so(tmp_path):
    index(tmp_path)
    positions(tmp_path)
    journal(tmp_path)
    result = load(tmp_path)
    assert (result["level"], result["messages"]) == ("green", ["日志里没有持仓"])
    assert result["positions"]["message"] == "日志为空"
    assert result["risk"] is None


def test_closed_out_journal_names_last_fill_in_new_york(tmp_path):
    index(tmp_path)
    positions(tmp_path)
    journal(tmp_path, BUY, ("AAA", "SELL", 5, f"{DATE}T21:30:00+00:00"))
    assert "最后一笔成交 2026-12-21" in load(tmp_path)["positions"]["message"]


@pytest.mark.parametrize("status", ["BLOCKED", "FAILED"])
def test_block_after_success_is_red_and_hides_reminders(tmp_path, status):
    healthy(tmp_path)
    digest(tmp_path, status, f"{DATE}T22:30:00+00:00")
    result = load(tmp_path)
    assert result["level"] == "red"
    assert result["messages"] == [f"{DATE} 数据阻断，没有结论", "原因：why"]
    assert result["reminders"] is None and result["risk"] is None
    assert list(result["positions"]["rows"][0]) == ["代码", "股数", "成本", "止损（已录）"]


@pytest.mark.parametrize("kind", ["gate", "research"])
def test_block_of_any_publication_kind_counts(tmp_path, kind):
    healthy(tmp_path)
    put(
        tmp_path,
        "d",
        "digest.json",
        {
            "metadata": {
                "generated_at_utc": f"{DATE}T22:30:00+00:00",
                "publication_kind": kind,
            },
            "status": "BLOCKED",
        },
    )
    assert load(tmp_path)["level"] == "red"


def test_success_after_block_is_not_red(tmp_path):
    healthy(tmp_path)
    digest(tmp_path, "BLOCKED", f"{DATE}T20:00:00+00:00")
    assert load(tmp_path)["level"] == "green"


def test_block_without_main_report_wins_over_missing_report(tmp_path):
    digest(tmp_path, "BLOCKED", CHECKED_AT)
    assert "数据阻断" in text(load(tmp_path))


def test_missing_and_broken_main_report(tmp_path):
    assert load(tmp_path)["messages"] == [f"{DATE} 没有主日报"]
    put(tmp_path, "x", "daily_index.json", "{broken")
    result = load(tmp_path)
    assert (result["level"], result["messages"]) == ("red", ["日报损坏"])
    assert result["skipped"] == [f"{DATE}/x/daily_index.json"]


def test_bad_json_is_skipped_and_named(tmp_path):
    healthy(tmp_path)
    put(tmp_path, "zz", "daily_index.json", "[]")
    put(tmp_path, "zz", "positions.json", "{")
    result = load(tmp_path)
    assert result["level"] == "yellow" and len(result["skipped"]) == 2
    assert result["messages"] == ["有 2 个报告文件损坏，结论可能不完整"]


def test_bad_digest_alone_rules_out_green_and_joins_other_yellows(tmp_path):
    healthy(tmp_path)
    put(tmp_path, "zz", "digest.json", "{")
    assert load(tmp_path)["messages"] == ["有 1 个报告文件损坏，结论可能不完整"]
    result = load_daily_summary(tmp_path, DATE, datetime(2026, 12, 28, 23, tzinfo=UTC))
    assert "旧报告" in text(result) and "损坏" in text(result)


def test_bad_risk_worksheet_counts_only_with_holdings(tmp_path):
    index(tmp_path)
    positions(tmp_path)
    journal(tmp_path)
    put(tmp_path, "r", "portfolio_risk.json", "{")
    assert load(tmp_path)["level"] == "green"
    positions(tmp_path, row())
    journal(tmp_path, BUY)
    assert load(tmp_path)["messages"] == ["有 1 个报告文件损坏，结论可能不完整"]


@pytest.mark.parametrize("at", [f"{DATE}T21:30:00+00:00", CHECKED_AT])
def test_check_not_later_than_skipping_run_does_not_count(tmp_path, at):
    index(tmp_path, components={"positions": {"status": "SKIPPED"}})
    positions(tmp_path, row(), at=at, run="earlier")
    journal(tmp_path, ("AAA", "BUY", 5, f"{DATE}T20:00:00+00:00"))
    result = load(tmp_path)
    assert result["messages"] == ["持仓未检查"]
    assert result["positions"]["check"] is None
    assert result["positions"]["rows"][0]["处理"] == "未检查"


def test_newest_is_by_generation_time_not_mtime(tmp_path):
    healthy(tmp_path)
    old = index(tmp_path, at=f"{DATE}T01:00:00+00:00", run="old", summary={"candidate_count": 99})
    os.utime(old, (2e9, 2e9))
    stale = positions(
        tmp_path, row(recommended_action="EXIT_STOP"), at=f"{DATE}T21:30:00+00:00", run="old"
    )
    os.utime(stale, (2e9, 2e9))
    result = load(tmp_path)
    assert result["reminders"]["candidate_count"] == 3 and result["level"] == "green"


def test_yellow_reasons_are_all_listed(tmp_path):
    index(tmp_path)
    positions(
        tmp_path,
        row(recommended_action="EXIT_STOP"),
        row("BBB", primary_reason="stop_touched_on_entry_day_unverified"),
        row("CCC", unchecked_sessions=["2026-12-22"]),
    )
    journal(tmp_path, BUY)
    result = load_daily_summary(tmp_path, DATE, datetime(2026, 12, 28, 23, tzinfo=UTC))
    assert result["level"] == "yellow"
    for part in (
        f"旧报告（{DATE}），最近收盘是 2026-12-28",
        "1 个持仓需要处理",
        "2 个持仓待核对",
        "检查后日志有变化",
    ):
        assert part in text(result)
    hints = [r["待核对"] for r in result["positions"]["rows"]]
    assert hints == ["", "入场日触及止损，未核实", "未核对交易日：2026-12-22"]


def test_skipped_positions_component_is_not_green(tmp_path):
    index(tmp_path, components={"positions": {"status": "SKIPPED"}})
    journal(tmp_path, BUY)
    result = load(tmp_path)
    assert result["level"] == "yellow" and "持仓未检查" in text(result)
    assert result["positions"]["rows"][0]["现价"] == "未知"


def test_separate_positions_run_is_used(tmp_path):
    index(tmp_path, components={"positions": {"status": "SKIPPED"}})
    positions(tmp_path, row(), at=f"{DATE}T22:10:00+00:00", run="rerun")
    journal(tmp_path, BUY)
    result = load(tmp_path)
    assert result["level"] == "green" and result["positions"]["check"]["run_id"] == "rerun"


def test_fill_recorded_after_check(tmp_path):
    index(tmp_path)
    positions(tmp_path, row())
    # Same symbol and share count, so only the recording time gives it away.
    journal(
        tmp_path,
        BUY,
        ("AAA", "SELL", 5, f"{DATE}T22:40:00+00:00"),
        ("AAA", "BUY", 5, f"{DATE}T22:41:00+00:00"),
    )
    assert f"quant decision positions --date {DATE}" in text(load(tmp_path))


@pytest.mark.parametrize("checked", [[row(quantity=4)], [row("ZZZ")], []])
def test_holdings_mismatch_is_flagged(tmp_path, checked):
    index(tmp_path)
    positions(tmp_path, *checked)
    journal(tmp_path, BUY)
    assert "检查后日志有变化" in text(load(tmp_path))


def test_missing_price_and_split_rows_show_unknown(tmp_path):
    index(tmp_path)
    positions(
        tmp_path,
        row(primary_reason="missing_price_bar", recommended_action="REVIEW_MISSING_PLAN"),
        row(
            "BBB",
            primary_reason="split_since_recorded:2026-12-22",
            recommended_action="REVIEW_MISSING_PLAN",
        ),
    )
    journal(tmp_path, BUY, ("BBB", "BUY", 5, BUY[3]))
    missing, split = load(tmp_path)["positions"]["rows"]
    for item in (missing, split):
        assert item["现价"] == "未知" and item["浮动盈亏 %"] == "未知"
    assert missing["止损"] == "9.00" and split["止损"] == "9.00（拆股前数值）"


def test_missing_database_is_unreadable_and_not_created(tmp_path):
    index(tmp_path)
    positions(tmp_path, row())
    (tmp_path / "db").mkdir()
    result = load(tmp_path)
    assert "交易日志不可读" in text(result) and result["level"] == "yellow"
    assert not list((tmp_path / "db").iterdir())


def test_missing_table_and_oversell_are_unreadable(tmp_path):
    index(tmp_path)
    positions(tmp_path)
    (tmp_path / "db").mkdir()
    sqlite3.connect(tmp_path / "db/operations.sqlite").close()
    assert "交易日志不可读" in text(load(tmp_path))
    journal(tmp_path, ("AAA", "SELL", 1, BUY[3]))
    assert "交易日志不可读" in text(load(tmp_path))


def worksheet(root, date, cutoff, run="r", **extra):
    data = {
        "session": date,
        "data_cutoff_utc": cutoff,
        "status": "SUCCESS",
        "blocked_reasons": [],
        "violations": [],
        "unconfigured_rules": [],
        "assumed_1x": [],
        "stress_tests": [],
    } | extra
    put(root, run, "portfolio_risk.json", data, date=date)


def test_risk_selection_and_stale_mark(tmp_path):
    healthy(tmp_path)
    assert load(tmp_path)["risk"] == {"command": "quant portfolio risk", "status": None}
    worksheet(tmp_path, "2026-12-22", f"{DATE}T23:00:00+00:00", run="earlier")
    worksheet(tmp_path, "2026-12-24", f"{DATE}T23:00:00+00:00", run="future")
    risk = load(tmp_path)["risk"]
    assert risk["session"] == "2026-12-22" and risk["stale"]
    worksheet(tmp_path, DATE, f"{DATE}T22:00:00+00:00", run="b")
    worksheet(tmp_path, DATE, f"{DATE}T20:00:00+00:00", run="c", status="BLOCKED")
    risk = load(tmp_path)["risk"]
    assert (risk["session"], risk["status"], risk["stale"]) == (DATE, "SUCCESS", False)


def test_risk_older_than_last_fill_is_stale(tmp_path):
    healthy(tmp_path)
    worksheet(tmp_path, DATE, f"{DATE}T20:00:00+00:00")
    assert load(tmp_path)["risk"]["stale"]


def test_blocked_risk_never_claims_no_violations(tmp_path):
    healthy(tmp_path)
    worksheet(tmp_path, DATE, CHECKED_AT, status="BLOCKED", blocked_reasons=["no_cash"])
    risk = load(tmp_path)["risk"]
    assert risk["violations"] is None and risk["blocked_reasons"] == ["no_cash"]


@pytest.mark.parametrize(
    ("panic", "status"),
    [(None, "未生成"), ({"status": "UNAVAILABLE"}, "UNAVAILABLE")],
)
def test_panic_section_missing_or_unavailable(tmp_path, panic, status):
    index(tmp_path, **({} if panic is None else {"panic_reentry": panic}))
    assert load(tmp_path)["reminders"]["panic"] == {"status": status}


def test_panic_counts(tmp_path):
    counts = {"with_trigger": 2, "blocked": 0, "symbols": 5}
    panic = {"status": "COMPLETED", "counts": counts, "active_total": 9}
    index(tmp_path, panic_reentry=panic)
    assert load(tmp_path)["reminders"]["panic"] == {
        "status": "COMPLETED",
        "triggered": 2,
        "active_total": 9,
        "blocked_note": None,
    }


def test_degraded_reasons(tmp_path):
    health = {
        "market_context": {"vix": {"status": "UNAVAILABLE", "reason": "late"}},
        "technical": {"unavailable_market": True, "unavailable_stocks": 4},
    }
    index(
        tmp_path,
        status="DEGRADED",
        data_health={"news": {"status": "DEGRADED"}},
        digest={"data_health": health},
    )
    reasons = "\n".join(load(tmp_path)["data_status"]["degraded_reasons"])
    for part in ("新闻", "VIX不可用：late", "大盘技术分缺数", "个股缺数：4 个"):
        assert part in reasons


def test_old_format_reason_is_unknown(tmp_path):
    index(tmp_path, status="DEGRADED", data_health={"news": {"status": "DEGRADED"}})
    result = load(tmp_path)
    [reason] = result["data_status"]["degraded_reasons"]
    assert reason.startswith("新闻数据降级")
    index(tmp_path, status="DEGRADED")
    assert load(tmp_path)["data_status"]["degraded_reasons"] == ["原因未知"]
    assert result["reminders"]["research_candidate_count"] == "未知"


def pin_latest_session(monkeypatch, day):
    latest = date_type.fromisoformat(day)
    monkeypatch.setattr(NyseSessionClock, "latest_completed_session", lambda self, now: latest)


def run_app(root, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(root))
    get_settings.cache_clear()
    try:
        script = str(Path("apps/decision_dashboard.py").resolve())
        return AppTest.from_file(script, default_timeout=30).run()
    finally:
        get_settings.cache_clear()


def page_text(app):
    kinds = ("error", "warning", "success", "info", "caption", "subheader", "markdown")
    return "\n".join(str(e.value) for kind in kinds for e in getattr(app.tabs[0], kind))


@pytest.mark.parametrize(("level", "element"), [("red", "error"), ("yellow", "warning"),
                                                ("green", "success")])  # fmt: skip
def test_app_renders_each_level(tmp_path, monkeypatch, level, element):
    pin_latest_session(monkeypatch, DATE if level != "yellow" else "2026-12-24")
    date = DATE
    meta = {"generated_at_utc": CHECKED_AT, "signal_session": date, "run_id": "main"}
    if level == "red":
        put(tmp_path, "d", "digest.json", {"metadata": meta, "status": "BLOCKED"}, date=date)
    else:
        put(tmp_path, "main", "daily_index.json", {"metadata": meta, "status": "COMPLETED"},
            date=date)  # fmt: skip
        put(tmp_path, "main", "positions.json", {"metadata": meta, "positions": [],
            "counts": {"open_position_count": 0, "action_required_count": 0, "hold_count": 0}},
            date=date)  # fmt: skip
    journal(tmp_path)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert app.tabs[0].label == "今日结论" and app.tabs[1].label == "候选概览"
    assert len(getattr(app.tabs[0], element)) >= 1


def test_other_tabs_skip_a_bad_newest_file(tmp_path):
    from apps.decision_dashboard import _latest_json

    good = put(tmp_path, "a", "premarket.json", {"ok": 1})
    bad = put(tmp_path, "b", "premarket.json", "{")
    os.utime(good, (1, 1))
    os.utime(bad, (2, 2))
    assert _latest_json(tmp_path / "reports/daily" / DATE, "premarket.json") == {"ok": 1}


@pytest.mark.parametrize("with_report", [False, True])
def test_opening_dashboard_does_not_create_journal(tmp_path, monkeypatch, with_report):
    if with_report:  # no positions.json: the Portfolio tab falls back to the journal
        index(tmp_path)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        script = str(Path("apps/decision_dashboard.py").resolve())
        app = AppTest.from_file(script, default_timeout=30).run()
    finally:
        get_settings.cache_clear()
    assert not app.exception
    assert any(w.value == "交易日志不可读" for w in app.warning)
    assert not (tmp_path / "db/operations.sqlite").exists()


def test_latest_block_counts_not_the_first_file(tmp_path):
    healthy(tmp_path)
    digest(tmp_path, "BLOCKED", f"{DATE}T20:00:00+00:00", run="a", reason="old")
    digest(tmp_path, "BLOCKED", f"{DATE}T22:30:00+00:00", run="b", reason="new")
    assert load(tmp_path)["messages"] == [f"{DATE} 数据阻断，没有结论", "原因：new"]


@pytest.mark.parametrize(
    ("extra", "expected", "clean"),
    [
        ({}, [], True),
        ({"unconfigured_rules": ["max_x"]}, ["未检查（未设置限额）：max_x"], False),
        ({"violations": None}, None, False),
        ({"assumed_1x": ["ZZZ"]}, ["损失可能被低估：ZZZ"], True),
    ],
)
def test_risk_notes(tmp_path, extra, expected, clean):
    healthy(tmp_path)
    worksheet(tmp_path, DATE, CHECKED_AT, **extra)
    result = load(tmp_path)
    if expected is None:  # a null list is not a readable worksheet
        assert result["risk"]["status"] is None and result["level"] == "yellow"
        return
    notes = "\n".join(result["risk"]["notes"])
    assert all(part in notes for part in expected)
    assert ("无违规项" in notes) is clean


def test_risk_warnings_show_as_text_and_old_worksheets_have_none(tmp_path):
    healthy(tmp_path)
    worksheet(tmp_path, DATE, CHECKED_AT, warnings=["split_since_fill:MUU:2026-07-01"])
    notes = "\n".join(load(tmp_path)["risk"]["notes"])
    assert "拆股" in notes and "MUU:2026-07-01" in notes and "split_since_fill" not in notes


@pytest.mark.parametrize("key", ["violations", "unconfigured_rules"])
def test_risk_missing_key_is_unknown(tmp_path, key):
    healthy(tmp_path)
    data = {"session": DATE, "data_cutoff_utc": CHECKED_AT, "status": "SUCCESS",
            "violations": [], "unconfigured_rules": [], "assumed_1x": []}  # fmt: skip
    del data[key]
    put(tmp_path, "r", "portfolio_risk.json", data)
    notes = load(tmp_path)["risk"]["notes"]
    assert "违规项：未知" in notes and "无违规项" not in notes


@pytest.mark.parametrize(
    ("counts", "note"),
    [
        ({"blocked": 3, "symbols": 8}, "3/8 个代码数据阻断，未检查"),
        ({"blocked": 0, "symbols": 8}, None),
        ({"symbols": 8}, "数据阻断的代码数：未知"),
        ({"blocked": 0}, "数据阻断的代码数：未知"),
    ],
)
def test_panic_blocked_symbols(tmp_path, counts, note):
    index(tmp_path, panic_reentry={"status": "COMPLETED", "counts": counts})
    assert load(tmp_path)["reminders"]["panic"]["blocked_note"] == note


@pytest.mark.parametrize("regime", ["UNKNOWN", None])
def test_unknown_regime_with_held_rows(tmp_path, regime):
    index(tmp_path)
    positions(tmp_path, row(), regime=regime)
    journal(tmp_path, BUY)
    assert load(tmp_path)["messages"] == ["市场状态未知，防御轮换未检查"]


def test_unknown_regime_without_rows_is_irrelevant(tmp_path):
    index(tmp_path)
    positions(tmp_path, regime="UNKNOWN")
    journal(tmp_path)
    assert load(tmp_path)["level"] == "green"


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("daily_index.json", {"status": 1}),
        ("digest.json", {"status": ["BLOCKED"]}),
        ("digest.json", {"status": "BLOCKED", "blocked_reasons": 5}),
        ("positions.json", {"positions": [row(symbol=1)]}),
        ("positions.json", {"positions": [row(recommended_action=None)]}),
        ("positions.json", {"positions": [row(unchecked_sessions=1)]}),
        ("portfolio_risk.json", {"session": 20261223}),
        ("portfolio_risk.json", {"session": "zzz"}),
        ("portfolio_risk.json", {"session": DATE, "violations": 3}),
    ],
)
def test_wrong_field_types_are_skipped(tmp_path, name, data):
    healthy(tmp_path)
    meta = {"generated_at_utc": f"{DATE}T22:30:00+00:00"}
    put(tmp_path, "zz", name, {"metadata": meta, "data_cutoff_utc": CHECKED_AT} | data)
    result = load(tmp_path)
    assert result["skipped"] == [f"{DATE}/zz/{name}"] and result["level"] == "yellow"


def test_bad_worksheet_of_another_date_is_ignored(tmp_path):
    healthy(tmp_path)
    put(tmp_path, "r", "portfolio_risk.json", {"session": 1}, date="2026-12-22")
    assert load(tmp_path)["level"] == "green"


def test_future_date_is_not_green(tmp_path):
    healthy(tmp_path)
    result = load_daily_summary(tmp_path, DATE, datetime(2026, 12, 22, 23, tzinfo=UTC))
    assert result["messages"] == ["所选日期晚于最近收盘日（2026-12-22）"]


def test_sold_after_check_still_lists_checked_rows(tmp_path):
    index(tmp_path)
    positions(tmp_path, row())
    journal(tmp_path)
    block = load(tmp_path)["positions"]
    assert block["message"] == "日志为空" and block["rows"][0]["代码"] == "AAA"


def test_main_report_status_missing_or_degraded(tmp_path):
    healthy(tmp_path)
    index(tmp_path, status="DEGRADED")
    assert load(tmp_path)["messages"] == ["没有需要处理的持仓；数据有缺，见下方“数据状态”"]
    put(tmp_path, "main", "daily_index.json", {"metadata": {"generated_at_utc": CHECKED_AT}})
    assert load(tmp_path)["messages"] == ["主日报状态未知"]


def test_old_date_gets_no_rerun_or_risk_command(tmp_path):
    healthy(tmp_path)
    journal(tmp_path, ("BBB", "BUY", 1, f"{DATE}T21:05:00+00:00"))
    later = datetime(2026, 12, 28, 23, tzinfo=UTC)
    result = load_daily_summary(tmp_path, DATE, later)
    assert "下表以当天的检查为主" in text(result)
    assert "quant decision" not in text(result)
    assert result["risk"]["command"] is None


def test_any_non_available_market_context_is_listed(tmp_path):
    health = {"market_context": {"vix": {"status": "STALE", "reason": "old"}}}
    index(tmp_path, status="DEGRADED", digest={"data_health": health})
    assert load(tmp_path)["data_status"]["degraded_reasons"] == ["VIX不可用：old"]


def test_app_shows_risk_reminders_and_blocked_worksheet(tmp_path, monkeypatch):
    pin_latest_session(monkeypatch, DATE)
    index(tmp_path, panic_reentry={"status": "COMPLETED", "counts": {"blocked": 1, "symbols": 4}})
    positions(tmp_path, row())
    journal(tmp_path, BUY)
    worksheet(tmp_path, "2026-12-22", CHECKED_AT, status="BLOCKED", blocked_reasons=["no_cash"])
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    shown = page_text(app)
    for part in ("旧底稿，仅供参考", "阻断原因：no_cash", "现有提醒", "规则通过的候选：3 个",
                 "1/4 个代码数据阻断"):  # fmt: skip
        assert part in shown
    assert "无违规项" not in shown


def test_app_shows_unchecked_limits(tmp_path, monkeypatch):
    pin_latest_session(monkeypatch, DATE)
    healthy(tmp_path)
    worksheet(tmp_path, DATE, CHECKED_AT, unconfigured_rules=["max_x"], assumed_1x=["AAA"])
    shown = page_text(run_app(tmp_path, monkeypatch))
    assert "未检查（未设置限额）：max_x" in shown and "损失可能被低估：AAA" in shown
    assert "无违规项" not in shown


def test_app_red_shows_the_reason(tmp_path, monkeypatch):
    digest(tmp_path, "BLOCKED", CHECKED_AT)
    shown = page_text(run_app(tmp_path, monkeypatch))
    assert "数据阻断，没有结论" in shown and "原因：why" in shown


def test_app_keeps_other_tabs_when_summary_fails(tmp_path, monkeypatch):
    from quant_system.decision import daily_summary

    def boom(*args):
        raise RuntimeError("x")

    index(tmp_path)
    monkeypatch.setattr(daily_summary, "load_daily_summary", boom)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert [e.value for e in app.tabs[0].error] == ["今日结论生成失败，状态未知：RuntimeError"]
    assert app.tabs[1].header[0].value == "候选概览"


def test_app_warns_about_skipped_files_once(tmp_path, monkeypatch):
    index(tmp_path)
    put(tmp_path, "zz", "premarket.json", "{")
    app = run_app(tmp_path, monkeypatch)
    hits = [w.value for w in app.warning if "premarket.json" in w.value]
    assert hits == [f"跳过无法读取的报告文件：{DATE}/zz/premarket.json"]


@pytest.mark.parametrize("held", [True, False], ids=["holdings", "all_cash"])
def test_risk_tier_block_reaches_the_page_only_when_saved(tmp_path, monkeypatch, held):
    money = {"used": 100.0, "used_pct": 0.1, "cap_pct": 0.3, "over": False}
    tier = {
        "active_tier": "high",
        "base": [],
        "stocks": money,
        "names": {"used": 1, "max": 8, "over": False},
    }
    if held:
        healthy(tmp_path)
    else:
        index(tmp_path)
        positions(tmp_path)
        journal(tmp_path)
    old = {"session": DATE, "status": "SUCCESS", "data_cutoff_utc": CHECKED_AT, "violations": []}
    put(tmp_path, "r", "portfolio_risk.json", old)
    plain = load(tmp_path)["risk"]
    assert "tier" not in plain if held else plain is None
    put(tmp_path, "r", "portfolio_risk.json", old | {"tier": tier})
    assert load(tmp_path)["risk"]["tier"] == tier
    monkeypatch.setattr(
        NyseSessionClock, "latest_completed_session", lambda *a: date_type.fromisoformat(DATE)
    )
    app = AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_daily_summary\n"
        f"_render_daily_summary(Path({str(tmp_path)!r}), {DATE!r})\n",
        default_timeout=30,
    ).run()
    assert not app.exception
    assert any("个股合计：100.00（10.00%） / 上限 30%" in m.value for m in app.markdown)
    put(tmp_path, "r", "portfolio_risk.json", old | {"status": "BLOCKED", "tier": tier})
    blocked = load(tmp_path)["risk"]
    assert "tier" not in blocked if held else blocked is None
