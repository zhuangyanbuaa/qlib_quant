# ruff: noqa: RUF001
from datetime import UTC

import numpy as np
import pandas as pd
import pytest
from test_market_snapshot import app as indicators_app

from quant_system.board.rebound import rebound_card

SESSIONS = pd.bdate_range("2024-01-01", periods=400)
LOW, TRIGGER = 300, 301


def closes(**changes):
    """Flat at 100, a 10% drop whose low is day 300, a 3%+ bounce on day 301, then flat."""
    qqq = np.full(len(SESSIONS), 100.0)
    qqq[LOW - 2 : LOW + 1] = 95.0, 92.0, 90.0
    qqq[TRIGGER:] = 94.0
    for day, value in changes.items():
        qqq[int(day[1:])] = value
    return qqq


def card(as_of, qqq=None, soxx=None, vix=None, drop=()):
    series = {
        "QQQ": closes() if qqq is None else qqq,
        "SOXX": np.full(len(SESSIONS), 50.0) if soxx is None else soxx,
        "^VIX": np.full(len(SESSIONS), 20.0) if vix is None else vix,
    }
    rows = [
        {"symbol": symbol, "session_date_ny": session, "close": close}
        for symbol, values in series.items()
        for day, (session, close) in enumerate(zip(SESSIONS, values, strict=True))
        if (symbol, day) not in drop
    ]
    frame = pd.DataFrame(rows)
    for name in ("open", "high", "low"):
        frame[name] = frame["close"]
    return rebound_card(frame, SESSIONS[: as_of + 1])


def day(index):
    return SESSIONS[index].date().isoformat()


def test_trigger():
    assert card(LOW) is None
    got = card(TRIGGER)
    assert (got["status"], got["low_date"], got["trigger_date"], got["days"]) == (
        "低点未破", day(LOW), day(TRIGGER), 1,
    )  # fmt: skip
    assert got["recovered"] == pytest.approx(0.4)
    assert (got["above_20"], got["above_200"]) == (False, False)
    assert (got["vix_off_peak"], got["soxx_off_high"], got["soxx_above_50"]) == (0, 0, False)
    assert card(TRIGGER, closes(d301=92.0, d302=92.0)) is None  # under 3% above the low


def test_break_is_shown_for_five_sessions():
    qqq = closes(d310=89.0)
    qqq[311:] = 89.0
    assert card(309, qqq)["status"] == "低点未破"
    assert card(310, qqq)["status"] == "已跌破"
    assert card(314, qqq)["status"] == "已跌破"  # 5th session, the end day being the 1st
    assert card(315, qqq) is None


def test_sixty_days_is_shown_for_five_sessions():
    end = TRIGGER + 60
    assert card(end - 1)["status"] == "低点未破"
    assert card(end)["status"] == "满 60 日未破"
    assert card(end + 4)["status"] == "满 60 日未破"
    assert card(end + 5) is None


def test_one_low_triggers_once_and_a_new_low_replaces_it():
    assert card(TRIGGER + 5)["trigger_date"] == day(TRIGGER)
    qqq = closes()
    qqq[330], qqq[331:] = 85.0, 88.0
    assert card(330, qqq)["low_date"] == day(LOW)
    got = card(331, qqq)
    assert (got["low_date"], got["trigger_date"]) == (day(330), day(331))


def test_a_low_from_before_the_data_is_not_triggered_again():
    qqq = np.full(len(SESSIONS), 94.0)
    qqq[:240], qqq[250] = 100.0, 90.0  # its 252-session high is not fully loaded
    assert card(255, qqq) is None


@pytest.mark.parametrize("gap", [100, LOW - 5, TRIGGER + 2])
def test_qqq_gap_or_break_cannot_be_judged(gap):
    split = closes()
    split[:100] *= 3
    for got in (card(310, drop={("QQQ", gap)}), card(310, split)):
        assert got["status"] == "无法判断"
        assert got["recovered"] is got["vix_off_peak"] is got["soxx_off_high"] is None


def test_other_gaps_and_breaks_show_as_unknown():
    soxx = np.full(len(SESSIONS), 50.0)
    soxx[:200] = 150.0
    got = card(310, soxx=soxx, drop={("^VIX", LOW - 3)})
    assert got["status"] == "低点未破"
    assert got["soxx_off_high"] is None and got["soxx_above_50"] is False
    assert got["vix_off_peak"] is None
    assert card(310, drop={("SOXX", 310)})["soxx_above_50"] is None
    spike = np.full(len(SESSIONS), 15.0)
    spike[LOW] = 38.0  # a VIX jump above 1.8x is real, not a split
    assert card(310, vix=spike)["vix_off_peak"] == pytest.approx(15 / 38 - 1)


def test_page_reads_only_bars_available_at_the_cutoff(tmp_path):
    sessions = pd.bdate_range(end="2026-12-24", periods=320)
    qqq = [100.0] * 320
    qqq[-3:] = 90.0, 94.0, 80.0
    frame = pd.DataFrame(
        {"symbol": "QQQ", "session_date_ny": sessions.date, "close": qqq, "volume": 0,
         "is_stale": False}
    )  # fmt: skip
    for name in ("open", "high", "low"):
        frame[name] = frame["close"]
    for name in ("timestamp_utc", "available_at_utc", "fetched_at_utc"):
        frame[name] = sessions.tz_localize(UTC)
    # The break below the low only became visible after the selected session's cutoff.
    frame.loc[frame.index[-1], "available_at_utc"] = pd.Timestamp("2026-12-26", tz=UTC)
    folder = tmp_path / "raw" / "prices" / "year=2026" / "month=12"
    folder.mkdir(parents=True)
    frame.to_parquet(folder / "a.parquet")

    from streamlit.testing.v1 import AppTest

    page = AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_rebound_card\n"
        f"_render_rebound_card(Path({str(tmp_path)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()
    assert not page.exception
    text = "\n".join(e.value for e in (*page.markdown, *page.caption))
    assert "已跌破" not in text and "不是买入信号" in text and "当天没有查新闻" in text


def test_no_prices_shows_no_card(tmp_path):
    assert not indicators_app(tmp_path).exception
    from streamlit.testing.v1 import AppTest

    page = AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_rebound_card\n"
        f"_render_rebound_card(Path({str(tmp_path)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()
    assert not page.exception and not page.subheader


@pytest.mark.parametrize("broken", ["rebound_card", "market_snapshot"])
def test_one_failing_block_does_not_hide_the_others(tmp_path, broken):
    from streamlit.testing.v1 import AppTest

    page = AppTest.from_string(
        "from pathlib import Path\n"
        "from unittest.mock import patch\n"
        "from apps import decision_dashboard as d\n"
        f"with patch.object(d, {broken!r}, side_effect=ValueError):\n"
        f"    d._render_daily_summary(Path({str(tmp_path)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()
    assert not page.exception
    failed = "反弹观察" if broken == "rebound_card" else "重要指标"
    assert [w.value for w in page.warning if "读取失败" in w.value] == [
        f"{failed}读取失败，状态未知：ValueError"
    ]
    titles = [s.value for s in page.subheader]
    assert {"重要指标（收盘）", "当天新闻", "持仓"} <= set(titles)
