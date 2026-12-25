import json
from datetime import date

import numpy as np
import pandas as pd
import pytest
from test_panic_reentry import CFG, HOLD_PATH, SESSIONS, bars, path

from quant_system.decision import panic_scan
from quant_system.decision.panic_scan import scan_panic, summarize_scan
from quant_system.decision.workbench import _panic_section, render_daily_workbench_markdown
from quant_system.strategy.panic_reentry import replay_panic

START = SESSIONS[0].date()


def frame(*, extra=(), regime_green=True):
    close = path(HOLD_PATH)
    n = len(close)
    vix = np.full(n, 15.0)
    vix[30] = 35.0
    flat = np.linspace(100, 105, n)
    closes = {"SOXX": close, "QQQ": flat, "SPY": flat, **{s: close for s in extra}}
    out = pd.concat(
        [*(bars(s, c) for s, c in closes.items()), bars("^VIX", vix)], ignore_index=True
    )
    out["ma200"] = 1.0 if regime_green else 1e9  # QQQ close > ma200 -> GREEN
    out["ma50_slope20"] = 0.1
    return out


def drop(feats, symbol, day):
    mask = (feats["symbol"] == symbol) & (feats["session_date_ny"] == SESSIONS[day])
    return feats[~mask]


def scan(feats, day, trading=None, **kw):
    return scan_panic(
        feats, as_of=SESSIONS[day].date(), trading=trading or {"SOXX": "SOXX"},
        history_start=START, cfg=CFG, **kw,
    )  # fmt: skip


def full_daily(feats):
    res = replay_panic(
        feats, CFG, symbols=("SOXX",), signal_map={"SOXX": "SOXX"}, start=START,
        end=feats["session_date_ny"].max().date(),
    )  # fmt: skip
    return res.daily_state.set_index("session_date")


def row(result, symbol="SOXX"):
    return next(r for r in result["symbols"] if r["symbol"] == symbol)


def test_scan_fields_and_simulated_flag():
    feats = frame()
    d = full_daily(feats)
    day = next(i for i, s in enumerate(SESSIONS) if d.get("state", {}).get(s.date()) == "holding")
    out = scan(feats, day)
    assert out["simulated_state"] is True and "not a real position" in out["simulated_state_note"]
    assert out["earnings_data_available"] is False
    assert out["history_start"] == START.isoformat() and out["status"] == "COMPLETED"
    r = row(out)
    assert r["status"] == "OK" and r["signal_state"] in {"IDLE", "ALERT", "ARMED"}
    assert r["price_gate"] == {"symbol": True, "signal_etf": True, "vix": True}
    assert r["earnings_gate"]["status"] == "etf_exempt" and r["earnings_gate"]["executable"]
    ep = r["episodes"][0]
    assert {"alert_date", "state", "B_sym", "P", "Z", "H1", "H0", "S", "batches", "trigger",
            "decision", "pending", "earliest_order_time_utc"} <= set(ep)  # fmt: skip
    assert ep["alert_date"] == SESSIONS[30].date().isoformat() and ep["state"] == "holding"
    assert "Z" in ep and len(ep["Z"]) == 2
    json.dumps(out, allow_nan=False)  # strict JSON: NaN must have become null


def test_scan_matches_full_history_replay_on_every_day():
    feats = frame()
    d = full_daily(feats)
    last = len(d.index.unique()) - 1
    checked = 0
    for day in range(30, last):
        s = SESSIONS[day].date()
        want = d.loc[[s]] if s in d.index else None
        got = row(scan(feats, day))["episodes"]
        if want is None:
            assert not got
            continue
        w = want[(want["state"] != "flat") | (want["fill"] != "")]
        assert len(got) == len(w)
        for g, (_, x) in zip(got, w.iterrows(), strict=True):
            assert g["state"] == x["state"] and g["batches"] == x["batches"]
            for k in ("B_sym", "S", "P", "H1", "H0"):
                assert g[k] == pytest.approx(None if pd.isna(x[k]) else x[k])
            assert g["trigger"] == x["trigger"]
            # the last bar of a scan has no next bar: an accepted full-replay order is pending
            assert g["decision"] == ("pending" if x["decision"] == "accepted" else x["decision"])
            checked += 1
    assert checked > 20


def test_scan_is_deterministic():
    feats = frame()
    assert json.dumps(scan(feats, 70), sort_keys=True) == json.dumps(
        scan(feats.copy(), 70), sort_keys=True
    )


def test_scan_ignores_rows_after_as_of():
    feats = frame()
    cut = feats[feats["session_date_ny"] <= SESSIONS[70]]
    assert scan(feats, 70) == scan(cut, 70)


def test_pending_decision_has_earliest_order_time():
    feats = frame()
    d = full_daily(feats)
    day = next(
        i for i, s in enumerate(SESSIONS) if d.get("decision", {}).get(s.date()) == "accepted"
    )
    ep = row(scan(feats, day))["episodes"][0]
    assert ep["pending"] and ep["trigger"]
    assert ep["earliest_order_time_utc"].startswith(SESSIONS[day + 1].date().isoformat())


def test_gate_blocks_symbol_when_signal_etf_missing():
    feats = drop(frame(extra=("AAA",)), "SOXX", 70)
    out = scan(feats, 70, trading={"AAA": "SOXX", "QQQ": "QQQ"})
    aaa = row(out, "AAA")
    assert aaa["status"] == "BLOCKED" and "price_unavailable:SOXX" in aaa["blocked_reasons"]
    assert row(out, "QQQ")["status"] == "OK" and out["status"] == "COMPLETED"


def test_gate_blocks_everything_when_vix_missing():
    out = scan(drop(frame(), "^VIX", 70), 70)
    assert out["status"] == "BLOCKED"
    assert row(out)["status"] == "BLOCKED"
    assert "price_unavailable:^VIX" in row(out)["blocked_reasons"]


@pytest.mark.parametrize("symbol", ["QQQ", "SPY"])
def test_gate_blocks_whole_scan_when_qqq_or_spy_missing(symbol):
    out = scan(drop(frame(), symbol, 70), 70)
    assert out["status"] == "BLOCKED" and out["symbols"] == []
    assert out["blocked_reasons"] == [f"critical_price_unavailable:{symbol}"]


def test_stale_bar_blocks_symbol():
    feats = frame()
    feats["is_stale"] = False
    feats.loc[(feats["symbol"] == "SOXX") & (feats["session_date_ny"] == SESSIONS[70]),
              "is_stale"] = True  # fmt: skip
    assert row(scan(feats, 70))["status"] == "BLOCKED"


def test_stock_without_earnings_is_unknown_and_not_executable():
    feats = frame(extra=("AAA",))
    out = scan(feats, 70, trading={"SOXX": "SOXX", "AAA": "SOXX"}, fallback_symbols=("ZZZ",))
    gate = row(out, "AAA")["earnings_gate"]
    assert gate == {"status": "earnings_unknown", "executable": False,
                    "tags": ["needs_earnings_date"]}  # fmt: skip
    assert out["earnings_data_available"] is False
    assert out["unmapped_fallback_symbols"] == ["ZZZ"]
    assert out["counts"]["stocks_without_earnings"] == 1


def test_manual_earnings_turns_unknown_into_clear_or_blocked():
    from datetime import UTC, datetime

    from quant_system.storage.events import ManualEarnings

    feats = frame(extra=("AAA",))
    trading = {"SOXX": "SOXX", "AAA": "SOXX"}
    base = scan(feats, 70, trading=trading)
    nxt = date.fromisoformat(base["earliest_order_session"])
    seen = datetime(2000, 1, 1, tzinfo=UTC)
    for reaction, status in ((SESSIONS[71].date(), "blocked"), (SESSIONS[100].date(), "clear")):
        assert nxt == SESSIONS[71].date()
        out = scan(feats, 70, trading=trading, manual={"AAA": [ManualEarnings(reaction, seen)]})
        assert row(out, "AAA")["earnings_gate"]["status"] == status
        assert out["earnings_data_available"] is True


def test_open_episode_is_reported_whatever_the_route():
    feats = frame(regime_green=True)
    d = full_daily(feats)
    # after the signal layer has ended (entry window) the episode may still be holding
    day = next(
        i for i, s in enumerate(SESSIONS)
        if i > 100 and d.get("state", {}).get(s.date()) == "holding"
    )  # fmt: skip
    green = row(scan(feats, day))
    assert green["signal_state"] == "IDLE" and green["route_mode"] == "buy_the_dip"
    red = row(scan(frame(regime_green=False), day))
    assert red["route_mode"] == "none"
    for r in (green, red):  # the route only governs new entries
        assert r["episodes"] and r["episodes"][0]["state"] == "holding"
    assert green["episodes"] == red["episodes"]


def test_route_is_panic_inside_the_window():
    out = scan(frame(), 45)
    assert row(out)["signal_state"] in {"ALERT", "ARMED"}
    assert row(out)["route_mode"] == "panic_reentry"


def test_workbench_section_is_separate_and_flagged():
    out = scan(frame(), 70)
    summary = summarize_scan(out, artifact="/tmp/panic_scan.json")
    report = {
        "metadata": {"signal_session": "2026-08-07", "generated_at_utc": "x",
                     "earliest_order_session": "y", "decision_scope": "z"},
        "summary": {"market_regime": "GREEN", "posture": "p", "candidate_count": 0,
                    "research_candidate_count": 0, "leverage_attention_count": 0,
                    "position_action_required_count": 0},
        "components": {}, "panic_reentry": summary,
    }  # fmt: skip
    text = render_daily_workbench_markdown(report)
    assert "## Panic re-entry (simulated)" in text and "NOT A REAL POSITION" in text
    assert text.index("## Top research list") < text.index("## Panic re-entry (simulated)")
    assert "earnings_data_available: false" in text


def test_panic_failure_only_marks_the_section_unavailable(monkeypatch, tmp_path):
    def boom(**_):
        raise RuntimeError("no data")

    monkeypatch.setattr("quant_system.decision.workbench.run_panic_scan", boom)
    monkeypatch.setattr("quant_system.decision.workbench.workbench_stocks", lambda *a, **k: {})
    monkeypatch.setattr("quant_system.decision.workbench.LifecycleResolver", type(
        "R", (), {"from_repository": staticmethod(lambda r: None)}))  # fmt: skip
    section = _panic_section(
        repository=None, database_path=None, report_root=tmp_path, signal_session=date(2026, 8, 7),
        universe_paths=(), run_id="r",
    )  # fmt: skip
    assert section["status"] == "UNAVAILABLE" and section["error_type"] == "RuntimeError"
    assert section["simulated_state"] is True
    assert panic_scan.SCHEMA_VERSION


def split_frame(symbol, day, factor=3.0, *, extra=()):
    """`symbol` splits on `day` while its earlier rows stay on the old basis."""
    feats = frame(extra=extra)
    feats["split_factor"] = 1.0
    mine = feats["symbol"] == symbol
    feats.loc[mine & (feats["session_date_ny"] < SESSIONS[day]),
              ["open", "high", "low", "close"]] *= factor  # fmt: skip
    feats.loc[mine & (feats["session_date_ny"] == SESSIONS[day]), "split_factor"] = factor
    return feats


def test_mixed_split_basis_blocks_the_symbol_beyond_65_sessions():
    out = scan(split_frame("SOXX", 40, extra=("AAA",)), 130,
               trading={"AAA": "SOXX", "QQQ": "QQQ"})  # fmt: skip
    reason = f"split_basis_mismatch:SOXX:{SESSIONS[40].date()}"
    assert row(out, "AAA")["blocked_reasons"] == [reason]  # through its signal ETF
    assert row(out, "QQQ")["status"] == "OK" and out["status"] == "COMPLETED"


@pytest.mark.parametrize("symbol", ["QQQ", "SPY"])
def test_mixed_split_basis_of_a_critical_symbol_blocks_the_scan(symbol):
    out = scan(split_frame(symbol, 40), 130)
    assert out["status"] == "BLOCKED" and out["symbols"] == []
    assert out["blocked_reasons"] == [f"split_basis_mismatch:{symbol}:{SESSIONS[40].date()}"]


@pytest.mark.parametrize("factor", [1.057, 0.9535])
def test_small_split_factor_on_a_quiet_series_is_not_flagged(factor):
    feats = frame()
    feats["split_factor"] = 1.0
    feats.loc[(feats["symbol"] == "QQQ") & (feats["session_date_ny"] == SESSIONS[40]),
              "split_factor"] = factor  # fmt: skip
    assert scan(feats, 70)["status"] == "COMPLETED"
