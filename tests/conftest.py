"""Tests that do not name a risk tier must not follow the live configs/portfolio/risk_tiers.yaml."""

import pytest

from quant_system.decision import portfolio_risk, pretrade, tier_forward, trend_scan
from quant_system.strategy.config import load_risk_tiers


# session scope: module fixtures scan too
@pytest.fixture(autouse=True, scope="session")
def no_live_tier():
    off = load_risk_tiers().model_copy(update={"active_tier": None})
    with pytest.MonkeyPatch.context() as patch:
        for module in (trend_scan, portfolio_risk, pretrade, tier_forward):
            patch.setattr(module, "load_risk_tiers", lambda: off)
        yield
