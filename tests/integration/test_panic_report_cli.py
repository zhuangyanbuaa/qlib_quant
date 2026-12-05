# ruff: noqa: E501
import json
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from test_panic_reentry_smoke import closes as soxx_closes
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, SESSIONS
from typer.testing import CliRunner

from quant_system.backtest import panic_report
from quant_system.backtest.panic_report import (
    _net,
    buy_and_hold,
    common_entries,
    earnings_blocks,
    hold_comparison,
    panic_b_alone,
    summarize_trades,
    vix_hold_trades,
)
from quant_system.backtest.workflow import load_feature_history
from quant_system.cli import app
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.settings import get_settings
from quant_system.storage.events import EarningsEvent
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import BacktestCoreConfig, BacktestCoreMemberConfig

ETFS = ("SOXX", "XLK", "XLF", "XLV", "XLY", "XLP", "XLE", "XLI", "XLU", "XLB", "VOX", "VNQ")
ALL = (*ETFS, "AAA", "QQQ", "SPY", "^VIX")
SNAPSHOT = "fixture-snapshot"


def path_of(symbol):
    if symbol in ("QQQ", "SPY"):
        return np.linspace(100, 105, len(SESSIONS))
    if symbol == "^VIX":
        return soxx_closes("^VIX")
    base = soxx_closes("SOXX")
    k = 2 * ETFS.index(symbol) if symbol in ETFS and symbol != "SOXX" else 0  # distinct paths
    return np.concatenate([np.full(k, base[0]), base[: len(base) - k]])


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    bars = tuple(
        ProviderBar(
            symbol=symbol, session_date=session.date(), open=float(c), high=float(c) + 0.3,
            low=float(c) - 0.3, close=float(c), volume=1_000_000, adjusted=True,
        )
        for symbol in ALL
        for session, c in zip(SESSIONS, path_of(symbol), strict=True)
    )  # fmt: skip
    svc = service(
        tmp_path, ParquetRepository(tmp_path), FakeProvider(ProviderBatchResult(bars=bars)),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)
    manifest = tmp_path / "research" / "price_snapshots" / SNAPSHOT / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"end": "2026-06-30"}))
    core = BacktestCoreConfig(
        version="t", universe_type="RESEARCH_BACKTEST_BASKET", description="fixture",
        symbols=(BacktestCoreMemberConfig(
            symbol="AAA", sector="semiconductors", basket="A", selection_note="fixture"),),
    )  # fmt: skip

    def fixture_features(**kwargs):
        kwargs.pop("snapshot_run_id"), kwargs.pop("critical_gap_policy")
        return load_feature_history(**kwargs)

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("quant_system.cli.load_feature_history", fixture_features)
    monkeypatch.setattr("quant_system.cli.load_backtest_core_config", lambda **_: core)
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def invoke(universe, *extra):
    args = ["backtest", "panic-reentry", "--universe", universe, "--snapshot", SNAPSHOT,
            "--start", "2025-06-02", "--end", "2026-06-30", *extra]  # fmt: skip
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout[result.stdout.index("{") :])
    return json.loads((Path(out["report"]) / "report.json").read_text()), Path(out["report"])


def test_etf_universe_report_fields_and_files(cli_env):
    report, out_dir = invoke("etf")
    assert out_dir.parent == cli_env / "reports" / "panic"
    assert (out_dir / "report.md").read_text().startswith("# panic_reentry / universe etf")
    assert report["snapshot_run_id"] == SNAPSHOT and len(report["config_hash"]) == 64
    assert len(report["symbols"]) == 14 and report["signal_map"]["SPY"] == "QQQ"
    assert {"summary", "panic_b_alone", "earnings_blocked", "comparisons", "periods",
            "data_notes", "signal_episodes", "trades"} <= set(report)  # fmt: skip
    s = report["summary"]
    assert {"win_rate", "r", "worst_r", "exit_reason_share", "by_symbol", "by_sector", "by_year",
            "year_2022_sum_r"} <= set(s)  # fmt: skip
    assert s["entered"] >= 1  # fixture positions are still open at the data end
    assert sum(t["status"] != "no_entry" for t in report["trades"]) == s["entered"]
    assert set(report["periods"]) == {"2011-08", "2015-08", "2018Q4", "2020-03", "2022",
                                      "2024-08", "2025-04", "2026-11"}  # fmt: skip
    assert {"buy_and_hold", "vix_gt_threshold_hold_252", "batch_100_0_0"} <= set(
        report["comparisons"]
    )
    assert report["earnings_blocked"]["trigger_days"] == 0  # ETFs are exempt
    assert report["data_warning"] is None and "DATA WARNING" not in (out_dir / "report.md").read_text()
    assert {"vix_gt_threshold_hold_252_overlap", "unconditional_hold_252", "common_entries"} <= set(
        report["comparisons"]
    )
    assert "per ALERT day" in (out_dir / "report.md").read_text()
    assert report["panic_b_alone"]["alerts"] >= 1


def test_stock_without_earnings_data_is_blocked_and_counted(cli_env):
    result = CliRunner().invoke(app, ["backtest", "panic-reentry", "--universe", "A",
        "--snapshot", SNAPSHOT, "--start", "2025-06-02", "--end", "2026-06-30"])  # fmt: skip
    assert "WARNING: no earnings data" in result.output
    out = json.loads(result.stdout[result.stdout.index("{") :])
    report = json.loads((Path(out["report"]) / "report.json").read_text())
    assert report["data_warning"].startswith("no earnings data")
    assert (Path(out["report"]) / "report.md").read_text().count("DATA WARNING") == 1
    assert report["summary"]["entered"] == 0
    blocked = report["earnings_blocked"]
    assert blocked["trigger_days"] >= 1 and blocked["episodes_never_entered"] >= 1
    assert set(blocked["by_status"]) == {"earnings_unknown"}
    assert blocked["missing_earnings_data"] == blocked["trigger_days"]
    assert blocked["earnings_window"] == 0
    assert report["symbols"] == ["AAA"] and report["signal_map"] == {"AAA": "SOXX"}


def test_batch_pcts_override_and_comparison_three_config(cli_env, monkeypatch):
    seen = []
    real = panic_report.replay_panic

    def spy(features, cfg, **kwargs):
        seen.append(cfg.batch_pcts)
        return real(features, cfg, **kwargs)

    monkeypatch.setattr(panic_report, "replay_panic", spy)
    report, _ = invoke("etf", "--batch-pcts", "0,0.5,0.5")
    assert seen == [(0.0, 0.5, 0.5), (1.0, 0.0, 0.0)] and report["batch_pcts"] == [0, 0.5, 0.5]
    bad = CliRunner().invoke(
        app, ["backtest", "panic-reentry", "--universe", "etf", "--snapshot", SNAPSHOT,
              "--batch-pcts", "0.5,0.5,0.5"],
    )  # fmt: skip
    assert bad.exit_code != 0


def test_blocked_earnings_window_is_counted_as_blocked(cli_env):
    repository = ParquetRepository(cli_env)
    features = load_feature_history(
        repository=repository, database_path=cli_env / "db" / "analytics.duckdb",
        symbols=("AAA", "SOXX", "^VIX"), benchmark_symbol="QQQ", start=date(2025, 6, 2),
        end=date(2026, 6, 30),
    )  # fmt: skip
    from quant_system.settings import PROJECT_ROOT
    from quant_system.strategy.config import load_panic_reentry_config

    path = PROJECT_ROOT / "configs/strategy/panic_reentry.yaml"
    event = EarningsEvent(SESSIONS[140].date(), datetime(2025, 1, 2, tzinfo=NOW.tzinfo))
    report, _ = panic_report.run_panic_report(
        universe="A", snapshot_run_id=SNAPSHOT, features=features,
        cfg=load_panic_reentry_config(path), cfg_path=path, symbols=("AAA",),
        signal_map={"AAA": "SOXX"}, sector_of={"AAA": "semiconductors"},
        earnings={"AAA": (event,)}, data_dir=cli_env, start=date(2025, 6, 2),
        end=date(2026, 6, 30), run_id="blocked-test",
    )  # fmt: skip
    status = report["earnings_blocked"]["by_status"]
    assert status.get("blocked", 0) >= 1 and "earnings_unknown" not in status
    assert report["data_warning"] is None and report["earnings_blocked"]["earnings_window"] >= 1
    assert report["earnings_blocked"]["missing_earnings_data"] == 0


def test_vix_hold_ignores_signals_while_a_hold_is_open():
    dates = SESSIONS[:30]
    vix = np.full(30, 15.0)
    vix[[3, 4, 5, 20]] = 35.0  # 4 and 5 fall inside the first hold, 20 after it ended
    frame = pd.DataFrame(
        [
            {"symbol": s, "session_date_ny": d, "open": 100.0 + i, "high": 101.0 + i,
             "low": 99.0 + i, "close": float(vix[i]) if s == "^VIX" else 100.0 + i, "volume": 1.0}
            for s in ("AAA", "^VIX")
            for i, d in enumerate(dates)
        ]
    )  # fmt: skip
    valid = pd.Series(True, index=frame.index)
    out = vix_hold_trades(frame, valid, ["AAA"], dates[0].date(), dates[-1].date(), 30, 0, 0,
                          hold=5)  # fmt: skip
    assert out["signal_date"].tolist() == [dates[3].date(), dates[20].date()]
    assert out["entry_date"].tolist() == [dates[4].date(), dates[21].date()]
    assert out["exit_date"].tolist() == [dates[9].date(), dates[26].date()]
    assert not out["open"].any()


def d(i):
    return SESSIONS[i].date()


def hold_frame(n, vix_days, symbols=("AAA",)):
    vix = np.full(n, 15.0)
    vix[list(vix_days)] = 35.0
    return pd.DataFrame(
        [
            {"symbol": s, "session_date_ny": SESSIONS[i], "open": 100.0 + i, "high": 101.0 + i,
             "low": 99.0 + i, "close": float(vix[i]) if s == "^VIX" else 100.0 + i, "volume": 1.0}
            for s in (*symbols, "^VIX")
            for i in range(n)
        ]
    )  # fmt: skip


def test_overlap_and_no_overlap_comparison_two_with_costs():
    frame = hold_frame(60, [3, 4, 25])
    valid = pd.Series(True, index=frame.index)
    slip, comm = 0.001, 0.0005
    args = (frame, valid, ["AAA"], d(0), d(59), 30, slip, comm)
    no = vix_hold_trades(*args, hold=30)
    ov = vix_hold_trades(*args, hold=30, mode="overlap")
    assert no["signal_date"].tolist() == [d(3)]  # 4 and 25 fall inside the first hold
    assert no["exit_date"].tolist() == [d(34)]
    assert ov["signal_date"].tolist() == [d(3), d(25)]  # 4 is not a new trigger; 25 is
    assert ov["exit_date"].tolist() == [d(34), d(56)]
    entry, exit_ = 104 * 1.001, 134 * 0.999
    assert ov["return"].iloc[0] == pytest.approx(
        exit_ / entry - 1 - 0.0005 * exit_ / entry - 0.0005
    )
    assert no["return"].iloc[0] == pytest.approx(ov["return"].iloc[0])
    assert ov["return"].iloc[1] == pytest.approx(
        (156 * 0.999) / (126 * 1.001) - 1 - 0.0005 * (156 * 0.999) / (126 * 1.001) - 0.0005
    )
    cmp = hold_comparison(ov, "x")
    assert cmp["signal_day_clusters"]["signal_days"] == 2 and cmp["stats"]["n"] == 2


def test_missing_exit_bar_exits_next_valid_bar_and_keeps_later_signals():
    frame = hold_frame(30, [3, 12])
    valid = pd.Series(True, index=frame.index)
    bad = frame[(frame["symbol"] == "AAA") & (frame["session_date_ny"] == SESSIONS[9])].index
    valid.loc[bad] = False  # the planned exit bar (4 + 5) is invalid
    out = vix_hold_trades(frame, valid, ["AAA"], d(0), d(29), 30, 0, 0, hold=5)
    assert out["exit_date"].tolist() == [d(10), d(18)]
    assert out["exit_delayed"].tolist() == [True, False]
    assert out["signal_date"].tolist() == [d(3), d(12)] and not out["open"].any()
    assert hold_comparison(out, "x")["exit_delayed_trades"] == 1


def test_unconditional_baseline_counts_every_day_and_excludes_open_holds():
    frame = hold_frame(12, [])
    valid = pd.Series(True, index=frame.index)
    out = vix_hold_trades(frame, valid, ["AAA"], d(0), d(11), 30, 0, 0, hold=5, mode="unconditional")
    assert len(out) == 11 and int(out["open"].sum()) == 5  # signals 0..5 finish, 6..10 are open
    expected = [(106 + t) / (101 + t) - 1 for t in range(6)]
    cmp = hold_comparison(out, "x", with_trades=False)
    assert cmp["stats"]["n"] == 6 and cmp["stats"]["mean"] == pytest.approx(np.mean(expected))
    assert cmp["signal_day_clusters"]["signal_days"] == 6 and "trades" not in cmp


def test_buy_and_hold_and_net_use_slippage_and_commission():
    frame = pd.DataFrame(
        {"symbol": "AAA", "session_date_ny": SESSIONS[:3], "open": [100.0, 105.0, 108.0],
         "close": [102.0, 107.0, 110.0]}
    )
    valid = pd.Series(True, index=frame.index)
    out = buy_and_hold(frame, valid, ["AAA"], d(0), d(2), 0.001, 0.0005)
    entry, exit_ = 100 * 1.001, 110 * 0.999
    assert out["AAA"]["return"] == pytest.approx(exit_ / entry - 1 - 0.0005 * exit_ / entry - 0.0005)
    assert _net(100.0, 110.0, 0.01) == pytest.approx(0.1 - 0.011 - 0.01)


def trade(symbol, alert, fill, exit_, ret, r, w):
    return {"symbol": symbol, "alert_date": alert, "status": "closed", "fill_session": fill,
            "exit_session": exit_, "return_pct": ret, "r_multiple": r, "weight": w,
            "exit_reason": "stop"}  # fmt: skip


def test_summarize_trades_hand_numbers():
    rows = [
        trade("SPY", date(2022, 3, 7), date(2022, 3, 9), date(2022, 3, 15), 0.02, 1.0, 0.5),
        trade("QQQ", date(2022, 3, 7), date(2022, 3, 8), date(2022, 3, 10), -0.01, -0.5, 1.0),
        trade("SPY", date(2021, 5, 10), date(2021, 5, 11), date(2021, 5, 13), 0.03, 3.0, 0.6),
        trade("SPY", date(2020, 4, 1), date(2020, 4, 2), date(2020, 4, 6), 0.01, 1.0, 0.25),
        trade("SPY", date(2019, 4, 1), date(2019, 4, 2), date(2019, 4, 3), -0.02, -2.0, 1.0),
        {**trade("SPY", date(2022, 6, 1), None, None, np.nan, np.nan, np.nan), "status": "open"},
        {**trade("SPY", date(2022, 7, 1), None, None, np.nan, np.nan, np.nan), "status": "no_entry"},
    ]
    sector_of = dict.fromkeys(("SPY", "QQQ", "X1", "X2", "X3"), "s")
    s = summarize_trades(pd.DataFrame(rows), sector_of)
    assert (s["episodes"], s["entered"], s["open"], s["n"]) == (7, 6, 1, 5)
    assert s["by_year"]["2022"]["n"] == 2 and s["year_2022_sum_r"] == pytest.approx(0.5)
    assert s["year_2022_sum_r_per_symbol"] == pytest.approx(0.1)  # 0.5 over 5 universe symbols
    assert s["year_2022_mean_r_per_alert_day"] == pytest.approx(0.5)  # one ALERT day in 2022
    assert s["deployed_return"]["mean"] == pytest.approx(0.02)  # 0.04 -0.01 0.05 0.04 -0.02
    assert s["deployed_return"]["median"] == pytest.approx(0.04)
    assert s["hold_sessions"] == {"mean": pytest.approx(2.2), "median": pytest.approx(2.0)}
    assert s["alert_to_first_fill_sessions_median"] == pytest.approx(1.0)  # 2 1 1 1 1
    assert s["alert_day_clusters"]["n"] == 4  # 2022-03-07 averages 0.25
    assert s["alert_day_clusters"]["mean_r"] == pytest.approx((0.25 + 3 + 1 - 2) / 4)
    assert s["alert_day_clusters"]["median_r"] == pytest.approx((0.25 + 1) / 2)
    assert s["mean_r_per_symbol"] == pytest.approx((0.75 + -0.5) / 2)  # SPY 0.75, QQQ -0.5
    assert s["top3_years"] == [2021, 2020, 2022]
    assert s["top3_years_share_of_sum_r"] == pytest.approx(4.5 / 2.5)
    assert s["mean_r_ex_top3_years"] == pytest.approx(-2.0)


def test_earnings_block_reasons_are_counted_separately():
    trades = pd.DataFrame(
        {"n_earnings_veto": [3, 1, 0], "status": ["no_entry", "closed", "closed"],
         "earnings_status": [{"earnings_unknown": 2, "blocked": 1}, {"blocked": 1}, {}]}
    )
    out = earnings_blocks(trades)
    assert (out["trigger_days"], out["episodes"], out["episodes_never_entered"]) == (4, 2, 1)
    assert (out["missing_earnings_data"], out["earnings_window"]) == (2, 2)


def test_panic_b_alone_counts_non_vix_alerts_and_missing_vix():
    class R:
        signal_episodes = pd.DataFrame({"alert_date": [d(1), d(2), d(3)]})

    vix = pd.Series([35.0, 20.0], index=pd.to_datetime([SESSIONS[1], SESSIONS[2]]))
    out = panic_b_alone(R, vix, 30)  # day 3 has no VIX: conservatively not condition A
    assert out == {"alerts": 3, "b_alone": 2, "a_true": 1, "vix_missing": 1}


def test_common_entries_compares_only_episodes_closed_in_both():
    a = pd.DataFrame([trade("X", d(1), d(2), d(3), 0.1, 1.0, 1), trade("X", d(5), d(6), d(7), 0.2, 2.0, 1)])
    b = pd.DataFrame([trade("X", d(1), d(2), d(3), -0.1, -1.0, 1), trade("Y", d(9), d(10), d(11), 0.5, 5.0, 1)])
    out = common_entries(a, b)
    assert out["n"] == 1 and out["this_run"] == {"mean_r": 1.0, "mean_return": 0.1}
    assert out["batch_100_0_0"] == {"mean_r": -1.0, "mean_return": -0.1}


def test_rearm_cooldown_option_segments_dev_split_and_compare_to(cli_env):
    old, old_dir = invoke("etf", "--rearm-cooldown", "none")
    new, new_dir = invoke("etf", "--compare-to", str(old_dir))
    assert old["rearm_cooldown"] is None and new["rearm_cooldown"] == 5  # default from config
    assert invoke("etf", "--rearm-cooldown", "7")[0]["rearm_cooldown"] == 7
    assert {"panic_segments", "dev_split"} <= set(new) and "compare_to" not in old
    assert {"year_2022_by_symbol", "worst_trade"} <= set(new["summary"])
    cmp_ = new["compare_to"]
    assert cmp_["old_run_id"] == old["run_id"] and {"added", "removed", "changed"} <= set(cmp_)
    assert "## Consecutive-panic segments" in (new_dir / "report.md").read_text()
    assert "## Comparison with old run" in (new_dir / "report.md").read_text()
    bad = CliRunner().invoke(app, ["backtest", "panic-reentry", "--universe", "etf", "--snapshot",
                                   SNAPSHOT, "--rearm-cooldown", "0"])  # fmt: skip
    assert bad.exit_code != 0


def _trade(sym, alert, r, reason="stop", status="closed"):
    return {"symbol": sym, "alert_date": alert, "r_multiple": r, "exit_reason": reason, "status": status}


def test_compare_runs_flags_negative_dev_mean_and_worse_worst_trade():
    old = [_trade("A", "2020-03-02", 1.0), _trade("A", "2022-01-05", -1.0)]
    new = [*old, _trade("B", "2020-03-20", -1.5), _trade("B", "2022-06-01", 2.0, status="open")]
    c = panic_report.compare_runs(new, old)
    assert [x["symbol"] for x in c["added"]] == ["B"] and c["removed"] == [] and c["changed"] == []
    assert c["added_dev_mean_r"] == -1.5 and len(c["warnings"]) == 3  # net <= 0, dev mean <= 0, worst worse
    assert len(c["focus"]["2020-03"]["added"]) == 1
    ok = panic_report.compare_runs([*old, _trade("B", "2020-03-20", 0.4)], old)
    assert ok["warnings"] == [] and ok["added_r"]["mean"] == 0.4


def test_panic_segments_merge_alerts_within_entry_window():
    sig = pd.DataFrame({"alert_date": [SESSIONS[0].date(), SESSIONS[10].date(), SESSIONS[100].date()]})
    done = pd.DataFrame({"alert_date": [SESSIONS[0].date(), SESSIONS[10].date(), SESSIONS[100].date()],
                         "r_multiple": [1.0, 2.0, -1.0]})  # fmt: skip
    seg = panic_report.panic_segments(sig, done, 60)
    assert [(g["alert_days"], g["rounds"], g["sum_r"]) for g in seg] == [(2, 2, 3.0), (1, 1, -1.0)]


def test_compare_runs_net_r_segments_and_comparability():
    old = [_trade("A", "2020-03-02", 1.0), _trade("A", "2022-01-05", -1.0)]
    new = [_trade("A", "2020-03-02", 1.0), _trade("B", "2020-03-10", 0.5), _trade("A", "2022-01-05", -1.0)]
    c = panic_report.compare_runs(new, [*old[:1], _trade("C", "2022-01-06", 3.0)])
    assert (c["added_sum_r"], c["removed_sum_r"], c["net_sum_r"]) == (-0.5, 3.0, -3.5)
    assert c["removed_r"]["n"] == 1 and any("net R" in w for w in c["warnings"])
    seg = {g["first_alert"]: g for g in c["segments"]}
    assert seg["2022-01-05"]["removed"] == {"n": 1, "sum_r": 3.0}
    base = {k: 1 for k in panic_report.COMPARABLE_FIELDS}
    panic_report.check_comparable(base, dict(base))
    with pytest.raises(ValueError, match="lacks fields"):
        panic_report.check_comparable(base, {})
    with pytest.raises(ValueError, match="not comparable"):
        panic_report.check_comparable(base, {**base, "end": 2})


def test_rearm_cooldown_garbage_is_a_bad_parameter_and_none_run_id(cli_env):
    bad = CliRunner().invoke(app, ["backtest", "panic-reentry", "--universe", "etf", "--snapshot",
                                   SNAPSHOT, "--rearm-cooldown", "abc"])  # fmt: skip
    assert bad.exit_code == 2
    report, _ = invoke("etf", "--rearm-cooldown", "none")
    assert "-cdnone-" in report["run_id"] and report["overrides"] == {"rearm_cooldown": None}
