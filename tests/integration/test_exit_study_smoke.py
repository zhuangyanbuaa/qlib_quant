import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd

from quant_system.backtest.exit_study import (
    DEV_DATA_END,
    StudyParams,
    _calendar,
    run_exit_study,
    write_report,
)
from quant_system.domain.models import DailyPrice
from quant_system.features.technical import build_technical_features
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

SYMBOLS = ("SPY", "QQQ", "IBM")
SESSIONS = _calendar(date(2018, 6, 1), date(2021, 2, 26))
CUTOFF = datetime(2030, 1, 1, tzinfo=UTC)
POPULATIONS = {
    "etfs": ("SPY", "QQQ"),
    "basket_b": ("IBM",),
    "basket_a": (),
    "semiconductors": (),
}


def closes(index: int) -> np.ndarray:
    t = np.arange(len(SESSIONS))
    return 100 * (1 + (0.0006 + 0.0002 * index) * t) + (6 + 2 * index) * np.sin(t / (9 + 3 * index))


def write_fixture(root) -> ParquetRepository:
    repository = ParquetRepository(root)
    for index, symbol in enumerate(SYMBOLS):
        rows = []
        for session, close in zip(SESSIONS, closes(index), strict=True):
            bar_time = datetime.combine(session.date(), datetime.min.time(), tzinfo=UTC).replace(
                hour=21
            )
            rows.append(DailyPrice(
                symbol=symbol, timestamp_utc=bar_time, session_date_ny=session.date(),
                open=float(close) - 0.2, high=float(close) + 0.5, low=float(close) - 0.6,
                close=float(close), volume=1_000_000, adjusted=True, source="fixture",
                source_version="exit-study-smoke-1",
                fetched_at_utc=bar_time + timedelta(hours=1),
                available_at_utc=bar_time + timedelta(minutes=30), ingestion_run_id=uuid4(),
            ))  # fmt: skip
        run_id = uuid4()
        repository.write_daily_prices(
            [row.model_copy(update={"ingestion_run_id": run_id}) for row in rows], run_id=run_id
        )
    return repository


def read_prices(root, repository: ParquetRepository) -> pd.DataFrame:
    with DuckDBAnalytics(root / "db" / "analytics.duckdb", repository.daily_prices_root) as db:
        db.refresh_views()
        return db.query_price_history(
            SYMBOLS,
            start_date=SESSIONS[0].date(),
            end_date=SESSIONS[-1].date(),
            cutoff_utc=CUTOFF,
        )


def test_fixture_bars_to_exit_study_json(tmp_path) -> None:
    repository = write_fixture(tmp_path)
    prices = read_prices(tmp_path, repository)
    assert set(prices["symbol"]) == set(SYMBOLS)

    features = build_technical_features(prices, benchmark_symbol="SPY")
    params = StudyParams(
        cooldown_sessions=5,
        max_hold=252,
        slippage=0.0005,
        commission=0.0002,
        entry_start=date(2019, 1, 1),
    )
    report, trades = run_exit_study(features, POPULATIONS, params, "smoke-snapshot")
    write_report(report, trades, tmp_path / "reports" / "exit_study" / "smoke")

    out = tmp_path / "reports" / "exit_study" / "smoke"
    loaded = json.loads((out / "report.json").read_text())
    rows = json.loads((out / "trades.json").read_text())
    assert (out / "report.md").read_text().startswith("# R1.2 exit study (dev)")
    assert loaded["meta"]["multiple_comparisons"] == 8
    assert loaded["meta"]["snapshot_run_id"] == "smoke-snapshot"
    assert loaded["trade_count"] == len(rows) > 0
    assert {r["symbol"] for r in rows} <= set(SYMBOLS)
    assert max(r["exit_fill_session"] for r in rows) <= DEV_DATA_END.isoformat()
    assert min(r["fill_session"] for r in rows) >= "2018-06-01"
    for row in rows:
        assert row["signal_session"] < row["fill_session"] <= row["exit_fill_session"]
        assert row["earliest_order_session"] <= row["fill_session"]
        assert row["snapshot_run_id"] == "smoke-snapshot"
    forced = [r for r in rows if r["forced_dev_end"]]
    assert all(r["exit_fill_session"] == DEV_DATA_END.isoformat() for r in forced)
    for population in ("etfs", "basket_b"):
        for rule in ("chandelier_3", "chandelier_4", "ma50_break", "profit_lock"):
            cell = loaded["evaluation"][population][rule]
            assert isinstance(cell["passed"], bool) and set(cell["checks"]) == {
                "max_dd_ratio", "cagr_gap_pp", "mar_vs_control",
            }  # fmt: skip
    assert loaded["selection"]["chosen"] is None or loaded["selection"]["chosen"] in (
        loaded["selection"]["passers"]
    )
    assert len(loaded["bootstrap"]) == 8 and loaded["metrics"]
