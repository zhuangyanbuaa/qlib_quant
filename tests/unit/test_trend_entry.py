import pandas as pd

from quant_system.strategy.trend_entry import e1_entry_decision, e1_state, e1_state_series
from quant_system.universe.config import load_rotation_config


def make_frame(closes, ma50=None, slope=None):
    n = len(closes)
    return pd.DataFrame(
        {
            "session_date_ny": pd.bdate_range("2024-01-02", periods=n),
            "close": [float(c) for c in closes],
            "ma50": [100.0] * n if ma50 is None else ma50,
            "ma50_slope20": [1.0] * n if slope is None else slope,
        }
    )


def test_e1_state_requires_close_above_ma_and_positive_slope() -> None:
    frame = make_frame(
        [101, 100, 99, 101, 101, 101],
        slope=[1, 1, 1, 0, -1, float("nan")],
    )
    assert e1_state_series(frame).tolist() == [True, False, False, False, False, False]


def test_e1_state_nan_input_and_invalid_row_false() -> None:
    frame = make_frame([101, 101], ma50=[float("nan"), 100.0])
    frame["is_stale"] = [False, True]
    assert not e1_state(frame, frame["session_date_ny"].iloc[0])
    assert not e1_state(frame, frame["session_date_ny"].iloc[1])


def test_cooldown_four_sessions_blocked_five_allowed() -> None:
    frame = make_frame([101] * 12)
    s = frame["session_date_ny"]
    assert not e1_entry_decision(frame, s[4], is_flat=True, last_exit_fill_session=s[0])
    assert e1_entry_decision(frame, s[5], is_flat=True, last_exit_fill_session=s[0])
    assert e1_entry_decision(frame, s[0], is_flat=True)


def test_entry_requires_flat_and_state() -> None:
    frame = make_frame([101, 99])
    s = frame["session_date_ny"]
    assert not e1_entry_decision(frame, s[0], is_flat=False)
    assert not e1_entry_decision(frame, s[1], is_flat=True)


def test_cooldown_comes_from_config() -> None:
    assert load_rotation_config().e1.cooldown_sessions == 5
    assert load_rotation_config().exits.max_hold_sessions == 252
