# ruff: noqa: RUF001
import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from apps.decision_dashboard import available_views, calendar_to_rows
from events_calendar_helpers import FROZEN_NOW, STALE, WRITTEN

from quant_system.events.calendar import build_calendar, write_calendar
from quant_system.events.fomc import load_fomc_calendar
from quant_system.ingestion.fred import FredAdapter, load_macro_source_settings, release_configs
from quant_system.settings import PROJECT_ROOT, get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository


def event(title: str, local_date: str, **extra) -> dict:
    return {
        "kind": "earnings", "title": title, "local_date": local_date, "local_time": None,
        "timezone": "America/New_York", "start_utc": None, "stale": False, "url": None,
    } | extra  # fmt: skip


def window(rows: list[dict]) -> dict:
    return {"start": "2026-12-18", "end": "2027-01-17", "rows": rows}


PAYLOAD = {
    "cutoff_utc": "2026-12-18T22:00:00+00:00",
    "session": "2026-12-18",
    "windows": {
        "next_3_sessions": window([event("NVDA earnings", "2026-12-21")]),
        "1_week": window(
            [event("NVDA earnings", "2026-12-21"), event("MU earnings", "2026-12-23")]
        ),
        "1_month": window([]),
    },
    "recent_federal_register": {"since": "2026-12-10", "rows": []},
    "missing_sources": ["manual_events"],
    "warnings": ["fomc warning"],
}


def write(root: Path, text: str, session: str = "2026-12-18") -> None:
    out = root / "reports" / "events" / session
    out.mkdir(parents=True)
    (out / "calendar.json").write_text(text)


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


def test_unknown_times_still_show_their_own_date() -> None:
    rows = calendar_to_rows(PAYLOAD["windows"]["1_week"]["rows"])
    assert [r["local_date"] for r in rows] == ["2026-12-21", "2026-12-23"]
    assert [(r["local_time"], r["tokyo_time"]) for r in rows] == [("", ""), ("", "")]


def test_tokyo_time_crosses_day_and_formats_move() -> None:
    (row,) = calendar_to_rows(
        [
            event(
                "FOMC statement", "2026-12-18", local_time="14:00",
                start_utc="2026-12-18T19:00:00+00:00", implied_move_pct=0.0734, stale=True,
            )
        ]
    )  # fmt: skip
    assert (row["local_date"], row["tokyo_time"]) == ("2026-12-18", "2026-12-19 04:00")
    assert (row["implied_move"], row["stale"]) == ("7.3%", "过期")


def test_available_views_calendar(tmp_path) -> None:
    assert available_views(tmp_path)["calendar"] is False
    write(tmp_path, json.dumps(PAYLOAD))
    (tmp_path / "reports" / "events" / "2026-12-11").mkdir()  # no calendar.json: ignored
    views = available_views(tmp_path)
    assert (views["daily"], views["calendar"]) == (False, True)
    assert views["calendar_sessions"] == ["2026-12-18"]


def test_apptest_calendar_without_daily_and_windows(tmp_path, monkeypatch) -> None:
    write(tmp_path, json.dumps(PAYLOAD))
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert [t.label for t in app.tabs] == ["财经日历"]
    assert app.selectbox(key="calendar_session").value == "2026-12-18"
    assert list(app.dataframe[0].value["title"]) == ["NVDA earnings"]
    warnings = [w.value for w in app.warning]  # the live journal may add its own
    assert warnings[-2:] == ["缺失的数据源：manual_events", "fomc warning"]
    app.radio(key="calendar_window").set_value("1 周").run()
    assert list(app.dataframe[0].value["local_date"]) == ["2026-12-21", "2026-12-23"]
    app.radio(key="calendar_window").set_value("1 个月").run()
    assert not app.exception and len(app.dataframe) == 0
    assert "这个时间范围内没有事件。" in [i.value for i in app.info]


@pytest.mark.parametrize("text", ["{not json", "[]", "{}"])
def test_apptest_damaged_calendar_does_not_crash(tmp_path, monkeypatch, text) -> None:
    write(tmp_path, text)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert app.error[0].value.startswith("无法读取 ")


def test_apptest_missing_calendar_file(tmp_path, monkeypatch) -> None:
    (tmp_path / "reports" / "events" / "2026-12-18").mkdir(parents=True)
    (tmp_path / "reports" / "daily" / "2026-12-18").mkdir(parents=True)
    app = run_app(tmp_path, monkeypatch)
    assert not app.exception
    assert any(i.value.startswith("还没有财经日历") for i in app.info)


def test_new_macro_releases_enter_calendar(tmp_path) -> None:
    config = load_macro_source_settings(PROJECT_ROOT / "configs" / "sources" / "macro.yaml")
    release_date = (FROZEN_NOW + timedelta(days=3)).date().isoformat()

    def transport(url, params, timeout):
        return {"release_dates": [{"date": release_date}], "count": 1}

    repo = ParquetRepository(tmp_path)
    adapter = FredAdapter(api_key="k", transport=transport)
    for release in release_configs(config.series):
        if release.release_id not in {9, 46, 229}:
            continue
        run_id = uuid4()
        snapshot = adapter.fetch_release_dates(release, fetched_at_utc=WRITTEN, run_id=run_id)
        repo.write_macro_release_dates(snapshot.dates, run_id=run_id)
        repo.write_macro_release_fetches([snapshot.fetch], run_id=run_id)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        payload = build_calendar(db, cutoff=FROZEN_NOW, fomc=load_fomc_calendar(), stale=STALE)
    json_path, _ = write_calendar(payload, tmp_path / "reports")
    written = json.loads(json_path.read_text())["windows"]["1_week"]["rows"]
    rows = calendar_to_rows([r for r in written if r["kind"] == "macro_release"])
    assert {(r["title"], r["local_date"], r["local_time"]) for r in rows} == {
        ("Advance Monthly Sales for Retail and Food Services", release_date, "08:30"),
        ("Producer Price Index", release_date, "08:30"),
        ("Construction Spending", release_date, "10:00"),
    }
