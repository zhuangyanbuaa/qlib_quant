from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from quant_system.universe.rotation_leaders import (
    DEFAULT_LEADERS_PATH,
    RotationLeadersError,
    load_rotation_leaders,
)

AS_OF = date(2026, 12, 19)
SECTORS = yaml.safe_load(
    (DEFAULT_LEADERS_PATH.parents[2] / "configs/strategy/sector_signal_map.yaml").read_text()
)["sector_signal_etf"]


def entry(symbol, sector, review=AS_OF):
    return {"symbol": symbol, "sector": sector, "review_date": review.isoformat()}


def write(tmp_path: Path, sectors: dict) -> Path:
    body = {s: {"symbols": []} for s in SECTORS}
    body.update({k: {"symbols": v} for k, v in sectors.items()})
    path = tmp_path / "leaders.yaml"
    path.write_text(yaml.safe_dump({"version": "t", "sectors": body}))
    return path


def test_shipped_template_loads_with_warnings():
    result = load_rotation_leaders(AS_OF)
    assert result.entries == ()
    assert len(result.warnings) == len(SECTORS)


def test_valid_entries_and_partial_fill_warns(tmp_path):
    path = write(tmp_path, {"energy": [entry("XOM", "energy")]})
    result = load_rotation_leaders(AS_OF, path)
    assert result.symbols_for("energy") == ("XOM",)
    assert any(w.startswith("energy: 1/3") for w in result.warnings)
    with pytest.raises(AttributeError):
        result.warnings = ()


def test_unknown_sector_errors(tmp_path):
    path = write(tmp_path, {"crypto": [entry("X", "crypto")]})
    with pytest.raises(RotationLeadersError, match="unknown sector"):
        load_rotation_leaders(AS_OF, path)


def test_duplicate_symbol_errors(tmp_path):
    path = write(
        tmp_path,
        {"energy": [entry("XOM", "energy")], "utilities": [entry("xom", "utilities")]},
    )
    with pytest.raises(RotationLeadersError, match="duplicate"):
        load_rotation_leaders(AS_OF, path)


def test_sector_mismatch_errors(tmp_path):
    path = write(tmp_path, {"energy": [entry("XOM", "utilities")]})
    with pytest.raises(RotationLeadersError, match="enclosing"):
        load_rotation_leaders(AS_OF, path)


def test_limits(tmp_path):
    semis = [entry(f"S{i}", "semiconductors") for i in range(8)]
    ok = load_rotation_leaders(AS_OF, write(tmp_path, {"semiconductors": semis}))
    assert not any(w.startswith("semiconductors") for w in ok.warnings)
    over = [*semis, entry("S8", "semiconductors")]
    with pytest.raises(RotationLeadersError, match="exceeds"):
        load_rotation_leaders(AS_OF, write(tmp_path, {"semiconductors": over}))
    four = [entry(f"E{i}", "energy") for i in range(4)]
    with pytest.raises(RotationLeadersError, match="exceeds"):
        load_rotation_leaders(AS_OF, write(tmp_path, {"energy": four}))


@pytest.mark.parametrize(("age", "stale"), [(119, False), (120, True), (121, True)])
def test_review_date_boundary(tmp_path, age, stale):
    review = AS_OF - timedelta(days=age)
    path = write(tmp_path, {"energy": [entry("XOM", "energy", review)]})
    warnings = load_rotation_leaders(AS_OF, path).warnings
    assert any("XOM" in w for w in warnings) is stale
