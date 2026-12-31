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
    # A decision at t fills at the t+1 open: exit and entry fills end up max_hold sessions apart.
    if held >= max_hold - 1:
        return ExitDecision(True, MAX_HOLD_REASON, decision.stop_level)
    return decision


INPUT_UNAVAILABLE = "input_unavailable"
RULE_UNAVAILABLE = "rule_unavailable"


def _valid(*arrays: np.ndarray) -> np.ndarray:
    return np.isfinite(np.vstack(arrays)).all(axis=0)


def _unavailable(level: float | None, held: int, max_hold: int) -> ExitDecision:
    """Missing/invalid row today: no exit, previous stop kept; the max_hold cap still applies."""
    return _with_max_hold(ExitDecision(False, INPUT_UNAVAILABLE, level), held, max_hold)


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
    """Stop = highest valid close since fill - k * atr20(t), judged on the close of t.

    Missing or quality-invalid closes are skipped (never filled) and do not enter the highest
    close; a valid close counts even when atr20 is unavailable that day, and on such a day t
    the rule returns ``input_unavailable`` (no exit) carrying the
    stop of the latest valid session. Later valid sessions are judged normally.
    """
    fill, now = _positions(frame, fill_session, t)
    close, atr = _series(frame, "close"), _series(frame, "atr20")
    ok = _valid(close, atr)
    held = now - fill
    closes = np.flatnonzero(np.isfinite(close[fill : now + 1])) + fill
    usable = np.flatnonzero(ok[fill : now + 1]) + fill
    if len(usable) == 0 or usable[-1] != now:
        level = None
        if len(usable):
            level = float(np.max(close[closes]) - k * atr[usable[-1]])
        return _unavailable(level, held, max_hold)
    stop = float(np.max(close[closes]) - k * atr[now])
    if close[now] < stop:
        return ExitDecision(True, f"chandelier_{k:g}", stop)
    return _with_max_hold(ExitDecision(False, "hold", stop), held, max_hold)


def ma50_break(
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    """Exit when t and the calendar-previous session (both since fill) closed below ma50.

    The frame must hold one row per exchange session. Both rows must be valid: a missing or
    quality-invalid row breaks the streak. On a missing day t the result is ``input_unavailable``.
    """
    fill, now = _positions(frame, fill_session, t)
    close, ma50 = _series(frame, "close"), _series(frame, "ma50")
    ok = _valid(close, ma50)
    held = now - fill
    if not ok[now]:
        return _unavailable(None, held, max_hold)
    previous = now - 1
    if previous >= fill and ok[previous] and (close[[previous, now]] < ma50[[previous, now]]).all():
        return ExitDecision(True, "ma50_break", None)
    return _with_max_hold(ExitDecision(False, "hold", None), held, max_hold)


def profit_lock(
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
    t,
    *,
    max_hold: int = MAX_HOLD_SESSIONS,
) -> ExitDecision:
    """Initial stop entry - R, breakeven at +2R, 3 * atr trail from +4R; R = 2 * atr20(signal).

    If the signal session row is unavailable (or R <= 0) the rule cannot be evaluated for the
    trade and returns ``rule_unavailable`` (no exit; callers must not trade it). Otherwise the
    stop only advances on valid sessions; on a missing day t the result is
    ``input_unavailable`` carrying the stop reached at the latest valid session.
    """
    fill, now = _positions(frame, fill_session, t)
    close, atr = _series(frame, "close"), _series(frame, "atr20")
    risk = 2.0 * atr[locate_session(frame, signal_session)]
    if not np.isfinite(risk) or risk <= 0:
        return ExitDecision(False, RULE_UNAVAILABLE, None)
    ok = _valid(close, atr)
    stop, high, seen = entry_fill_price - risk, -np.inf, False
    for i in range(fill, now + 1):
        if np.isfinite(close[i]):
            high = max(high, close[i])
        if not ok[i]:
            continue
        seen = True
        if high >= entry_fill_price + 2 * risk:
            stop = max(stop, entry_fill_price)
        if high >= entry_fill_price + 4 * risk:
            stop = max(stop, high - 3 * atr[i])
    held = now - fill
    if not ok[now]:
        return _unavailable(float(stop) if seen else None, held, max_hold)
    if close[now] < stop:
        return ExitDecision(True, "profit_lock", float(stop))
    return _with_max_hold(ExitDecision(False, "hold", float(stop)), held, max_hold)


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
    if held >= n - 1:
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


def scan_exit(
    rule: str | ExitRule,
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
) -> tuple[FirstExit | None, int]:
    """Walk forward from fill_session calling the same rule function; first exit wins.

    Returns (first exit, number of input_unavailable days seen up to and including it). A
    ``rule_unavailable`` decision ends the walk as FirstExit(reason="rule_unavailable"): the
    rule cannot be applied to this trade at all.
    """
    function = RULES[rule] if isinstance(rule, str) else rule
    sessions = pd.to_datetime(frame["session_date_ny"])
    start = locate_session(frame, fill_session)
    missing = 0
    for position in range(start, len(frame)):
        t = sessions.iloc[position]
        decision = function(entry_fill_price, signal_session, fill_session, frame, t)
        if decision.reason == INPUT_UNAVAILABLE:
            missing += 1
        if decision.exit or decision.reason == RULE_UNAVAILABLE:
            return FirstExit(t, decision.reason, decision.stop_level), missing
    return None, missing


def first_exit(
    rule: str | ExitRule,
    entry_fill_price: float,
    signal_session,
    fill_session,
    frame: pd.DataFrame,
) -> FirstExit | None:
    return scan_exit(rule, entry_fill_price, signal_session, fill_session, frame)[0]


def mfe(entry_fill_price: float, highest_close: float) -> float:
    return highest_close / entry_fill_price - 1.0


def giveback(mfe_value: float, realized_return: float) -> float | None:
    """(MFE - realized) / MFE; undefined (None) when MFE <= 0."""
    if not mfe_value > 0:
        return None
    return (mfe_value - realized_return) / mfe_value
