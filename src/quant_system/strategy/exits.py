"""R1 exit rules: pure, close-judged, shared by backtest and live position checks.

Every rule has the contract
``rule(entry_fill_price, signal_session, fill_session, feature_frame, t) -> ExitDecision``.
``feature_frame`` is the symbol's features over its full available history (so ATR/MA are
warmed up), sorted by ``session_date_ny``. A decision at t is judged on the close of t and
filled at the t+1 open by the caller. Rows failing the price quality mask are unavailable.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

import numpy as np
import pandas as pd

from quant_system.quality.prices import price_quality_mask
from quant_system.strategy.trend_entry import locate_session

MAX_HOLD_SESSIONS = 252
MAX_HOLD_REASON = "max_hold"


@dataclass(frozen=True)
class ExitDecision:
    exit: bool
    reason: str
    stop_level: float | None = None


@dataclass(frozen=True)
class FirstExit:
    t: pd.Timestamp
    reason: str
    stop_level: float | None


ExitRule = Callable[[float, object, object, pd.DataFrame, object], ExitDecision]


def _series(frame: pd.DataFrame, name: str) -> np.ndarray:
    values = pd.to_numeric(frame[name], errors="coerce").to_numpy(dtype=float)
    usable = price_quality_mask(frame).to_numpy(dtype=bool)
    return np.where(usable, values, np.nan)


def _positions(frame: pd.DataFrame, fill_session, t) -> tuple[int, int]:
    fill, now = locate_session(frame, fill_session), locate_session(frame, t)
    if now < fill:
        raise ValueError("t precedes fill_session")
    return fill, now


def _with_max_hold(decision: ExitDecision, held: int, max_hold: int) -> ExitDecision:
    if decision.exit:
        return decision
    if held >= max_hold:
        return ExitDecision(True, MAX_HOLD_REASON, decision.stop_level)
    return decision


def _highest_close(close: np.ndarray, fill: int, now: int) -> float:
    window = close[fill : now + 1]
    return float(np.max(window)) if np.isfinite(window).all() else float("nan")


def chandelier(
    k: float,
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    fill, now = _positions(frame, fill_session, t)
    close, atr = _series(frame, "close"), _series(frame, "atr20")
    high = _highest_close(close, fill, now)
    stop = high - k * atr[now]
    if np.isfinite(stop) and close[now] < stop:
        return ExitDecision(True, f"chandelier_{k:g}", float(stop))
    level = float(stop) if np.isfinite(stop) else None
    return _with_max_hold(ExitDecision(False, "hold", level), now - fill, max_hold)


def ma50_break(
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    fill, now = _positions(frame, fill_session, t)
    close, ma50 = _series(frame, "close"), _series(frame, "ma50")
    if now - 1 >= fill:
        below = close[now - 1 : now + 1] < ma50[now - 1 : now + 1]
        if below.all():
            return ExitDecision(True, "ma50_break", None)
    return _with_max_hold(ExitDecision(False, "hold", None), now - fill, max_hold)


def profit_lock(
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    fill, now = _positions(frame, fill_session, t)
    close, atr = _series(frame, "close"), _series(frame, "atr20")
    risk = 2.0 * atr[locate_session(frame, signal_session)]
    if not np.isfinite(risk) or risk <= 0:
        return ExitDecision(False, "unavailable", None)
    stop = entry_fill_price - risk
    high = -np.inf
    for i in range(fill, now + 1):
        if not np.isfinite(close[i]):
            return ExitDecision(False, "unavailable", None)
        high = max(high, close[i])
        if high >= entry_fill_price + 2 * risk:
            stop = max(stop, entry_fill_price)
        if high >= entry_fill_price + 4 * risk and np.isfinite(atr[i]):
            stop = max(stop, high - 3 * atr[i])
    if close[now] < stop:
        return ExitDecision(True, "profit_lock", float(stop))
    return _with_max_hold(ExitDecision(False, "hold", float(stop)), now - fill, max_hold)


def hold_n(
    n: int,
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    fill, now = _positions(frame, fill_session, t)
    held = now - fill
    if held >= n:
        return ExitDecision(True, f"hold_{n}", None)
    return _with_max_hold(ExitDecision(False, "hold", None), held, max_hold)


RULES: dict[str, ExitRule] = {
    "chandelier_3": partial(chandelier, 3),
    "chandelier_4": partial(chandelier, 4),
    "ma50_break": ma50_break,
    "profit_lock": profit_lock,
    "hold_5": partial(hold_n, 5),
    "hold_252": partial(hold_n, 252),
}


def first_exit(
    rule: str | ExitRule,
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
) -> FirstExit | None:
    """Walk forward from fill_session calling the same rule function; first exit wins."""
    function = RULES[rule] if isinstance(rule, str) else rule
    sessions = pd.to_datetime(frame["session_date_ny"])
    start = locate_session(frame, fill_session)
    for position in range(start, len(frame)):
        t = sessions.iloc[position]
        decision = function(entry_fill_price, signal_session, fill_session, frame, t)
        if decision.exit:
            return FirstExit(t, decision.reason, decision.stop_level)
    return None


def mfe(entry_fill_price: float, highest_close: float) -> float:
    return highest_close / entry_fill_price - 1.0


def giveback(mfe_value: float, realized_return: float) -> float | None:
    """(MFE - realized) / MFE; undefined (None) when MFE <= 0."""
    if not mfe_value > 0:
        return None
    return (mfe_value - realized_return) / mfe_value
