import hashlib
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from quant_system.decision.digest import resolve_digest_universe
from quant_system.decision.premarket import load_decision_universe
from quant_system.universe.config import (
    FutuWatchlistConfig,
    RotationLeadersConfig,
    WatchlistConfig,
    load_daily_digest_config,
    load_futu_watchlist_config,
    load_rotation_leaders_config,
    load_sector_signal_map,
    load_watchlist_config,
    watchlist_price_symbols,
)

FUTU = Path("configs/universe/futu_watchlist.yaml")
LEADERS = Path("configs/universe/rotation_leaders.yaml")
REMOVED = set(Path("tests/fixtures/futu_removed_2026-12-22.txt").read_text().split())
KEPT_LEVERAGE_UNDERLYINGS = {"HPE", "MXL", "NVTS"}  # D1
RETIRING_FILES = (
    "ai_watchlist",
    "ai_satellite_watchlist",
    "internet_platform_watchlist",
    "hedge_overlay",
    "space_satellite_watchlist",
    "power_energy_satellite",
    "crypto_compute_watchlist",
)
# Active member count on 2026-12-01 before the retirement; it must not change.
COUNT_BEFORE = {
    "ai_watchlist": 85,
    "ai_satellite_watchlist": 65,
    "internet_platform_watchlist": 27,
    "hedge_overlay": 43,
    "space_satellite_watchlist": 8,
    "power_energy_satellite": 3,
    "crypto_compute_watchlist": 9,
}


def payload():
    return yaml.safe_load(FUTU.read_text(encoding="utf-8"))


def test_groups_sizes_and_unique_count():
    config = load_futu_watchlist_config(FUTU)
    assert [len(g.members) for g in config.groups] == [
        19, 12, 11, 12, 21, 3, 11, 13, 20, 33, 39, 27, 4, 8,
    ]  # fmt: skip
    assert config.groups[0].key == "daily"
    others = {m.futu_code for g in config.groups[1:] for m in g.members}
    assert len(others) == 214
    assert {m.futu_code for m in config.groups[0].members} <= others


def test_source_sha256_matches_copied_asset():
    config = load_futu_watchlist_config(FUTU)
    digest = hashlib.sha256(Path(config.source_file).read_bytes()).hexdigest()
    assert digest == config.source_sha256


def test_yahoo_symbols_are_verbatim_and_futu_only_is_unmapped():
    members = load_futu_watchlist_config(FUTU).members_by_code()
    assert members["00700"].yahoo_symbol == "0700.HK"
    assert members["BRK.B"].yahoo_symbol == "BRK-B"
    assert members["US10Y"].yahoo_symbol == "^TNX"
    assert all(m.yahoo_symbol is None for m in members.values() if m.kind == "futu_only")
    # Unconfirmed mappings stay unmapped until the user confirms them.
    assert all(members[c].yahoo_symbol is None for c in ("ANT", "SPCX", "P", "SKHY", "ATEYY"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["groups"].append(p["groups"][0]),  # duplicate group key
        lambda p: p["groups"][1]["members"].append(p["groups"][1]["members"][0]),  # repeat
        lambda p: p["groups"][2]["members"].append(p["groups"][1]["members"][0]),  # repeat
        lambda p: p["groups"][0]["members"][0].update(kind="futu_only"),  # futu_only with symbol
    ],
)
def test_futu_validators_reject_bad_fixtures(mutate):
    bad = payload()
    mutate(bad)
    with pytest.raises(ValidationError):
        FutuWatchlistConfig.model_validate(bad)


def test_watchlist_price_symbols_skip_null_and_requested_symbols():
    config = load_futu_watchlist_config(FUTU)
    symbols = watchlist_price_symbols(config)
    assert "0700.HK" in symbols and "^TNX" in symbols and "BRK-B" in symbols
    assert not {"USDJPY", "BTC", "XAUUSD", "CLmain", "USDindex"} & set(symbols)
    assert not any(s.startswith("LIST") for s in symbols)
    assert None not in symbols and len(symbols) == len(set(symbols))
    assert "SPY" not in watchlist_price_symbols(config, exclude=("spy",))


def test_rotation_leaders_validate_against_sector_map_and_futu():
    leaders = load_rotation_leaders_config(LEADERS)
    assert [e.symbol for e in leaders.leaders["semiconductors"]] == (
        ["NVDA", "AMD", "AVGO", "TSM", "MU", "ASML", "LRCX", "MRVL"]
    )
    assert len(leaders.symbols) == 8 + 3 * 11
    assert all(e.review_date == date(2026, 12, 22) for v in leaders.leaders.values() for e in v)


def rotation_payload():
    return yaml.safe_load(LEADERS.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["leaders"]["semiconductors"].pop(),
        lambda p: p["leaders"]["technology"].pop(),
        lambda p: p["leaders"]["technology"].__setitem__(0, p["leaders"]["technology"][1]),
    ],
)
def test_rotation_leaders_size_validators(mutate):
    bad = rotation_payload()
    mutate(bad)
    with pytest.raises(ValidationError):
        RotationLeadersConfig.model_validate(bad)


def test_rotation_leaders_reject_unknown_sector_and_unmapped_symbol():
    futu = load_futu_watchlist_config(FUTU)
    sector_map = load_sector_signal_map()
    bad = rotation_payload()
    bad["leaders"]["not_a_sector"] = bad["leaders"].pop("technology")
    with pytest.raises(ValueError, match="sector_signal_map"):
        RotationLeadersConfig.model_validate(bad).validate_against(sector_map, futu)
    bad = rotation_payload()
    bad["leaders"]["technology"][0]["symbol"] = "SPCX"  # in the Futu list, but unmapped
    with pytest.raises(ValueError, match="Yahoo"):
        RotationLeadersConfig.model_validate(bad).validate_against(sector_map, futu)


@pytest.mark.parametrize(("age", "stale"), [(119, False), (120, True), (121, True)])
def test_rotation_leader_review_age_boundary(age, stale):
    config = load_rotation_leaders_config(LEADERS)
    warnings = config.stale_reviews(date(2026, 12, 22) + timedelta(days=age))
    assert len(warnings) == (len(config.symbols) if stale else 0)
    assert any("NVDA" in w for w in warnings) is stale


def test_rotation_leaders_reject_cross_sector_repeat_and_keep_file_order():
    config = load_rotation_leaders_config(LEADERS)
    assert config.symbols_for("technology") == ("MSFT", "AAPL", "ORCL")
    assert config.symbols_for("semiconductors")[:2] == ("NVDA", "AMD")
    assert config.symbols_for("nope") == ()
    bad = rotation_payload()
    bad["leaders"]["technology"][0]["symbol"] = "NVDA"
    with pytest.raises(ValidationError, match="two sectors"):
        RotationLeadersConfig.model_validate(bad)


@pytest.mark.parametrize("name", RETIRING_FILES)
def test_retired_symbols_leave_live_lists_but_history_is_unchanged(name):
    config = load_watchlist_config(Path(f"configs/universe/{name}.yaml"))
    retired = (REMOVED - KEPT_LEVERAGE_UNDERLYINGS) & set(config.member_symbols)
    active = {m.symbol for m in config.active_members(date(2026, 12, 22))}
    assert not retired & active
    assert not REMOVED - KEPT_LEVERAGE_UNDERLYINGS & active
    assert len(config.active_members(date(2026, 12, 1))) == COUNT_BEFORE[name]
    assert {m.symbol for m in config.active_members(date(2026, 12, 21))} >= retired
    assert all(
        m.retired_reason == "futu_regroup_2026-12-22" for m in config.symbols if m.symbol in retired
    )
    if name != "power_energy_satellite":  # empty now; minimum_size cannot go below 1
        assert len(active) >= config.selection_policy.minimum_size


def test_leverage_underlyings_stay_active():
    active = set()
    for name in RETIRING_FILES:
        config = load_watchlist_config(Path(f"configs/universe/{name}.yaml"))
        active |= {m.symbol for m in config.active_members(date(2026, 12, 22))}
    assert active >= KEPT_LEVERAGE_UNDERLYINGS


def test_decision_and_digest_universes_load_on_retired_files():
    digest = load_daily_digest_config()
    assert not any("power_energy_satellite" in str(p) for p in digest.universe_paths)
    scope = resolve_digest_universe(digest, as_of=date(2026, 12, 22))
    assert not (REMOVED - KEPT_LEVERAGE_UNDERLYINGS) & set(scope.scan_symbols)
    symbols, _roles = load_decision_universe(digest.universe_paths, as_of=date(2026, 12, 22))
    assert symbols and not (REMOVED - KEPT_LEVERAGE_UNDERLYINGS) & set(symbols)


def test_retired_reason_requires_end_date():
    config = yaml.safe_load(Path("configs/universe/ai_watchlist.yaml").read_text())
    member = config["symbols"][0]
    member.pop("end_date", None)
    member["retired_reason"] = "x"
    with pytest.raises(ValidationError, match="retired_reason requires end_date"):
        WatchlistConfig.model_validate(config)
