import json
from pathlib import Path

from apps.decision_dashboard import available_views, board_to_rows

BOARD = {
    "cutoff_utc": "2026-12-19T12:00:00+00:00",
    "session": "2026-12-18",
    "indicators": [
        {"name": "vix_term", "value": 0.9, "as_of_date": "2026-12-18", "percentile_5y": 95.0,
         "extreme": True, "source": "daily_prices:^VIX/^VIX3M", "flags": []},
        {"name": "xly_xlp", "value": None, "as_of_date": None, "percentile_5y": None,
         "extreme": False, "source": "daily_prices:XLY/XLP", "flags": ["missing"]},
    ],
    "surveys": [
        {"series": "NAAIM_EXPOSURE", "value": 70.0, "observation_date": "2026-12-17",
         "fetched_at_utc": "2026-12-19T18:00:00+00:00", "percentile_own_history": None,
         "flags": ["insufficient_history"]},
    ],
    "cnn_fear_greed": {"series": "CNN_FEAR_GREED", "value": 40.0,
                       "observed_at_utc": "2026-12-18T21:00:00+00:00",
                       "fetched_at_utc": "2026-12-19T01:00:00+00:00", "label": "Fear"},
}  # fmt: skip


def make(root: Path, daily: bool, sentiment: bool) -> Path:
    if daily:
        (root / "reports" / "daily" / "2026-12-18").mkdir(parents=True)
    if sentiment:
        out = root / "reports" / "sentiment" / "2026-12-18"
        out.mkdir(parents=True)
        (out / "board.json").write_text(json.dumps(BOARD))
        (root / "reports" / "sentiment" / "2026-12-11").mkdir()  # no board.json: ignored
    return root


def test_only_sentiment(tmp_path) -> None:
    views = available_views(make(tmp_path, daily=False, sentiment=True))
    assert (views["daily"], views["sentiment"]) == (False, True)
    assert views["sentiment_sessions"] == ["2026-12-18"]


def test_only_daily(tmp_path) -> None:
    views = available_views(make(tmp_path, daily=True, sentiment=False))
    assert (views["daily"], views["sentiment"]) == (True, False)
    assert views["daily_dates"] == ["2026-12-18"]


def test_both(tmp_path) -> None:
    views = available_views(make(tmp_path, daily=True, sentiment=True))
    assert (views["daily"], views["sentiment"]) == (True, True)


def test_neither(tmp_path) -> None:
    views = available_views(tmp_path)
    assert (views["daily"], views["sentiment"]) == (False, False)


def test_board_to_rows() -> None:
    rows = board_to_rows(BOARD)
    assert [(r["kind"], r["name"]) for r in rows] == [
        ("indicator", "vix_term"), ("indicator", "xly_xlp"),
        ("survey", "NAAIM_EXPOSURE"), ("survey", "CNN_FEAR_GREED"),
    ]  # fmt: skip
    assert rows[0]["extreme"] == "EXTREME" and rows[0]["percentile"] == 95.0
    assert rows[1]["flags"] == "missing" and rows[1]["value"] is None
    assert rows[2]["flags"] == "insufficient_history"
    assert board_to_rows({}) == []


def test_apptest_sentiment_tab_without_daily(tmp_path, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    make(tmp_path, daily=False, sentiment=True)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    from quant_system.settings import get_settings

    get_settings.cache_clear()
    try:
        script = Path(__file__).parents[2] / "apps" / "decision_dashboard.py"
        app = AppTest.from_file(str(script), default_timeout=30).run()
    finally:
        get_settings.cache_clear()
    assert not app.exception
    assert [t.label for t in app.tabs] == ["市场情绪"]
    assert next(i.value for i in app.info).startswith("还没有日报")
    assert app.selectbox(key="sentiment_session").value == "2026-12-18"


OPTIONS = {
    "cutoff_utc": "2026-12-19T12:00:00+00:00",
    "session": "2026-12-18",
    "rows": [
        {"symbol": "NVDA", "quote_session": "2026-12-18", "atm_iv": 0.42, "iv_rank": 12.5,
         "iv_percentile": 99.5, "earnings_date": "2027-02-25",
         "post_earnings_expiry": "2027-02-26", "implied_move_pct": 0.07,
         "flags": ["quote_time_unverified"], "fetched_at_utc": "2026-12-18T21:05:00+00:00"},
        {"symbol": "MU", "quote_session": "2026-12-18", "atm_iv": None, "flags": ["missing"]},
    ],
}  # fmt: skip


def test_options_to_rows() -> None:
    from apps.decision_dashboard import options_to_rows

    rows = options_to_rows(OPTIONS)
    assert [r["symbol"] for r in rows] == ["NVDA", "MU"]
    assert rows[0]["iv_rank"] == 12.5 and rows[0]["flags"] == "quote_time_unverified"
    assert rows[1]["atm_iv"] is None and rows[1]["flags"] == "missing"
    assert options_to_rows({}) == []


def test_available_views_options_independent(tmp_path) -> None:
    out = tmp_path / "reports" / "options" / "2026-12-18"
    out.mkdir(parents=True)
    (out / "options.json").write_text(json.dumps(OPTIONS))
    (tmp_path / "reports" / "options" / "2026-12-11").mkdir()  # no options.json: ignored
    views = available_views(tmp_path)
    assert (views["daily"], views["sentiment"], views["options"]) == (False, False, True)
    assert views["options_sessions"] == ["2026-12-18"]


def test_apptest_options_tab_with_only_options_report(tmp_path, monkeypatch) -> None:
    from streamlit.testing.v1 import AppTest

    out = tmp_path / "reports" / "options" / "2026-12-18"
    out.mkdir(parents=True)
    (out / "options.json").write_text(json.dumps(OPTIONS))
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    from quant_system.settings import get_settings

    get_settings.cache_clear()
    try:
        script = Path(__file__).parents[2] / "apps" / "decision_dashboard.py"
        app = AppTest.from_file(str(script), default_timeout=30).run()
    finally:
        get_settings.cache_clear()
    assert not app.exception
    assert [t.label for t in app.tabs] == ["期权"]
    assert app.selectbox(key="options_session").value == "2026-12-18"
    assert len(app.dataframe) == 1


def test_gex_is_shown_in_billions_and_the_board_keeps_dollars() -> None:
    item = {"name": "gex", "value": -2_345_000_000.0, "flags": []}
    assert board_to_rows({"indicators": [item]})[0]["value"] == -2.35
    assert item["value"] == -2_345_000_000.0
