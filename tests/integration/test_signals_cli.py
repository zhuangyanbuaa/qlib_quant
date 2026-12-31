import json
from datetime import date

import pandas as pd
import pytest
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, SESSIONS, closes
from typer.testing import CliRunner

from quant_system.backtest.signal_report import r_stats, sample_sessions
from quant_system.backtest.workflow import load_feature_history
from quant_system.cli import app
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import (
    BacktestCoreConfig,
    BacktestCoreMemberConfig,
    load_backtest_core_config,
)

ALL = ("AAA", "SOXX", "QQQ", "SPY", "^VIX")
SNAPSHOT = "fixture-snapshot"


def fixture_bars():
    return tuple(
        ProviderBar(
            symbol=symbol, session_date=session.date(), open=float(c), high=float(c) + 0.3,
            low=float(c) - 0.3, close=float(c), volume=1_000_000, adjusted=True,
        )
        for symbol in ALL
        for session, c in zip(SESSIONS, closes(symbol), strict=True)
    )  # fmt: skip


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=fixture_bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)
    manifest = tmp_path / "research" / "price_snapshots" / SNAPSHOT / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"end": "2026-06-30"}))
    core = BacktestCoreConfig(
        version="t", universe_type="RESEARCH_BACKTEST_BASKET", description="fixture",
        symbols=(BacktestCoreMemberConfig(
            symbol="AAA", sector="semiconductors", basket="A", selection_note="fixture"),),
    )  # fmt: skip

    def fixture_features(**kwargs):  # the snapshot reader is replaced by the fixture Parquet
        kwargs.pop("snapshot_run_id"), kwargs.pop("critical_gap_policy")
        return load_feature_history(**kwargs)

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("quant_system.cli.load_feature_history", fixture_features)
    monkeypatch.setattr("quant_system.cli.load_backtest_core_config", lambda **_: core)
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


def invoke(*extra):
    args = ["backtest", "signals", "--basket", "A", "--snapshot", SNAPSHOT,
            "--start", "2025-06-02", "--end", "2026-06-30", *extra]  # fmt: skip
    return CliRunner().invoke(app, args)


def report_of(result):
    assert result.exit_code == 0, result.output
    out = json.loads(result.stdout[result.stdout.index("{") :])
    return json.loads((tmp_path_of(out) / "report.json").read_text()), tmp_path_of(out)


def tmp_path_of(out):
    from pathlib import Path

    return Path(out["report"])


def test_signals_cli_writes_json_and_markdown_reports(cli_env):
    report, out_dir = report_of(invoke("--strategy", "trend_pullback", "--exits", "common"))
    assert (out_dir / "report.md").read_text().startswith("# trend_pullback / common")
    assert out_dir.parent == cli_env / "reports" / "signals"
    assert report["snapshot_run_id"] == SNAPSHOT and report["signals"] >= 1
    assert {"r", "r_floor", "by_sector", "by_trigger", "exit_reason_share", "forward_return_mean",
            "signals_per_year", "signal_day_share", "top_5_months", "bottom_5_months",
            "year_2022", "month_2026_11", "replay_consistency", "chased", "gap_skip",
            "entry_invalid"} <= set(report)  # fmt: skip
    assert {"mean", "median", "winsorized_mean"} <= set(report["r"])
    assert "semiconductors" in report["by_sector"]


def test_common_mode_uses_one_execution_parameter_set_for_both_strategies(cli_env):
    tp, _ = report_of(invoke("--strategy", "trend_pullback", "--exits", "common"))
    btd, _ = report_of(invoke("--strategy", "buy_the_dip", "--exits", "common"))
    from quant_system.backtest.signal_outcomes import load_common_execution

    ex = load_common_execution()
    assert tp["execution"] == btd["execution"]
    assert tp["execution"]["slippage_bps"] == ex.slippage_bps == 10
    assert tp["execution"]["max_gap_down"] == ex.maximum_gap_down
    assert tp["execution"]["r_definition"] == "2.0 x atr20"
    assert btd["signals"] >= 0  # empty reports must still render


def test_buy_the_dip_native_is_rejected(cli_env):
    result = invoke("--strategy", "buy_the_dip", "--exits", "native")
    assert result.exit_code != 0


def test_trend_pullback_native_and_core_config_is_real(cli_env):
    report, _ = report_of(invoke("--strategy", "trend_pullback", "--exits", "native"))
    assert report["execution"]["r_definition"] == "entry - S"
    assert isinstance(load_backtest_core_config().symbols, tuple)


def test_assistant_rules_force_native_exits(cli_env):
    report, _ = report_of(invoke("--strategy", "trend_pullback", "--assistant-rules"))
    assert report["exits"] == "native" and report["execution"]["r_definition"] == "entry - S"
    assert report["trail_ratchet"] is True and report["suppress_open"] is False
    assert invoke("--strategy", "buy_the_dip", "--assistant-rules").exit_code != 0


def test_r_stats_and_sampling():
    s = pd.Series([1.0] * 98 + [1000.0, -1000.0])
    stats = r_stats(s)
    assert stats["median"] == 1.0 and stats["mean"] == pytest.approx(0.98)
    assert stats["winsorized_mean"] == pytest.approx(1.0, abs=0.2)  # outliers clipped to ~1
    picked = sample_sessions(date(2020, 1, 2), date(2026, 6, 30), 20, 400)
    again = sample_sessions(date(2020, 1, 2), date(2026, 6, 30), 20, 400)
    assert len(picked) == 20 and picked == again
    assert picked[0] >= date(2021, 8, 1)
    hot = (date(2024, 3, 4), date(2024, 3, 5), date(2025, 1, 6))
    mixed = sample_sessions(date(2020, 1, 2), date(2026, 6, 30), 20, 400, hot)
    assert len(mixed) == 20 and set(hot) <= set(mixed)
