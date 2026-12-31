"""E1 trend entry state and re-entry gate (pure; shared by scan and backtest)."""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant_system.quality.prices import price_quality_mask

DEFAULT_COOLDOWN_SESSIONS = 5


def e1_state_series(frame: pd.DataFrame) -> pd.Series:
    """E1 state per row: close > ma50 and ma50_slope20 > 0; NaN/invalid inputs -> False."""
    values = frame[["close", "ma50", "ma50_slope20"]].apply(pd.to_numeric, errors="coerce")
    finite = pd.Series(np.isfinite(values).all(axis=1), index=frame.index)
    usable = finite & price_quality_mask(frame)
    state = (values["close"] > values["ma50"]) & (values["ma50_slope20"] > 0)
    return (state & usable).astype(bool)


def e1_state(frame: pd.DataFrame, t) -> bool:
    """E1 state at session t; frame holds the symbol's full history sorted by session."""
    row = locate_session(frame, t)
    return bool(e1_state_series(frame).iloc[row])


def e1_entry_decision(
    frame: pd.DataFrame,
    t,
    *,
    is_flat: bool,
    last_exit_fill_session=None,
    cooldown_sessions: int = DEFAULT_COOLDOWN_SESSIONS,
) -> bool:
    """Enter at the t+1 open when state is true, flat, and the cooldown has elapsed."""
    if not is_flat or not e1_state(frame, t):
        return False
    if last_exit_fill_session is None:
        return True
    gap = locate_session(frame, t) - locate_session(frame, last_exit_fill_session)
    return gap >= cooldown_sessions


def locate_session(frame: pd.DataFrame, session) -> int:
    sessions = pd.to_datetime(frame["session_date_ny"])
    matches = np.flatnonzero((sessions == pd.Timestamp(session)).to_numpy())
    if len(matches) != 1:
        raise KeyError(f"session {session} not found exactly once in frame")
    return int(matches[0])
