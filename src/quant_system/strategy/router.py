"""Entry router (Phase 6): which strategy may open a NEW signal for a symbol on a day.

Pure and stateless. Already-open signals run to their own exit rules; the router never
closes, resizes or re-labels them.
"""

from __future__ import annotations

import pandas as pd

from quant_system.domain.enums import MarketRegime

PANIC = "panic_reentry"
DIP = "buy_the_dip"
NONE = "none"
PANIC_WINDOW = ("ALERT", "ARMED")  # signal-layer states that count as a panic window


def route_new_entry(signal_state: str | None, regime: str | None) -> str:
    """Panic window of the signal ETF wins, then GREEN/YELLOW -> buy-the-dip, else none.

    Unknown (None / NA) inputs fall through to the conservative branch.
    """
    if signal_state in PANIC_WINDOW:
        return PANIC
    if regime in (MarketRegime.GREEN, MarketRegime.YELLOW):
        return DIP
    return NONE


def route_series(signal_state: pd.Series, regime: pd.Series) -> pd.Series:
    """Row-wise `route_new_entry` for aligned series (e.g. one symbol, indexed by session)."""
    return pd.Series(
        [route_new_entry(s, r) for s, r in zip(signal_state, regime, strict=True)],
        index=signal_state.index,
        dtype="string",
    )
