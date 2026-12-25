from datetime import date

import pandas as pd
import pytest

from quant_system.decision.hierarchy import HierarchyProxy, compute_symbol_states


def states(drifts, drop_last=None, **kwargs):
    days = pd.bdate_range(end="2026-06-30", periods=90)
    prices = pd.DataFrame(
        {
            "symbol": symbol, "session_date_ny": day.date(), "open": close, "high": close,
            "low": close, "close": close, "adjusted_close": close, "volume": 1000,
            "is_stale": False, "quality_flags": [],
        }
        for symbol, drift in drifts.items()
        for i, day in enumerate(days)
        if not (symbol == drop_last and i == len(days) - 1)
        for close in [100 * (1 + drift) ** i]
    )  # fmt: skip
    proxies = tuple(
        HierarchyProxy(symbol=s, layer="stock", role="digest_only", proxy_for=s, tradable=False)
        for s in ("SPY", "QQQ", "AAA")
    )
    return compute_symbol_states(
        prices=prices, proxies=proxies, as_of=date(2026, 6, 30), **kwargs
    )


@pytest.mark.parametrize(
    ("qqq", "spy", "gain"),
    # The relative-strength point, plus CONFIRMED_REVERSAL (3) instead of REVERSAL_ATTEMPT (2).
    [(0.002, 0.001, 2.0), (0.001, 0.002, 0.0)],
)
def test_qqq_scores_relative_strength_against_spy(qqq, spy, gain):
    drifts = {"QQQ": qqq, "SPY": spy, "AAA": 0.003}
    old, new = states(drifts), states(drifts, self_benchmark_symbol="SPY")
    assert old["QQQ"]["relative_return_20d"] == 0
    assert (new["QQQ"]["relative_return_20d"] > 0) is (qqq > spy)
    assert new["QQQ"]["score_raw"] - old["QQQ"]["score_raw"] == gain
    assert {s: new[s] for s in ("SPY", "AAA")} == {s: old[s] for s in ("SPY", "AAA")}


@pytest.mark.parametrize(
    ("drifts", "drop_last"),
    [
        ({"QQQ": 0.002, "AAA": 0.003}, None),
        ({"QQQ": 0.002, "SPY": 0.001, "AAA": 0.003}, "SPY"),
    ],
)
def test_qqq_has_no_score_without_a_current_spy_bar(drifts, drop_last):
    new = states(drifts, drop_last, self_benchmark_symbol="SPY")
    assert new["QQQ"]["reversal_score"] is None
    assert new["AAA"]["reversal_score"] is not None
