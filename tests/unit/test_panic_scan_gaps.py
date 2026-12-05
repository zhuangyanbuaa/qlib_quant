"""Panic scan history gaps, reason visibility, universe choice and renderings."""

import numpy as np
import pandas as pd
import pyarrow as pa
import pytest
from test_daily_digest_reports import digest
from test_panic_reentry import SESSIONS
from test_panic_scan import START, drop, frame, row, scan

from quant_system.decision import panic_scan
from quant_system.decision.digest import DailyDigest
from quant_system.decision.digest_reports import _panic_lines
from quant_system.decision.panic_scan import run_panic_scan, unavailable_summary, workbench_stocks
from quant_system.decision.workbench import render_daily_workbench_markdown
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import (
    PriceDataBlocked,
    critical_gap_sessions,
    require_critical_prices,
)
from quant_system.universe.config import load_backtest_core_config, resolve_signal_route

DAY = SESSIONS[50].date().isoformat()  # inside the 65-session window of as_of=70 (days 5..69)
OLD = SESSIONS[3].date().isoformat()  # outside that window


def test_recent_critical_gap_blocks_whole_scan():
    out = scan(drop(frame(), "SPY", 50), 70)
    assert out["status"] == "BLOCKED" and out["symbols"] == []
    assert out["blocked_reasons"] == [f"recent_critical_gap:{DAY}"]
    assert out["blocked_critical_sessions"] == [DAY]


def test_recent_vix_gap_blocks_every_symbol():
    out = scan(drop(frame(), "^VIX", 50), 70)
    assert out["status"] == "BLOCKED" and row(out)["status"] == "BLOCKED"
    assert row(out)["blocked_reasons"] == [f"recent_gap:^VIX:{DAY}"]
    assert out["blocked_reasons"] == [f"recent_gap:^VIX:{DAY}"]  # surfaced at the top level


def test_recent_signal_etf_gap_blocks_only_its_symbols():
    out = scan(drop(frame(extra=("AAA",)), "SOXX", 50), 70, trading={"AAA": "SOXX", "QQQ": "QQQ"})
    assert row(out, "AAA")["blocked_reasons"] == [f"recent_gap:SOXX:{DAY}"]
    assert row(out, "QQQ")["status"] == "OK" and out["status"] == "COMPLETED"
    assert out["blocked_reasons"] == []


def test_recent_trading_symbol_gap_blocks_that_symbol():
    out = scan(drop(frame(), "SOXX", 50), 70)
    assert row(out)["blocked_reasons"] == [f"recent_gap:SOXX:{DAY}"]


def test_old_gap_is_listed_not_blocking():
    out = scan(drop(drop(frame(), "SPY", 3), "^VIX", 3), 70)
    assert out["status"] == "COMPLETED" and row(out)["status"] == "OK"
    assert out["blocked_critical_sessions"] == [OLD]


def test_vix_gap_on_the_panic_day_is_not_silently_idle():
    out = scan(drop(frame(), "^VIX", 30), 70)  # day 30 is the VIX spike
    assert out["status"] == "BLOCKED"
    assert row(out)["blocked_reasons"][0].startswith("recent_gap:^VIX:")
    assert row(out).get("signal_state") is None


def test_attrs_gaps_are_trusted_and_reported(monkeypatch):
    feats = frame()
    feats.attrs["blocked_critical_sessions"] = [OLD]
    monkeypatch.setattr(panic_scan, "load_scan_features", lambda **_: feats)
    monkeypatch.setattr(panic_scan, "load_earnings_events", lambda *_: ())
    monkeypatch.setattr(panic_scan, "load_manual_earnings", lambda *_: ())
    out = run_panic_scan(
        repository=None, database_path=None, as_of=SESSIONS[70].date(), history_start=START,
        include_etfs=False, stocks={"SOXX": None}, cfg=panic_scan_cfg(),
    )  # fmt: skip
    assert out["blocked_critical_sessions"] == [OLD]
    feats.attrs["blocked_critical_sessions"] = [DAY]
    out = run_panic_scan(
        repository=None, database_path=None, as_of=SESSIONS[70].date(), history_start=START,
        include_etfs=False, stocks={"SOXX": None}, cfg=panic_scan_cfg(),
    )  # fmt: skip
    assert out["status"] == "BLOCKED" and out["blocked_reasons"] == [f"recent_critical_gap:{DAY}"]


def panic_scan_cfg():
    from test_panic_reentry import CFG

    return CFG


def test_run_panic_scan_fallback_flag_and_case(monkeypatch):
    core_symbol = load_backtest_core_config().symbols[0].symbol
    monkeypatch.setattr(panic_scan, "load_scan_features", lambda **_: frame())
    monkeypatch.setattr(panic_scan, "load_earnings_events", lambda *_: ())
    monkeypatch.setattr(panic_scan, "load_manual_earnings", lambda *_: ())
    out = run_panic_scan(
        repository=None, database_path=None, as_of=SESSIONS[70].date(), history_start=START,
        include_etfs=False, stocks={"ZZZZ": None, core_symbol.lower(): None},
        cfg=panic_scan_cfg(),
    )  # fmt: skip
    assert out["unmapped_fallback_symbols"] == ["ZZZZ"]
    assert row(out, "ZZZZ")["signal_etf"] == "QQQ" and row(out, "ZZZZ")[
        "signal_etf_fallback_to_default"
    ]
    assert not row(out, core_symbol.lower())["signal_etf_fallback_to_default"]


def test_resolve_signal_route_reports_fallback_and_ignores_case():
    core_symbol = load_backtest_core_config().symbols[0].symbol
    assert resolve_signal_route("zzzz", None)[1] is True
    assert resolve_signal_route(core_symbol.lower(), None)[1] is False


def test_critical_gap_sessions_matches_per_session_gate():
    clock = NyseSessionClock()
    sessions = [t.date() for t in clock.calendar.sessions_in_range("2026-03-02", "2026-03-31")]
    rng = np.random.default_rng(3)
    rows = []
    for symbol in ("QQQ", "SPY", "AAA"):
        for d in sessions:
            if rng.random() < 0.12:
                continue  # no bar
            late = rng.random() < 0.08  # visible only after the session cutoff
            avail = clock.available_at_utc(d) + pd.Timedelta(days=2 if late else 0)
            rows.append({
                "symbol": symbol, "session_date_ny": pd.Timestamp(d), "available_at_utc": avail,
                "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 5.0,
                "is_stale": bool(rng.random() < 0.08),
            })  # fmt: skip
    feats = pd.DataFrame(rows)
    expected = set()
    for d in sessions:
        try:
            require_critical_prices(feats, session=d, clock=clock)
        except PriceDataBlocked:
            expected.add(d)
    assert expected and expected != set(sessions)
    assert critical_gap_sessions(feats, sessions, clock=clock) == expected
    assert critical_gap_sessions(feats.iloc[0:0], sessions, clock=clock) == set(sessions)


def test_unavailable_summary_keeps_the_error_text():
    out = unavailable_summary(SESSIONS[70].date(), RuntimeError("duckdb is locked"))
    assert out["error_type"] == "RuntimeError" and out["error"] == "duckdb is locked"


class Repo:
    def __init__(self, rows, schedule_rows=0):
        self.rows = rows
        self.schedule_rows = schedule_rows

    def read_earnings_schedule(self):
        return pa.table({"symbol": ["AAA"] * self.schedule_rows})

    def read_company_events(self):
        return pa.table({
            "symbol": [r[0] for r in self.rows], "event_type": [r[1] for r in self.rows],
        })  # fmt: skip


@pytest.mark.parametrize(
    ("events", "expect_stocks"),
    [
        ([], False),
        ([("SOXX", "EARNINGS"), ("AAA", "NEWS")], False),  # ETF earnings / non-earnings events
        ([("AAA", "EARNINGS")], True),
    ],
)
def test_workbench_universe_is_etf_until_a_stock_has_earnings(monkeypatch, events, expect_stocks):
    monkeypatch.setattr(panic_scan, "daily_stock_themes", lambda *a, **k: {"AAA": "t"})
    got = workbench_stocks(Repo(events), (), as_of=SESSIONS[70].date())
    assert got == ({"AAA": "t"} if expect_stocks else {})


def test_workbench_universe_switches_on_manual_earnings_record(monkeypatch):
    monkeypatch.setattr(panic_scan, "daily_stock_themes", lambda *a, **k: {"AAA": "t"})
    got = workbench_stocks(Repo([], schedule_rows=1), (), as_of=SESSIONS[70].date())
    assert got == {"AAA": "t"}


def test_panic_lines_three_renderings():
    base = {"as_of": "2026-12-02", "simulated_state": True}
    blocked = "\n".join(_panic_lines({**base, "status": "BLOCKED",
                                      "blocked_reasons": ["recent_gap:^VIX:2026-11-02"],
                                      "blocked_critical_sessions": ["a", "b"]}))  # fmt: skip
    assert "被价格门阻断" in blocked and "recent_gap:^VIX" in blocked and "不可用" not in blocked
    unavailable = "\n".join(
        _panic_lines(
            {**base, "status": "UNAVAILABLE", "error_type": "RuntimeError", "error": "boom"}
        )
    )
    assert "运行出错" in unavailable and "RuntimeError: boom" in unavailable
    active = "\n".join(_panic_lines({
        **base, "status": "COMPLETED", "earnings_data_available": True, "market_regime": "GREEN",
        "signal_etf_states": {"SOXX": {"state": "ARMED"}},
        "blocked_critical_sessions": ["2026-01-02"],
        "active": [{"symbol": "SOXX", "signal_etf": "SOXX", "route_mode": "panic_reentry",
                    "episodes": [{"alert_date": "2026-11-02", "state": "holding", "batches": "1",
                                  "trigger": "hold", "decision": "pending", "exit_signal": ""}]}],
    }))  # fmt: skip
    assert "信号 SOXX" in active and "SOXX=ARMED" in active and "历史关键价缺口" in active
    assert _panic_lines({}) == []


def test_workbench_markdown_separates_blocked_and_unavailable():
    def render(panic):
        report = {
            "metadata": {"signal_session": "s", "generated_at_utc": "x",
                         "earliest_order_session": "y", "decision_scope": "z"},
            "summary": {"market_regime": "GREEN", "posture": "p", "candidate_count": 0,
                        "research_candidate_count": 0, "leverage_attention_count": 0,
                        "position_action_required_count": 0},
            "components": {}, "panic_reentry": panic,
        }  # fmt: skip
        return render_daily_workbench_markdown(report)

    blocked = render({"status": "BLOCKED", "as_of": "d", "blocked_reasons": ["recent_gap:SPY:x"]})
    assert "Blocked by the price gates" in blocked and "recent_gap:SPY:x" in blocked
    down = render({"status": "UNAVAILABLE", "as_of": "d", "error_type": "E", "error": "boom"})
    assert "Unavailable (run error): E: boom" in down and "Blocked by" not in down


def test_old_digest_without_panic_field_still_validates():
    old = digest().model_dump(mode="json")
    old.pop("panic_reentry")
    assert DailyDigest.model_validate(old).panic_reentry == {}
