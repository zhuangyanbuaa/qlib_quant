# ruff: noqa: RUF001
import json
from pathlib import Path

import pytest
from apps.decision_dashboard import _prepare_watchlist_frame, _watchlist_run_mismatch
from streamlit.testing.v1 import AppTest

from quant_system.decision.labels import label
from quant_system.settings import get_settings


def row(group, code, **overrides):
    base = {
        "group": group,
        "futu_code": code,
        "yahoo_symbol": code,
        "kind": "equity",
        "name": code.title(),
        "rotation_leader": False,
        "approximate": False,
        "change_unit": "pct",
        "last_session": "2026-12-22",
        "close": 12.3456,
        "change_1d": 1.5,
        "change_5d": -2.25,
        "change_20d": 7.0,
        "ma50_state": "above",
        "ma200_state": "below",
        "dist_high_252_pct": -3.5,
        "spark": [1.0, 2.0, 3.0],
        "lag_sessions": 0,
        "data_status": "ok",
    }
    return base | overrides


def report():
    return {
        "metadata": {
            "run_id": "r1",
            "generated_at_utc": "2026-12-23T01:00:00+00:00",
            "as_of_session": "2026-12-22",
            "context_prices_status": "SUCCESS",
        },
        "counts": {"stale": 1, "no_data": 0, "insufficient_history": 2},
        "groups": [
            {"key": "daily", "name": "daily", "note": "n"},
            {"key": "rest", "name": "rest", "note": ""},
        ],
        "rows": [
            row("daily", "NVDA", rotation_leader=True),
            row("daily", "US10Y", kind="yield", change_unit="bp", change_1d=3.1),
            row("daily", "700", approximate=True),
            row("daily", "BTC", kind="futu_only", close=None, data_status="no_mapping", spark=[]),
            row("rest", "OTHER"),
        ],
    }


def test_frame_passes_numbers_through_and_adds_badges():
    frame = _prepare_watchlist_frame(report(), "daily")
    assert list(frame["名称"]) == ["Nvda (NVDA)", "Us10Y (US10Y)", "700 (700)", "Btc (BTC)"]
    first = frame.iloc[0]
    assert (first["收盘"], first["1D"], first["5D"], first["20D"]) == (12.3456, 1.5, -2.25, 7.0)
    assert first["距52周高%"] == -3.5 and first["走势"] == [1.0, 2.0, 3.0]
    assert (first["MA50"], first["MA200"], first["标记"]) == ("站上", "跌破", "R")
    assert frame.iloc[1]["涨跌幅单位"] == "bp" and frame.iloc[1]["1D"] == 3.1
    assert first["涨跌幅单位"] == "%"
    assert frame.iloc[2]["标记"] == "近似"
    assert frame.iloc[3]["标记"] == "仅富途" and frame.iloc[3]["状态"] == "仅富途"
    assert len(_prepare_watchlist_frame(report(), "rest")) == 1


def test_status_labels_and_missing_ma_states():
    data = report()
    statuses = ["ok", "stale", "insufficient_history", "no_data", "price_break", "brand_new"]
    data["rows"] = [
        row("daily", str(i), data_status=status, ma50_state=None, ma200_state=None)
        for i, status in enumerate(statuses)
    ]
    frame = _prepare_watchlist_frame(data, "daily")
    assert list(frame["状态"]) == ["正常", "过期", "历史不足", "无数据", "价格断层", "brand_new"]
    assert frame.iloc[0]["MA50"] is None and frame.iloc[0]["MA200"] is None


def test_run_id_mismatch_is_flagged():
    main = {"metadata": {"run_id": "r2"}}
    assert _watchlist_run_mismatch(report(), main) == "r1"
    assert _watchlist_run_mismatch(report(), {"metadata": {"run_id": "r1"}}) is None
    assert _watchlist_run_mismatch(report(), None) is None


def run_app(tmp_path, monkeypatch, with_report, rows=(), **metadata):
    daily = tmp_path / "reports/daily/2026-12-22/run1"
    daily.mkdir(parents=True)
    if with_report:
        data = report()
        data["metadata"] |= metadata
        data["rows"] += rows
        (daily / "watchlist.json").write_text(json.dumps(data), encoding="utf-8")
    else:
        (daily / "daily_index.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        app = AppTest.from_file(
            str(Path("apps/decision_dashboard.py").resolve()), default_timeout=30
        )
        return app.run()
    finally:
        get_settings.cache_clear()


def test_watchlist_tab_renders(tmp_path, monkeypatch):
    app = run_app(tmp_path, monkeypatch, with_report=True)
    assert [t.label for t in app.tabs][-1] == "自选" and len(app.tabs) == 12
    assert not app.exception
    assert any("run_id：r1" in c.value for c in app.caption)
    table = next(df for df in app.dataframe if df.value.shape[0] == 4)
    assert table.proto.placeholder == "—"


@pytest.mark.parametrize(
    ("status", "warned"),
    [
        ("UNAVAILABLE", True),
        ("BLOCKED", True),
        ("FAILED", True),
        ("DEGRADED", False),
        (None, False),
    ],
)
def test_watchlist_fetch_status_is_shown(tmp_path, monkeypatch, status, warned):
    extra = {} if status is None else {"watchlist_prices_status": status}  # None: old report
    app = run_app(tmp_path, monkeypatch, with_report=True, **extra)
    assert not app.exception
    assert any(f"自选行情 {label(status or '未知')}" in c.value for c in app.caption)
    assert any("自选行情抓取异常" in w.value for w in app.warning) is warned


@pytest.mark.parametrize("warnings", [None, [], ["technology AAA: review_date is old"]])
def test_watchlist_leader_review_warning(tmp_path, monkeypatch, warnings):
    extra = {} if warnings is None else {"leader_review_warnings": warnings}  # None: old report
    app = run_app(tmp_path, monkeypatch, with_report=True, **extra)
    assert not app.exception
    assert any("待复核" in w.value for w in app.warning) is bool(warnings)


def test_watchlist_tab_without_report_shows_command(tmp_path, monkeypatch):
    app = run_app(tmp_path, monkeypatch, with_report=False)
    assert any("quant decision watchlist" in i.value for i in app.info)


def test_stale_review_warning_is_translated(tmp_path, monkeypatch):
    warning = "technology LOW: review_date 2026-01-02 is 354 days old"
    app = run_app(tmp_path, monkeypatch, with_report=True, leader_review_warnings=[warning])
    assert any("technology LOW：复核日期 2026-01-02，已过 354 天" in w.value for w in app.warning)


def test_price_break_warning_covers_every_group_once(tmp_path, monkeypatch):
    hit = {"data_status": "price_break", "price_break_session": "2026-06-10"}
    rows = [row("rest", "KLAC", **hit), row("rest", "KLAC", **hit)]
    app = run_app(tmp_path, monkeypatch, with_report=True, rows=rows)
    assert not app.exception
    [warning] = [w.value for w in app.warning if "价格断层" in w.value]
    assert warning.count("KLAC") == 1 and "2026-06-10" in warning
    assert "请重新下载历史价格" in warning


def test_old_report_has_no_price_break_warning(tmp_path, monkeypatch):
    app = run_app(tmp_path, monkeypatch, with_report=True)
    assert not app.exception
    assert not any("价格断层" in w.value for w in app.warning)
