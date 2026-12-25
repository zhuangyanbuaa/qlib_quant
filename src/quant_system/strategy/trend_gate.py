"""R2.1 raw gate conditions and state machine (no entry permission).

Each function returns one row per session of ``symbol``: the separate terms (nullable boolean),
``inputs_available`` and ``raw_state`` (UP / DOWN / UNCLEAR). When any input is missing at t,
every term and the state at t are missing, never False.
"""

from __future__ import annotations

import pandas as pd

VARIANTS = ("G1", "G2")
VIX_WINDOW = 5
VIX_STRESS_DAYS = 3
BREADTH_MIN = 0.5
CONFIRM_SESSIONS = 5


def raw_market_gate(
    symbol: pd.DataFrame,
    breadth: pd.Series,
    *,
    variant: str = "G1",
    risk: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """``symbol``: SPY features by session; ``breadth``: indexed by session."""
    frame = symbol.set_index("session_date_ny")[["close", "ma200", "ma200_slope20"]]
    frame = frame.assign(breadth=breadth.reindex(frame.index))
    terms = {**_trend_terms(frame), "breadth_ge50": frame["breadth"] >= BREADTH_MIN}
    up = terms["close_gt_ma200"] & terms["slope_gt0"] & terms["breadth_ge50"]
    down = terms["close_lt_ma200"] & terms["slope_lt0"] & ~terms["breadth_ge50"]
    return _finish(frame, terms, up, down, variant, risk)


def raw_semis_gate(
    symbol: pd.DataFrame, *, variant: str = "G1", risk: pd.DataFrame | None = None
) -> pd.DataFrame:
    """``symbol``: SOXX features by session."""
    frame = symbol.set_index("session_date_ny")[["close", "ma50", "ma200", "ma200_slope20"]]
    terms = {
        **_trend_terms(frame),
        "close_gt_ma50": frame["close"] > frame["ma50"],
        "close_lt_ma50": frame["close"] < frame["ma50"],
    }
    up = terms["close_gt_ma200"] & terms["slope_gt0"] & terms["close_gt_ma50"]
    down = terms["close_lt_ma200"] & terms["slope_lt0"] & terms["close_lt_ma50"]
    return _finish(frame, terms, up, down, variant, risk)


def gate_states(raw: pd.DataFrame) -> pd.DataFrame:
    """State per session from a raw gate frame; missing before the first available session.

    A change needs the same other raw state on ``CONFIRM_SESSIONS`` consecutive available
    sessions. An unavailable session keeps the state and restarts the count.
    """
    state = target = None
    count = 0
    states = []
    for raw_state, available in zip(raw["raw_state"], raw["inputs_available"], strict=True):
        if not available:
            target, count = None, 0
        elif state is None:
            state = "UNCLEAR"
        elif raw_state == state:
            target, count = None, 0
        else:
            count = count + 1 if raw_state == target else 1
            target = raw_state
            if count >= CONFIRM_SESSIONS:
                state, target, count = target, None, 0
        states.append(state)
    out = raw[["session_date_ny", "inputs_available"]].copy()
    out.insert(1, "state", pd.array(states, dtype="string"))
    return out


def _trend_terms(frame: pd.DataFrame) -> dict[str, pd.Series]:
    return {
        "close_gt_ma200": frame["close"] > frame["ma200"],
        "close_lt_ma200": frame["close"] < frame["ma200"],
        "slope_gt0": frame["ma200_slope20"] > 0,
        "slope_lt0": frame["ma200_slope20"] < 0,
    }


def _finish(frame, terms, up, down, variant, risk) -> pd.DataFrame:
    if variant not in VARIANTS:
        raise ValueError(f"unknown gate variant: {variant}")
    available = frame.notna().all(axis=1)
    if variant == "G2":
        if risk is None:
            raise ValueError("G2 requires risk appetite features")
        by_session = risk.set_index("session_date_ny")
        # A missing vix_term inside the window counts as "not above 1".
        above = by_session["vix_term"].gt(1).astype(float)
        stress = above.rolling(VIX_WINDOW, min_periods=1).sum() >= VIX_STRESS_DAYS
        by_session = by_session.reindex(frame.index)
        inputs = by_session[["vix_term", "credit_ratio", "credit_ratio_ma50"]]
        available &= inputs.notna().all(axis=1)
        ratio, average = inputs["credit_ratio"], inputs["credit_ratio_ma50"]
        terms = {
            **terms,
            "credit_gt_ma50": ratio > average,
            "credit_lt_ma50": ratio < average,
            "vix_stress": stress.reindex(frame.index, fill_value=False),
        }
        price_unclear = ~up & ~down
        up = up & terms["credit_gt_ma50"]
        down = down | (price_unclear & terms["vix_stress"] & terms["credit_lt_ma50"])
    state = pd.Series("UNCLEAR", index=frame.index, dtype="string")
    state[up] = "UP"
    state[down] = "DOWN"
    out = pd.DataFrame(
        {name: term.astype("boolean").where(available) for name, term in terms.items()}
    )
    out["inputs_available"] = available
    out["raw_state"] = state.where(available)
    return out.reset_index()
