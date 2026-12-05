# ruff: noqa: E501
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from test_panic_report_cli import SNAPSHOT, cli_env  # noqa: F401  (fixture)
from typer.testing import CliRunner

from quant_system.backtest.routed_report import (
    closed_trades,
    control_check,
    mode_stats,
    red_no_panic,
    route_buy_the_dip,
    route_grid,
)
from quant_system.cli import app

D = pd.bdate_range("2024-01-02", periods=8)  # plain weekdays are enough for the grid


def feats(symbols=("AAA",)):
    rows = [
        {"symbol": s, "session_date_ny": d, "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i,
         "close": 100.0 + i, "volume": 1.0}
        for s in symbols
        for i, d in enumerate(D)
    ]  # fmt: skip
    return pd.DataFrame(rows)


def states(*per_day):  # one signal ETF "SIG", state per session
    return pd.DataFrame({"signal_symbol": "SIG", "session_date": [d.date() for d in D],
                         "state": per_day})  # fmt: skip


def regime(*per_day):
    return pd.Series(list(per_day), index=D)


def grid_for(st, rg):
    return route_grid(feats(), ["AAA"], {"AAA": "SIG"}, states(*st), regime(*rg))


def test_route_switches_modes_on_synthetic_data():
    g = grid_for(
        ["IDLE", "ALERT", "ARMED", "IDLE", "IDLE", "IDLE", "IDLE", "IDLE"],
        ["GREEN", "GREEN", "RED", "RED", "YELLOW", "RED", "RED", "GREEN"],
    )
    assert g["route"].tolist() == [
        "buy_the_dip", "panic_reentry", "panic_reentry", "none", "buy_the_dip", "none", "none", "buy_the_dip"
    ]


def test_missing_signal_state_falls_back_conservatively():
    g = grid_for([None] * 8, ["RED"] * 8)
    assert set(g["route"]) == {"none"}


def test_buy_the_dip_rejected_in_red_or_panic_and_counted():
    g = grid_for(
        ["IDLE", "ALERT", "ARMED", "IDLE", "IDLE", "IDLE", "IDLE", "IDLE"],
        ["GREEN", "GREEN", "GREEN", "RED", "YELLOW", "RED", "RED", "GREEN"],
    )
    rows = pd.DataFrame({"symbol": "AAA", "atr20": 1.0,
                         "signal_session": [D[i].date() for i in (0, 1, 2, 3, 4, 5)]})  # fmt: skip
    # a day with no price row at all is rejected and counted separately
    rows = pd.concat(
        [rows, pd.DataFrame({"symbol": ["AAA"], "atr20": [1.0], "signal_session": [date(2030, 1, 3)]})]
    )
    kept, counts = route_buy_the_dip(rows, g)
    assert kept["signal_session"].tolist() == [D[0].date(), D[4].date()]
    assert counts == {"raw": 7, "accepted": 2, "rejected_panic_window": 2,
                      "rejected_red_no_panic": 2, "rejected_no_route_row": 1}  # fmt: skip


def test_red_no_panic_days_and_forward_return():
    g = grid_for(
        ["IDLE", "IDLE", "ALERT", "IDLE", "IDLE", "IDLE", "IDLE", "IDLE"],
        ["GREEN", "RED", "RED", "RED", "RED", "GREEN", "GREEN", "GREEN"],
    )
    out = red_no_panic(g)
    # none days: sessions 1, 3, 4 (session 2 is a panic window)
    assert out["symbol_days"] == 3 and out["valid_symbol_days"] == 8
    assert out["share"] == 3 / 8 and out["sessions"] == 3 and out["sessions_total"] == 8
    closes = [100.0 + i for i in range(8)]
    fwd = [closes[i + 1] / closes[i] - 1 for i in (1, 3, 4)]
    none = out["forward_by_route"]["none"]
    assert none["fwd_n"] == 3 and np.isclose(none["fwd_mean"], np.mean(fwd))
    assert none["fwd_up_share"] == 1.0 and none["clustered_dates"] == 3
    assert np.isclose(none["clustered_mean"], np.mean(fwd))
    assert np.isclose(none["clustered_se"], np.std(fwd, ddof=1) / np.sqrt(3))
    same_day = [closes[i] / closes[i - 1] - 1 for i in (1, 3, 4)]
    assert np.isclose(none["same_day_mean"], np.mean(same_day))  # kept, but labelled synchronous
    # the last session has no t+1: it is in "all" with a symbol-day but not in the forward sample
    allr = out["forward_by_route"]["all"]
    assert allr["symbol_days"] == 8 and allr["fwd_n"] == 7
    assert out["forward_by_route"]["panic_reentry"]["fwd_n"] == 1
    assert out["route_day_counts"] == {"buy_the_dip": 4, "none": 3, "panic_reentry": 1}
    assert "compounded_return" not in out["by_symbol"]["AAA"]


def test_forward_return_requires_adjacent_session():
    f = feats()
    f = f[f["session_date_ny"] != D[3]]  # session 3 has no valid price: t=2 has no adjacent t+1
    g = route_grid(f, ["AAA"], {"AAA": "SIG"}, states(*["IDLE"] * 8), regime(*["GREEN"] * 8))
    assert np.isnan(g.loc[g["session"] == D[2], "fwd"]).all()
    assert g.loc[g["session"] == D[4], "fwd"].notna().all()


def test_control_identical_and_dedup_difference_is_reported():
    g = grid_for(
        ["IDLE", "ALERT", "IDLE", "IDLE", "IDLE", "IDLE", "IDLE", "IDLE"], ["GREEN"] * 8
    )

    def ev(days, r):
        return pd.DataFrame({"symbol": "AAA", "signal_session": [D[i].date() for i in days],
                             "entry_status": "entered", "r_multiple": r,
                             "entry_session": [D[i + 1].date() for i in days],
                             "exit_session": [D[i + 2].date() for i in days],
                             "return_pct": [x / 100 for x in r]})  # fmt: skip

    base = ev([0, 1, 4], [1.0, 2.0, 3.0])  # day 1 is a panic day -> outside the comparison
    same = control_check(base, ev([0, 4], [1.0, 3.0]), g)
    assert same["identical_on_dip_days"] and same["baseline_entered_on_dip_days"] == 2
    diff = control_check(base, ev([0, 3, 4], [1.0, 9.0, 3.0]), g)
    assert not diff["identical_on_dip_days"] and diff["only_in_routed"] == 1
    # NaN on both sides is the same; a changed exit or NaN on one side only is a difference
    nan_base, nan_routed = ev([0], [float("nan")]), ev([0], [float("nan")])
    assert control_check(nan_base, nan_routed, g)["identical_on_dip_days"]
    moved = ev([0], [float("nan")]).assign(exit_session=D[6].date())
    assert control_check(nan_base, moved, g)["common_trades_with_any_difference"] == 1
    assert control_check(ev([0], [1.0]), nan_routed, g)["common_trades_with_any_difference"] == 1


def test_closed_trades_use_each_modes_own_r_and_deployed_return():
    btd = pd.DataFrame({"symbol": ["A"], "signal_session": [date(2024, 1, 2)], "entry_status": ["entered"],
                        "entry_session": [date(2024, 1, 3)], "exit_session": [date(2024, 1, 8)],
                        "return_pct": [0.02], "r_multiple": [0.5], "open": [False]})  # fmt: skip
    panic = pd.DataFrame({"symbol": ["A", "A"], "alert_date": [date(2024, 2, 1)] * 2,
                          "status": ["closed", "no_entry"], "fill_session": [date(2024, 2, 5), None],
                          "exit_session": [date(2024, 2, 12), None], "return_pct": [0.03, None],
                          "r_multiple": [2.0, None], "weight": [0.6, None]})  # fmt: skip
    t = closed_trades(btd, panic)
    assert t["mode"].tolist() == ["buy_the_dip", "panic_reentry"]
    assert t["deployed_return"].tolist() == [0.02, 0.05] and t["r"].tolist() == [0.5, 2.0]
    s = mode_stats(t[t["mode"] == "panic_reentry"])
    assert s["closed"] == 1 and s["hold_sessions"]["median"] == 5 and s["r"]["mean"] == 2.0


def test_routed_smoke_fixture_to_report_json(cli_env, monkeypatch):  # noqa: F811
    for module in ("quant_system.cli", "quant_system.backtest.routed_report"):
        monkeypatch.setattr(f"{module}.FULL_HISTORY_START", date(2025, 6, 2))  # fixture history
    out = None
    for universe in ("etf", "A"):
        result = CliRunner().invoke(app, ["backtest", "routed", "--universe", universe,
            "--snapshot", SNAPSHOT, "--end", "2026-06-30"])  # fmt: skip
        assert result.exit_code == 0, result.output
        out = json.loads(result.stdout[result.stdout.index("{") :])
        report = json.loads((Path(out["report"]) / "report.json").read_text())
        assert report["replay_start"] == "2025-06-02" and report["snapshot_run_id"] == SNAPSHOT
        assert {"by_mode", "signals_per_year", "buy_the_dip_routing", "red_no_panic",
                "buy_the_dip_only_control"} <= set(report)  # fmt: skip
        assert (Path(out["report"]) / "report.md").read_text().startswith("# routed")
        assert Path(out["report"]).parent == cli_env / "reports" / "routed"
        if universe == "etf":
            assert report["by_mode"]["panic_reentry"]["entered"] >= 1
            assert report["data_warning"] is None and report["ab_caveat"] is None
        else:  # stocks have no earnings data in the fixture: panic is blocked, said so
            assert report["by_mode"]["panic_reentry"]["entered"] == 0
            assert report["data_warning"].startswith("no earnings data")
            assert "A/B caveat" in (Path(out["report"]) / "report.md").read_text()
            assert {"n", "r_mean", "r_median", "win_rate", "r_se"} <= set(report["buy_the_dip_rejected_stats"])
    bad = CliRunner().invoke(app, ["backtest", "routed", "--universe", "Z", "--snapshot", SNAPSHOT])
    assert bad.exit_code != 0
