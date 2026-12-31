import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.tp_diagnostics import (
    DEV_END,
    dev_fills,
    diagnose_variant,
    group_stats,
    quartile_labels,
)


def ev(signal, entry, exit_, r=1.0, *, status="entered", open_=False):
    return {
        "symbol": "AAA", "signal_session": signal, "entry_session": entry,
        "exit_session": exit_, "entry_status": status, "open": open_,
        "r_multiple": r, "return_pct": r / 10,
    }  # fmt: skip


def test_dev_fills_excludes_exit_after_dev_end_and_all_2021_signals():
    events = pd.DataFrame(
        [
            ev("2020-06-01", "2020-06-02", "2020-06-10"),  # kept
            ev("2020-12-20", "2020-12-21", "2021-01-06"),  # exit past DEV_END: truncated
            ev("2020-12-31", "2021-01-04", "2021-01-08"),  # signal on DEV_END, exit after
            ev("2021-01-04", "2021-01-05", "2021-01-12"),  # holdout signal
            ev("2020-03-02", "2020-03-03", None, open_=True),  # still open
            ev("2020-04-01", "2020-04-02", None, status="gap_skip"),
        ]
    )
    out, counts = dev_fills(events)
    assert list(out["signal_session"]) == ["2020-06-01"]
    assert counts == {"kept": 1, "truncated": 4}
    assert pd.to_datetime(out["exit_session"]).max() <= pd.Timestamp(DEV_END)


def test_group_stats_by_hand():
    g = pd.DataFrame({"r_multiple": [1.0, -1.0, 3.0], "return_pct": [0.1, -0.1, 0.3],
                      "hold_days": [2, 3, 5]})  # fmt: skip
    s = group_stats(g)
    assert (s["n"], s["mean"], s["median"]) == (3, pytest.approx(1.0), 1.0)
    assert s["win_rate"] == pytest.approx(2 / 3)
    assert s["annual_return"] == pytest.approx(0.3 / 10 * 252)


def test_quartiles_and_groups_by_hand():
    x = pd.Series(np.arange(8.0))
    labels, edges = quartile_labels(x)
    assert list(labels) == ["Q1", "Q1", "Q2", "Q2", "Q3", "Q3", "Q4", "Q4"]
    assert edges[0] == 0 and edges[-1] == 7
    f = pd.DataFrame(
        {
            "trigger": ["breakout"] * 4 + ["higher_low"] * 4,
            "r_multiple": [1, 1, 1, 1, -1, -1, -1, 3.0],
            "return_pct": [0.1] * 4 + [-0.1] * 3 + [0.3],
            "hold_days": [3, 10, 30, 70, 1, 2, 3, 4],
            "regime": "GREEN",
            "sector": "tech",
            "rel_strength": x.to_numpy(),
            "ma50_atr_dist": x.to_numpy(),
            "pullback_depth": x.to_numpy(),
            "entry_atr_dist": x.to_numpy(),
        }
    )
    d = diagnose_variant(f, "tp_native")["by"]
    assert d["trigger"]["groups"]["breakout"]["mean"] == 1.0
    assert d["trigger"]["groups"]["higher_low"]["median"] == -1.0
    assert {k: v["n"] for k, v in d["hold_days"]["groups"].items()} == {
        "<=5": 5, "6-20": 1, "21-60": 1, ">60": 1,
    }  # fmt: skip
    assert d["pullback_depth"]["groups"]["Q4"]["n"] == 2
    assert "hold_days" not in diagnose_variant(f, "btd_common")["by"]
