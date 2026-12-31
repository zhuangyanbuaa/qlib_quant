# ruff: noqa: RUF001
"""Macro tab: renders with and without daily reports and survives bad files."""

import json
from pathlib import Path

import pytest
from apps.decision_dashboard import _macro_chart, available_views, macro_to_rows

from quant_system.board.macro import METRICS
from quant_system.settings import PROJECT_ROOT, get_settings


def item(key, value=None, **extra) -> dict:
    months = ("2026-09-01", "2026-10-01", "2026-11-01")
    points = [] if value is None else [{"period": m, "value": value} for m in months]
    return {
        "key": key, "name": next(m[1] for m in METRICS if m[0] == key),
        "units": next(m[4] for m in METRICS if m[0] == key), "value": value,
        "period": points[-1]["period"] if points else None, "previous_value": value,
        "change": None if value is None else 0.0, "points": points,
        "released_date": "2026-12-11" if points else None, "stale": False, "flags": [],
    } | extra  # fmt: skip


def payload(series) -> str:
    return json.dumps({"cutoff_utc": "2026-12-18T22:00:00+00:00", "series": series})


def write(root: Path, text: str, session: str = "2026-12-18") -> None:
    out = root / "reports" / "macro" / session
    out.mkdir(parents=True)
    (out / "macro.json").write_text(text)


def run_app(root: Path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("QUANT_DATA_DIR", str(root))
    get_settings.cache_clear()
    script = PROJECT_ROOT / "apps" / "decision_dashboard.py"
    return AppTest.from_file(str(script), default_timeout=30).run()


@pytest.fixture(autouse=True)
def _clear_settings():
    yield
    get_settings.cache_clear()


ROWS = [
    item("cpi_yoy", 3.04),
    item("payrolls_change", 25.0, stale=True, flags=["latest_period_missing"]),
    item("unemployment"),
    item("cpi_mom", 0.2, points=[{"period": f"2026-{m}-01", "value": 0.2} for m in (10, 11)]),
    item("real_10y", 1.854, period="2026-12-17"),
]


def test_macro_tab_without_daily_reports(tmp_path, monkeypatch) -> None:
    write(tmp_path, payload(ROWS))
    assert available_views(tmp_path)["macro"] is True
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert [t.label for t in app.tabs] == ["宏观"]
    table = app.dataframe[0].value
    assert list(table["最新值"]) == ["3.0", "25.0", "缺失", "0.2", "1.85"]
    assert list(table["期间"]) == ["2026-11", "2026-11", "", "2026-11", "2026-12-17"]
    assert list(table["变化"]) == ["+0.0", "+0.0", "", "+0.0", "+0.00"]
    assert list(table["状态"]) == ["", "最新月缺失、过期", "缺失", "", ""]
    captions = [c.value for c in app.caption]
    assert {"CPI 同比（%）", "非农新增就业（万人）", "10 年期实际利率（%）"} <= set(captions)
    assert "CPI 环比（季调）（%）" not in captions  # fewer than 3 points: no chart
    assert any("quant data macro-board" in c for c in captions)
    assert not any("QUANT_FRED_API_KEY" in i.value for i in app.info)


def test_change_matches_the_shown_numbers() -> None:
    (row,) = macro_to_rows([item("cpi_yoy", 2.94, previous_value=2.96, change=-0.02)])
    assert (row["最新值"], row["前值"], row["变化"]) == ("2.9", "3.0", "-0.1")


def test_unpublished_month_is_a_gap_in_the_chart() -> None:
    points = [{"period": f"2025-{m}-01", "value": 3.0} for m in ("08", "09", "11")]
    frame = _macro_chart(item("unemployment", 3.0, points=points))
    assert frame["%"].isna().tolist() == [False, False, True, False]
    daily = [{"period": f"2026-12-{d}", "value": 1.8} for d in ("17", "18", "21")]
    assert len(_macro_chart(item("real_10y", 1.8, points=daily))) == 3


def test_newest_session_is_the_default(tmp_path, monkeypatch) -> None:
    write(tmp_path, payload(ROWS), "2026-12-17")
    write(tmp_path, payload(ROWS))
    app = run_app(tmp_path, monkeypatch)
    assert app.selectbox(key="macro_session").value == "2026-12-18"


def test_macro_tab_beside_daily_reports(tmp_path, monkeypatch) -> None:
    write(tmp_path, payload(ROWS))
    (tmp_path / "reports" / "daily" / "2026-12-18").mkdir(parents=True)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    labels = [t.label for t in app.tabs]
    assert labels[labels.index("财经日历") + 1] == "宏观"


def test_all_missing_names_the_api_key(tmp_path, monkeypatch) -> None:
    write(tmp_path, payload([item(metric[0]) for metric in METRICS]))
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert any("QUANT_FRED_API_KEY" in i.value for i in app.info)
    assert set(app.dataframe[0].value["状态"]) == {"缺失"}


@pytest.mark.parametrize(
    "text", ["{not json", "[]", "{}", '{"cutoff_utc": "x", "series": [{"key": "cpi_yoy"}]}']
)
def test_damaged_board_does_not_crash(tmp_path, monkeypatch, text) -> None:
    write(tmp_path, text)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert app.error[0].value.startswith("无法读取 ")


def test_missing_board_file(tmp_path, monkeypatch) -> None:
    (tmp_path / "reports" / "daily" / "2026-12-18").mkdir(parents=True)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert any(i.value.startswith("还没有宏观看板") for i in app.info)
