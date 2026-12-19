from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from quant_system.universe.config import load_rotation_config

D1 = ("SOXX", "XLK", "VOX", "XLY", "XLP", "XLV", "XLF", "XLI", "XLE", "XLU", "XLB", "VNQ")


def test_rotation_config_pins_d1_and_frozen_parameters() -> None:
    config = load_rotation_config()
    assert config.sector_etfs == D1
    assert config.breadth_members == D1[1:]
    assert config.benchmark == "SPY"
    assert config.return_windows == (63, 126)
    assert (config.rank_change_lookback, config.breadth_ma_window, config.credit_ma_window) == (
        20,
        50,
        50,
    )


def test_prices_yaml_covers_rotation_symbols() -> None:
    root = Path(__file__).resolve().parents[2]
    prices = yaml.safe_load((root / "configs/sources/prices.yaml").read_text())
    assert {"SOXX", "VOX", "VNQ"} <= set(prices["default_symbols"])
    assert str(prices["bootstrap_start"]) == "2021-01-01"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c.update(sector_etfs=D1[:-1]),
        lambda c: c.update(breadth_members=list(D1[1:-1])),
        lambda c: c.update(breadth_members=[*D1[2:], "QQQ"]),
        lambda c: c.update(extra=1),
    ],
)
def test_rotation_config_rejects_bad_membership(tmp_path, mutate) -> None:
    root = Path(__file__).resolve().parents[2]
    raw = yaml.safe_load((root / "configs/strategy/rotation.yaml").read_text())
    mutate(raw)
    path = tmp_path / "rotation.yaml"
    path.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValidationError):
        load_rotation_config(path)
