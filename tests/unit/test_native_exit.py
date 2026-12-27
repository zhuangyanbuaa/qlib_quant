"""Shared native exit: unchanged defaults, the ratcheted trail and the unsuppressed replay."""

import numpy as np
import pandas as pd
import pytest
from test_trend_pullback import CFG, CORE, SECTOR_MAP, SESSIONS, day, flat, world

from quant_system.backtest.signal_outcomes import (
    Bars,
    evaluate_signal_outcomes,
    native_exit,
    session_positions,
)
from quant_system.settings import PROJECT_ROOT
from quant_system.strategy.config import load_ratchet_trend_pullback_config
from quant_system.strategy.daily_loop import run

GOLDEN = PROJECT_ROOT / "tests/fixtures/trend_pullback"
RATCHET = load_ratchet_trend_pullback_config()


def sample(symbol, seed, n=600):
    """Seeded random walk with missing-ATR and stale days."""
    rng = np.random.default_rng(seed)
    close = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.015, n)))
    open_ = np.r_[close[0], close[:-1]] * (1 + rng.normal(0, 0.008, n))
    atr = close * rng.uniform(0.01, 0.04, n)
    atr[rng.choice(n, 30, replace=False)] = np.nan
    stale = np.zeros(n, bool)
    stale[rng.choice(n, 20, replace=False)] = True
    return pd.DataFrame(
        {
            "symbol": symbol, "session_date_ny": SESSIONS[:n], "open": open_,
            "high": np.maximum(open_, close) * 1.005, "low": np.minimum(open_, close) * 0.995,
            "close": close, "atr14": atr, "is_stale": stale,
        }
    )  # fmt: skip


def golden_outcomes() -> str:
    """Signal outcomes under default switches, as CSV."""
    bars = pd.concat([sample(s, k) for k, s in enumerate(("AAA", "BBB", "CCC"))])
    signals = pd.DataFrame(
        [
            {"symbol": r.symbol, "signal_session": r.session_date_ny.date(),
             "S": r.close * (0.6, 0.9, 0.97)[k % 3], "atr20": r.close * 0.02}
            for k, r in enumerate(bars.iloc[::7].itertuples())
        ]
    )  # fmt: skip
    out = evaluate_signal_outcomes(
        signals, bars, CFG, "native", corporate_actions={"AAA": [day(200), day(450)]}
    )
    return out.to_csv(index=False, float_format="%.10g")


def walk(seed, n=600):
    rng = np.random.default_rng(seed)
    return 100 * np.exp(np.cumsum(rng.normal(0.002, 0.018, n))), rng.uniform(5e5, 2e6, n)


def golden_events(**kwargs) -> pd.DataFrame:
    """Full daily-loop events over random walks."""
    frames = []
    for seed in range(12):
        close, volume = walk(seed)
        result = run(
            world(close, volume, symbol="AAA"), CFG, start=day(0), end=day(599),
            symbols=("AAA",), sector_map=SECTOR_MAP, core=CORE, corporate_actions={}, **kwargs,
        )  # fmt: skip
        frames.append(result.events.assign(seed=seed))
    return pd.concat(frames, ignore_index=True)


def events_csv() -> str:
    return golden_events().to_csv(index=False, float_format="%.10g")


def test_default_switches_match_output_captured_before_the_change():
    # fixtures were written by the code before the exit function was extracted
    assert golden_outcomes() == (GOLDEN / "outcomes.csv").read_text()
    assert events_csv() == (GOLDEN / "events.csv").read_text()


def held(close, atr=1.0, S=95.0, valid=None, cfg=RATCHET):
    """native_exit of a position entered at row 0."""
    close = np.asarray(close, float)
    atr = np.broadcast_to(np.asarray(atr, float), close.shape)
    b = Bars(SESSIONS[: len(close)], close, close, close, close, atr, valid)
    return native_exit(b, 0, S, cfg)


def test_loader_is_the_yaml_plus_ratchet():
    assert not CFG.trail_ratchet
    assert CFG.model_copy(update={"trail_ratchet": True}) == RATCHET


def test_ratcheted_stop_never_falls():
    close = [100, 110, 110, 109, 108]
    atr = [1, 1, 3, 3, 3]  # a wider ATR would lower the unratcheted line to 101
    levels = [held(close[: n + 1], atr[: n + 1])[2] for n in range(len(close))]
    assert levels == [97, 107, 107, 107, 107]
    assert held(close, atr, cfg=CFG)[2] == 101
    assert held([*close, 106], [*atr, 3])[:2] == (5, "trail")
    assert held([*close, 106], [*atr, 3], cfg=CFG)[:2] == (None, None)


def test_exit_on_session_60_counting_the_entry_day():
    rising = 100 + np.arange(80) * 0.01
    assert held(rising[:59])[0] is None
    assert held(rising)[:2] == (CFG.max_hold - 1, "time") == (59, "time")


@pytest.mark.parametrize("missing", ["atr", "bar"])
def test_missing_atr_or_bad_bar_carries_the_stop(missing):
    close, atr, valid = [100, 110, 90], np.ones(3), np.ones(3, bool)
    if missing == "atr":
        atr[2] = np.nan
    else:
        valid[2] = False
    assert held(close, atr, valid=valid) == (None, None, 107)  # even below S
    assert held([*close, 100], [*atr, 1], valid=np.r_[valid, True]) == (3, "trail", 107)


def test_corporate_action_forces_the_exit():
    b = Bars(SESSIONS[:5], *[flat(5)] * 4, np.ones(5))
    forced = session_positions(b.dates)[3]
    assert native_exit(b, 0, 95.0, RATCHET, forced)[:2] == (3, "corporate_action")


def test_later_bars_do_not_change_earlier_decisions():
    frame = sample("AAA", 1)
    full = Bars.from_frame(frame)
    changed = frame.copy()
    changed.loc[300:, ["open", "high", "low", "close", "atr14"]] *= 0.5
    other = Bars.from_frame(changed)
    decided = 0
    for e in range(0, 300, 11):
        S = 0.8 * full.c[e]
        j, reason, level = native_exit(full, e, S, RATCHET)
        if j is not None and j < 300:
            assert native_exit(other, e, S, RATCHET) == (j, reason, level)
            decided += 1
        cut = Bars.from_frame(frame.iloc[:300])
        assert native_exit(cut, e, S, RATCHET)[0] == (j if j is not None and j < 300 else None)
    assert decided


def test_suppress_open_false_reports_triggers_while_a_trade_is_open():
    before, after = golden_events(), golden_events(suppress_open=False)
    keys = ["seed", "signal_session"]
    assert set(map(tuple, before[keys].values)) < set(map(tuple, after[keys].values))
    overlaps = 0
    for _, g in after[after.entry_status.isin(["entered", "pending"])].groupby("seed"):
        g = g.sort_values("signal_session")
        for a, b in zip(g.itertuples(), g.iloc[1:].itertuples(), strict=False):
            overlaps += pd.isna(a.exit_session) or b.signal_session < a.exit_session
    assert overlaps
