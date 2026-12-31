# ruff: noqa: RUF001
"""B6 industry tab (D-I18): renders without daily reports and survives bad files."""

import json
import re
from pathlib import Path

import pytest
from apps.decision_dashboard import available_views

from quant_system.settings import PROJECT_ROOT, get_settings


def item(series_id="capex_msft", group="demand", values=(1e9, 2e9, 3e9)) -> dict:
    points = [{"period_end": f"2026-0{i}-28", "value": v} for i, v in enumerate(values, 1)]
    return {
        "series_id": series_id, "name": series_id, "group": group, "units": "usd",
        "value": values[-1] if values else None, "points": points, "entry_method": "api",
        "period_end": points[-1]["period_end"] if points else None, "stale": False,
    }  # fmt: skip


def write(root: Path, text: str, session: str = "2026-12-18") -> None:
    out = root / "reports" / "industry" / session
    out.mkdir(parents=True)
    (out / "industry.json").write_text(text)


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


def test_industry_tab_without_daily_reports(tmp_path, monkeypatch) -> None:
    board = {
        "cutoff_utc": "2026-12-18T22:00:00+00:00",
        "series": [item(), item("empty", "supply", ()), item("short", "power", (1e9,))],
    }
    write(tmp_path, json.dumps(board))
    assert available_views(tmp_path)["industry"] is True
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert [t.label for t in app.tabs] == ["行业"]
    assert [s.value for s in app.subheader][-4:] == ["需求", "供给", "数据中心", "电力"]
    assert [list(d.value["最新值"]) for d in app.dataframe] == [["3.00"], ["缺失"], ["1.00"]]
    assert [c.value for c in app.caption].count("capex_msft（十亿美元）") == 1
    assert not any("short" in c.value for c in app.caption)  # fewer than 3 points: no chart

    (links,) = [m.value for m in app.markdown if "trendforce.com" in m.value]
    assert "https://www.trendforce.com/price/dram/dram_spot" in links
    assert "https://www.silicondata.com/products/silicon-index/h100" in links
    text = re.sub(r"\(<https://[^>]*>\)", "", links).replace("H100", "")
    assert not re.search(r"\d", text)  # links only, never a value next to them


@pytest.mark.parametrize(
    "text",
    ["{not json", "[]", "{}", '{"cutoff_utc": "x", "series": [{"group": "demand"}]}'],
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
    assert any(i.value.startswith("还没有行业看板") for i in app.info)
