import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.universe.config import (
    SIGNAL_BACKFILL_SYMBOLS,
    BacktestCoreConfig,
    SectorSignalMapConfig,
    backtest_core_backfill_symbols,
    load_backtest_core_config,
    load_sector_signal_map,
    resolve_signal_etf,
)


def member(symbol="AAA", sector="technology", basket="A"):
    return {"symbol": symbol, "sector": sector, "basket": basket, "selection_note": "x"}


def core(*members):
    return {
        "version": "1",
        "universe_type": "RESEARCH_BACKTEST_BASKET",
        "description": "d",
        "symbols": list(members),
    }


def test_real_configs_load_and_map_every_member_sector():
    sector_map = load_sector_signal_map()
    config = load_backtest_core_config(sector_map=sector_map)
    assert sector_map.default == "QQQ"
    assert {m.basket for m in config.symbols} == {"A", "B"}
    assert all(sector_map.signal_etf(m.sector) != "QQQ" for m in config.symbols)
    assert sector_map.signal_etf("unknown") == "QQQ"
    assert sector_map.sector_for_theme("no_such_theme") is None
    assert len(backtest_core_backfill_symbols(config)) == 15 + len(config.symbols)


@pytest.mark.parametrize(
    "payload",
    [
        core(member(basket="C")),
        core(member(), member()),
        core({**member(), "unexpected": 1}),
    ],
)
def test_bad_core_data_is_rejected(payload):
    with pytest.raises(ValidationError):
        BacktestCoreConfig.model_validate(payload)


def test_unknown_sector_and_bad_theme_map_are_rejected():
    sector_map = SectorSignalMapConfig(
        version="1", default="QQQ", sector_signal_etf={"technology": "XLK"}
    )
    with pytest.raises(ValueError, match="missing from sector_signal_map"):
        BacktestCoreConfig.model_validate(core(member(sector="nope"))).validate_sectors(sector_map)
    with pytest.raises(ValidationError):
        SectorSignalMapConfig(
            version="1", default="QQQ", sector_signal_etf={}, theme_sector={"t": "technology"}
        )


def test_show_backtest_core_cli_prints_without_download():
    result = CliRunner().invoke(app, ["data", "show-backtest-core"])
    assert result.exit_code == 0
    assert "basket B:" in result.stdout
    assert "signal=SOXX" in result.stdout
    assert "IBM" in result.stdout and "price artifact confirmed" in result.stdout
    assert "UNVERIFIED" not in result.stdout and "2022-04-11" in result.stdout
    assert "backfill symbols (" in result.stdout and "^VIX" in result.stdout


def test_signal_backfill_symbols_derive_from_sector_map():
    m = load_sector_signal_map()
    assert set(SIGNAL_BACKFILL_SYMBOLS) == {
        *m.sector_signal_etf.values(), m.default, "^VIX", "SPY", "QQQ"
    }


def test_resolve_signal_etf_priority_core_then_symbol_then_theme_then_default():
    m = SectorSignalMapConfig(
        version="1",
        default="QQQ",
        sector_signal_etf={"technology": "XLK", "energy": "XLE", "financials": "XLF"},
        theme_sector={"t_theme": "financials"},
        symbol_sector={"AAA": "energy", "BBB": "energy"},
    )
    c = BacktestCoreConfig.model_validate(core(member("AAA", "technology")))
    assert resolve_signal_etf("AAA", "t_theme", sector_map=m, core=c) == "XLK"  # core wins
    assert resolve_signal_etf("BBB", "t_theme", sector_map=m, core=c) == "XLE"  # symbol_sector
    assert resolve_signal_etf("CCC", "t_theme", sector_map=m, core=c) == "XLF"  # theme
    assert resolve_signal_etf("CCC", "other", sector_map=m, core=c) == "QQQ"  # default


def test_mixed_themes_removed_and_actions_validated():
    m = load_sector_signal_map()
    for t in ("ai_platform_software", "memory_storage", "data_center_compute"):
        assert t not in m.theme_sector
    action = {"type": "spinoff", "verified": False, "note": "n"}
    bad_order = {
        **member(),
        "corporate_actions": [{"date": "2020-01-02", **action}, {"date": "2019-01-02", **action}],
    }
    with pytest.raises(ValidationError):
        BacktestCoreConfig.model_validate(core(bad_order))
    bad_action = {"date": "2020-01-02", **action, "type": "x"}
    bad_type = {**member(), "corporate_actions": [bad_action]}
    with pytest.raises(ValidationError):
        BacktestCoreConfig.model_validate(core(bad_type))
    real = load_backtest_core_config()
    assert all(a.verified for x in real.symbols for a in x.corporate_actions)
