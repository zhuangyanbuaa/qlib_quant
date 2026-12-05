import pandas as pd

from quant_system.domain.enums import MarketRegime
from quant_system.strategy.router import DIP, NONE, PANIC, route_new_entry, route_series


def test_panic_window_wins_over_regime():
    for regime in (MarketRegime.GREEN, MarketRegime.YELLOW, MarketRegime.RED):
        assert route_new_entry("ALERT", regime) == PANIC
        assert route_new_entry("ARMED", regime) == PANIC


def test_green_or_yellow_without_panic_routes_to_buy_the_dip():
    for state in ("IDLE", None):
        assert route_new_entry(state, MarketRegime.GREEN) == DIP
        assert route_new_entry(state, "YELLOW") == DIP


def test_red_or_unknown_without_panic_routes_to_none():
    assert route_new_entry("IDLE", MarketRegime.RED) == NONE
    assert route_new_entry(None, None) == NONE
    assert route_new_entry("NA", "weird") == NONE


def test_series_is_rowwise():
    state = pd.Series(["IDLE", "ARMED", "IDLE"], index=[3, 4, 5])
    regime = pd.Series(["GREEN", "RED", "RED"], index=[3, 4, 5])
    assert route_series(state, regime).tolist() == [DIP, PANIC, NONE]
