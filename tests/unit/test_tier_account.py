"""Risk tiers: account simulation, config, and the allow_red switch."""

import numpy as np
import pandas as pd
import pytest
from pydantic import ValidationError
from test_trend_pullback import CORE, PATH, SECTOR_MAP, SESSIONS, day, world

from quant_system.backtest.tier_account import (
    BASE_SWITCH_COST,
    session_cash_rate,
    simulate,
)
from quant_system.decision.trend_scan import rule_version
from quant_system.strategy.config import (
    RiskTiersConfig,
    load_loose_trend_pullback_config,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)
from quant_system.strategy.daily_loop import run

TIERS = load_risk_tiers().tiers
DAYS = SESSIONS[:80]
STOCKS = tuple(f"S{k}" for k in range(12))
COMMISSION = 0.0002
NONE = pd.DataFrame(columns=["symbol", "entry_session"])


def prices(seed=1, *, flat=False):
    rng = np.random.default_rng(seed)
    symbols = ("SPY", "QQQ", *STOCKS)
    shape = (len(DAYS), len(symbols))
    closes = np.full(shape, 100.0)
    if not flat:
        closes *= np.exp(np.cumsum(rng.normal(0, 0.02, shape), axis=0))
    opens = closes if flat else closes * np.exp(rng.normal(0, 0.005, shape))
    return (
        pd.DataFrame(opens, index=DAYS, columns=symbols),
        pd.DataFrame(closes, index=DAYS, columns=symbols),
    )


def entries(opens, symbols, entry, exit_=None, *, stop=0.95):
    return pd.DataFrame([
        {
            "symbol": s, "entry_session": DAYS[entry], "entry_price": opens[s].iloc[entry],
            "S": opens[s].iloc[entry] * stop,
            "exit_session": None if exit_ is None else DAYS[exit_],
            "exit_price": None if exit_ is None else opens[s].iloc[exit_],
        }
        for s in symbols
    ])  # fmt: skip


def sim(tier, opens, closes, strict=NONE, loose=NONE, rate=0.0001, seed=0):
    return simulate(
        tier, opens, closes, pd.Series(rate, index=closes.index), strict, loose,
        max_position=0.15, commission=COMMISSION, seed=seed,
    )  # fmt: skip


@pytest.mark.parametrize("name", ["low", "mid", "high"])
def test_without_entries_the_account_is_the_base_day_by_day(name):
    opens, closes = prices()
    tier = getattr(TIERS, name)
    daily, fills = sim(tier, opens, closes)
    w = {"SPY": tier.base.SPY, "QQQ": tier.base.QQQ}
    cash = 1 - sum(w.values())
    nav, want = 1.0, []
    for i in range(len(DAYS)):
        if i:
            night = sum(v * (opens[s].iloc[i] / closes[s].iloc[i - 1] - 1) for s, v in w.items())
            nav *= 1 + night + cash * 0.0001
        nav *= 1 + sum(v * (closes[s].iloc[i] / opens[s].iloc[i] - 1) for s, v in w.items())
        want.append(nav)
    assert fills.empty
    np.testing.assert_allclose(daily["nav"], want)


def test_money_is_conserved_and_only_costs_are_lost():
    opens, closes = prices(flat=True)
    strict = entries(opens, STOCKS[:2], 5, 20)
    loose = entries(opens, STOCKS[3:5], 8)  # never sold
    daily, fills = sim(TIERS.high, opens, closes, strict, loose, rate=0.0)
    sold = fills.loc[fills["gate"] == "strict", "value"].sum()
    bought = fills["value"].sum()
    lost = bought * (COMMISSION + BASE_SWITCH_COST) + sold * (
        1 - (1 - COMMISSION) * (1 - BASE_SWITCH_COST)
    )
    assert list(fills["gate"]) == ["strict", "strict", "loose", "loose"]
    assert daily["nav"].iloc[-1] == pytest.approx(1 - lost, abs=1e-12)


@pytest.mark.parametrize("stop", [0.99, 0.8])  # the value cap binds, then the name count
@pytest.mark.parametrize("name", ["low", "mid", "high"])
def test_caps_hold_at_every_purchase(name, stop):
    opens, closes = prices(flat=True)
    tier = getattr(TIERS, name)
    loose = pd.concat([entries(opens, STOCKS, k, stop=stop) for k in (3, 10)])
    strict = entries(opens, STOCKS, 6, stop=stop)
    _, fills = sim(tier, opens, closes, strict, loose)
    assert not fills.empty
    assert (fills["names"] <= tier.max_names).all()
    if stop == 0.8:
        assert fills["names"].max() == tier.max_names
    assert (fills["value"] <= 0.15 * fills["equity"] + 1e-12).all()
    assert (fills["sleeve"] <= tier.stock_cap * fills["equity"] + 1e-12).all()
    if name == "high":
        assert "loose" in set(fills["gate"])
        bought = fills[fills["gate"] == "loose"]
        assert (bought["loose_sleeve"] <= 0.10 * bought["equity"] + 1e-12).all()
    else:
        assert set(fills["gate"]) == {"strict"}


def test_same_day_gap_ups_stay_within_the_caps_at_cost():
    opens, closes = prices(flat=True)
    opens.iloc[5, 2:] *= 1.03
    closes.iloc[5:, 2:] *= 1.03
    strict = loose = entries(opens, STOCKS, 5, stop=0.93)
    for tables in ((strict, NONE), (NONE, loose)):
        _, fills = sim(TIERS.high, opens, closes, *tables)
        cap = TIERS.high.loose_total_cap if tables[0] is NONE else TIERS.high.stock_cap
        assert len(fills) > 1
        assert fills["value"].sum() <= cap * fills["equity"].iloc[0] + 1e-12


def test_strict_wins_when_both_rules_fire_on_one_session():
    opens, closes = prices()
    both = entries(opens, STOCKS[:1], 5)
    _, fills = sim(TIERS.high, opens, closes, both, both)
    assert list(fills["gate"]) == ["strict"]


def test_changing_future_bars_does_not_change_the_past():
    opens, closes = prices()
    cut = 40
    later_opens, later_closes = prices(2)
    opens2 = pd.concat([opens.iloc[:cut], later_opens.iloc[cut:]])
    closes2 = pd.concat([closes.iloc[:cut], later_closes.iloc[cut:]])

    def go_(o, c):
        strict = pd.concat([entries(o, STOCKS[:4], 5, 60), entries(o, STOCKS[4:8], 50)])
        return sim(TIERS.high, o, c, strict)

    daily, fills = go_(opens, closes)
    daily2, fills2 = go_(opens2, closes2)
    pd.testing.assert_frame_equal(daily.iloc[:cut], daily2.iloc[:cut])
    past = fills["session"] < DAYS[cut]
    pd.testing.assert_frame_equal(fills[past], fills2[fills2["session"] < DAYS[cut]])
    assert not daily.iloc[cut:].equals(daily2.iloc[cut:])


def test_one_trade_matches_the_hand_computed_account():
    days = DAYS[:4]
    frame = lambda **kw: pd.DataFrame(kw, index=days)  # noqa: E731
    opens = frame(SPY=[100, 102, 103, 104], QQQ=[1, 1, 1, 1], S0=[50, 50, 56, 60])
    closes = frame(SPY=[101, 103, 105, 106], QQQ=[1, 1, 1, 1], S0=[50, 55, 58, 62])
    trade = pd.DataFrame([{
        "symbol": "S0", "entry_session": days[1], "entry_price": 50.0, "S": 40.0,
        "exit_session": days[2], "exit_price": 56.0,
    }])  # fmt: skip
    rate = session_cash_rate(pd.Series([2.52, 5.04, 7.56, 10.08], index=days), days)
    daily, _ = sim_low(opens, closes, rate, trade)

    day0 = 1 + 0.5 * (101 / 100 - 1)
    # day 1: yesterday's yield, buy 2.5% (0.5% risk over a 20% stop)
    base = day0 * (1 + 0.5 * (102 / 101 - 1) + 0.5 * 2.52 / 25200)
    size = 0.005 * day0 / 10 * 50
    base = (base - size * (1 + COMMISSION + BASE_SWITCH_COST)) * (1 + 0.5 * (103 / 102 - 1))
    day1 = base + size / 50 * 55
    # day 2: sold at the open
    base *= 1 + 0.5 * (103 / 103 - 1) + 0.5 * 5.04 / 25200
    base += size / 50 * 56 * (1 - COMMISSION) * (1 - BASE_SWITCH_COST)
    day2 = base * (1 + 0.5 * (105 / 103 - 1))
    day3 = day2 * (1 + 0.5 * (104 / 105 - 1) + 0.5 * 7.56 / 25200) * (1 + 0.5 * (106 / 104 - 1))
    np.testing.assert_allclose(daily["nav"], [day0, day1, day2, day3], rtol=1e-12)


def sim_low(opens, closes, rate, strict):
    return simulate(
        TIERS.low, opens, closes, rate, strict, NONE, max_position=0.15, commission=COMMISSION
    )


def test_future_closes_do_not_change_earlier_decisions():
    opens, closes = prices(flat=True)
    cut = 10
    later = closes.copy()
    later.iloc[cut:] *= 1.2  # only closes, from the cut day on
    strict = pd.concat([
        entries(opens, STOCKS[:1], 5, stop=0.99),
        entries(opens, STOCKS[1:2], cut, stop=0.99),  # limited by the room under the sleeve cap
    ])  # fmt: skip
    _, fills = sim(TIERS.low, opens, closes, strict)
    _, fills2 = sim(TIERS.low, opens, later, strict)
    assert list(fills["session"]) == [DAYS[5], DAYS[cut]]
    assert fills["value"].iloc[1] < 0.15 * fills["equity"].iloc[1] - 0.01
    pd.testing.assert_frame_equal(fills, fills2)


@pytest.mark.parametrize("first,last", [(2, 5), (0, 2)])
def test_tbill_must_cover_the_period(first, last):
    irx = pd.Series(4.0, index=DAYS[first : last + 1])
    with pytest.raises(ValueError, match="T-bill"):
        session_cash_rate(irx, DAYS[:6])
    assert session_cash_rate(pd.Series(4.0, index=DAYS[1:6]), DAYS[:6]).iloc[2] > 0


def test_current_rule_version_is_unchanged():
    cfg = load_ratchet_trend_pullback_config()
    assert not cfg.allow_red
    assert rule_version(cfg) == "34469b7d22a6a287b2dbc74ac01ac882b44e701655f05aa321efd6a1413ab01e"
    assert rule_version(load_loose_trend_pullback_config()) != rule_version(cfg)


def test_loose_config_changes_only_the_planned_values():
    strict = load_ratchet_trend_pullback_config().model_dump()
    loose = load_loose_trend_pullback_config().model_dump()
    assert {k: v for k, v in loose.items() if strict[k] != v} == {
        "allow_red": True,
        "breakout_volume_mult": 1.0,
        "minimum_relative_return_60": -0.05,
        "max_entry_atr": 5.0,
        "extra_etf_symbols": ("SOXX", "QQQ", "SPY", "XBI"),
    }


def test_allow_red_lifts_only_the_red_light():
    cfg = load_ratchet_trend_pullback_config()
    lifted = cfg.model_copy(update={"allow_red": True})

    def decisions(frame, config, actions=None):
        res = run(
            frame, config, start=day(0), end=day(len(PATH) - 1), symbols=("AAA",),
            sector_map=SECTOR_MAP, core=CORE, corporate_actions=actions or {},
        )  # fmt: skip
        return [e.decision for e in res.events.itertuples()]

    red = world(PATH, qqq_slope=-0.5)
    assert decisions(red, cfg) == ["regime_red"]
    assert decisions(red, lifted) == ["accepted"]
    assert decisions(red, lifted, {"AAA": [day(52)]}) == ["corporate_action"]
    gap = red.assign(critical_prices_available=red["session_date_ny"] != SESSIONS[49])
    assert decisions(gap, lifted) == ["filtered"]
    assert decisions(world(PATH, qqq_slope=-0.5, return60=0.05), lifted) == []
    # outside a red market the switch changes nothing
    pd.testing.assert_frame_equal(
        run(world(PATH), cfg, start=day(0), end=day(len(PATH) - 1), symbols=("AAA",),
            sector_map=SECTOR_MAP, core=CORE, corporate_actions={}).events,
        run(world(PATH), lifted, start=day(0), end=day(len(PATH) - 1), symbols=("AAA",),
            sector_map=SECTOR_MAP, core=CORE, corporate_actions={}).events,
    )  # fmt: skip


@pytest.mark.parametrize(
    "change",
    [
        lambda c: c.update(extra=1),
        lambda c: c.update(active_tier="max"),
        lambda c: c["tiers"]["low"].update(extra=1),
        lambda c: c["tiers"]["low"].update(stock_cap=1.5),
        lambda c: c["tiers"]["mid"].update(max_names=0),
        lambda c: c["tiers"]["low"].update(base={"SPY": 0.6, "QQQ": 0.6}),
        lambda c: c["tiers"]["mid"].update(loose_risk_per_trade=0.001, loose_total_cap=0.1),
        lambda c: c["tiers"]["high"].update(loose_total_cap=None),
        lambda c: c["tiers"]["low"].update(strict_risk_per_trade=0.5),
        lambda c: c["tiers"]["high"].update(loose_risk_per_trade=0.25),
    ],
)
def test_risk_tier_config_is_validated(change):
    payload = load_risk_tiers().model_dump() | {"active_tier": None}  # the user edits the file
    change(payload)
    with pytest.raises(ValidationError):
        RiskTiersConfig.model_validate(payload)
