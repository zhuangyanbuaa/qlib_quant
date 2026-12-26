# ruff: noqa: RUF001
from datetime import UTC, date, datetime

import pandas as pd
import pytest

from quant_system.board.market_snapshot import SNAPSHOT_SYMBOLS, market_snapshot

SESSIONS = pd.DatetimeIndex(["2026-12-22", "2026-12-23", "2026-12-24"])


def prices(**overrides):
    rows = []
    for symbol in SNAPSHOT_SYMBOLS:
        for session, close in zip(
            SESSIONS, overrides.get(symbol.strip("^"), (100.0, 100.0, 102.0)), strict=True
        ):
            if close is not None:
                rows.append({
                    "symbol": symbol, "session_date_ny": session, "open": close, "high": close,
                    "low": close, "close": close, "volume": 0, "is_stale": False,
                })  # fmt: skip
    return pd.DataFrame(rows)


def rows(**overrides):
    result = market_snapshot(prices(**overrides), SESSIONS)
    return {(r["symbol"], r["divisor"]): r for r in result}


def test_values_and_changes_per_unit():
    got = rows(VIX=(20.0, 20.0, 31.0), VIX3M=(25.0, 25.0, 31.0), TNX=(4.0, 5.0, 5.03))
    assert got["SPY", None]["change"] == pytest.approx(2.0)  # percent
    assert got["^VIX", None]["change"] == pytest.approx(11.0)  # points, not percent
    assert got["^VIX", "^VIX3M"]["value"] == 1.0
    assert got["^VIX", "^VIX3M"]["change"] == pytest.approx(0.2)
    assert got["^TNX", None]["change"] == pytest.approx(0.03)
    assert not any(r["stale"] or r["price_break"] for r in got.values())


def test_missing_bars_are_marked_and_never_give_a_change():
    got = rows(SPY=(100.0, 101.0, None), QQQ=(100.0, None, 103.0), IEF=(None, None, None))
    spy = got["SPY", None]
    assert (spy["value"], spy["as_of"], spy["stale"], spy["change"]) == (
        101.0, "2026-12-23", True, None,
    )  # fmt: skip
    assert got["QQQ", None]["value"] == 103.0 and got["QQQ", None]["change"] is None
    assert got["HYG", "IEF"]["value"] is None


def test_split_basis_mix_is_flagged_but_a_vix_spike_is_not():
    got = rows(SOXX=(450.0, 450.0, 150.0), VIX=(15.0, 15.0, 38.0))
    assert got["SOXX", None]["price_break"] and got["SOXX", None]["change"] is None
    assert got["^VIX", None]["change"] == pytest.approx(23.0)


def test_rejected_bar_is_not_shown():
    frame = prices()
    frame.loc[(frame["symbol"] == "SPY") & (frame["session_date_ny"] == SESSIONS[-1]), "close"] = 0
    assert market_snapshot(frame, SESSIONS)[0]["as_of"] == "2026-12-23"


def app(root):
    from streamlit.testing.v1 import AppTest

    return AppTest.from_string(
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_market_snapshot\n"
        f"_render_market_snapshot(Path({str(root)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()


@pytest.mark.parametrize(("vix", "warned"), [(30.0, False), (31.0, True)])
def test_page_reads_only_bars_available_at_the_session_cutoff(tmp_path, vix, warned):
    frame = prices(VIX=(20.0, 20.0, vix))
    frame["session_date_ny"] = frame["session_date_ny"].dt.date
    for name in ("timestamp_utc", "available_at_utc", "fetched_at_utc"):
        frame[name] = pd.to_datetime(frame["session_date_ny"]).dt.tz_localize(UTC)
    late = (frame["symbol"] == "SPY") & (frame["session_date_ny"] == date(2026, 12, 24))
    frame.loc[late, "available_at_utc"] = datetime(2026, 12, 26, tzinfo=UTC)
    folder = tmp_path / "raw" / "prices" / "year=2026" / "month=12"
    folder.mkdir(parents=True)
    frame.to_parquet(folder / "a.parquet")

    page = app(tmp_path)
    assert not page.exception
    shown = {m.label: (m.value, m.delta) for m in page.metric}
    assert shown["SPY 标普500"] == ("100.00", "")
    assert shown["VIX 恐慌指数"] == (f"{vix:.2f}", f"+{vix - 20:.2f} 点")
    assert any("旧值，数据日 2026-12-23" in c.value for c in page.caption)
    assert any("VIX 高于 30" in w.value for w in page.warning) is warned


def test_page_without_prices_says_so(tmp_path):
    page = app(tmp_path)
    assert not page.exception and not page.warning
    assert {m.value for m in page.metric} == {"暂无数据"}


def test_positions_still_render_when_the_indicators_fail(tmp_path):
    from streamlit.testing.v1 import AppTest

    page = AppTest.from_string(
        "from pathlib import Path\n"
        "from unittest.mock import patch\n"
        "from apps import decision_dashboard as d\n"
        "with patch.object(d, '_load_market_snapshot', side_effect=OSError):\n"
        f"    d._render_daily_summary(Path({str(tmp_path)!r}), '2026-12-24')\n",
        default_timeout=30,
    ).run()
    assert not page.exception
    assert any("重要指标读取失败" in w.value for w in page.warning)
    assert "持仓" in [s.value for s in page.subheader]
