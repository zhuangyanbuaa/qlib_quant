# ruff: noqa: E501
import json
from datetime import date

import pandas as pd
from test_panic_report_cli import SNAPSHOT, cli_env  # noqa: F401

from quant_system.backtest.panic_sensitivity import (
    GRID,
    make_variants,
    run_panic_sensitivity,
    split_periods,
)
from quant_system.backtest.workflow import load_feature_history
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.strategy.config import load_panic_reentry_config

PATH = PROJECT_ROOT / "configs/strategy/panic_reentry.yaml"


def test_variants_change_exactly_one_parameter():
    cfg = load_panic_reentry_config(PATH)
    variants, skipped = make_variants(cfg)
    assert not skipped and len(variants) == sum(len(v) for v in GRID.values())
    for v in variants:
        diff = {k for k in cfg.model_dump() if getattr(v["cfg"], k) != getattr(cfg, k)}
        assert diff <= {v["param"]} and (diff == set() if v["is_default"] else diff == {v["param"]})
    assert any(v["param"] == "rearm_cooldown" and v["value"] is None for v in variants)


def test_invalid_combination_is_skipped_and_recorded():
    cfg = load_panic_reentry_config(PATH).model_copy(update={"entry_window": 30})
    variants, skipped = make_variants(cfg, {"alert_timeout": (20, 40), "rearm_cooldown": (0,)})
    assert [v["value"] for v in variants] == [20]
    assert {(s["param"], s["value"]) for s in skipped} == {("alert_timeout", 40), ("rearm_cooldown", 0)}
    assert all(s["reason"] for s in skipped)


def test_period_boundaries_by_alert_date():
    days = ["2015-12-31", "2016-01-01", "2020-12-31", "2021-01-01"]
    t = pd.DataFrame({"alert_date": [date.fromisoformat(d) for d in days]})
    parts = split_periods(t)
    assert [len(p) for p in parts.values()] == [1, 2, 1]


def test_smoke_two_variants(cli_env):  # noqa: F811
    features = load_feature_history(
        repository=ParquetRepository(cli_env), database_path=cli_env / "db" / "a.duckdb",
        symbols=("SOXX", "QQQ", "^VIX"), benchmark_symbol="QQQ", start=date(2025, 6, 2),
        end=date(2026, 6, 30),
    )  # fmt: skip
    report, out = run_panic_sensitivity(
        universe="etf", snapshot_run_id=SNAPSHOT, features=features,
        cfg=load_panic_reentry_config(PATH), cfg_path=PATH, symbols=("SOXX",),
        signal_map={"SOXX": "SOXX"}, data_dir=cli_env, start=date(2025, 6, 2),
        end=date(2026, 6, 30), grid={"vix_th": (25, 30), "rearm_cooldown": (None,)},
        run_id="smoke",
    )  # fmt: skip
    assert report["n_variants"] == 3 and len(report["rows"]) == 4
    assert len(report["periods"]) == 3
    assert "共 3 个变体" in (out / "report.md").read_text()
    assert json.loads((out / "report.json").read_text())["run_id"] == "smoke"
