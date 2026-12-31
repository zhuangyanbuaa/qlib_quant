import json
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
from test_price_update_service import FakeProvider, service

from quant_system.backtest.workflow import load_feature_history
from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.strategy.config import load_trend_pullback_config
from quant_system.strategy.daily_loop import run

NOW = datetime(2026, 6, 30, 22, tzinfo=UTC)
ALL = ("AAA", "QQQ", "SPY", "^VIX")
SESSIONS = NyseSessionClock().calendar.sessions_in_range(date(2025, 1, 2), date(2026, 6, 30))


def closes(symbol):
    n = len(SESSIONS)
    if symbol == "AAA":  # long uptrend, then T=260 / PL=240 / K=252 / PL2=244 structure
        pts = [(0, 100), (n - 45, 260), (n - 39, 240), (n - 33, 252), (n - 29, 244), (n - 1, 290)]
        return np.interp(np.arange(n), *zip(*pts, strict=True))
    return np.linspace(100, 105, n)


def bars():
    out = []
    for symbol in ALL:
        for session, c in zip(SESSIONS, closes(symbol), strict=True):
            out.append(ProviderBar(
                symbol=symbol, session_date=session.date(), open=float(c), high=float(c) + 0.3,
                low=float(c) - 0.3, close=float(c), volume=1_000_000, adjusted=True,
            ))  # fmt: skip
    return tuple(out)


def test_fixture_to_trend_pullback_json(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)  # fixture -> Parquet -> DuckDB views
    features = load_feature_history(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("AAA",), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=date(2026, 6, 30),
    )  # fmt: skip
    cfg = load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback.yaml")
    result = run(  # structure layer is added inside prepare_frame
        features, cfg, start=date(2025, 6, 2), end=date(2026, 6, 30), symbols=("AAA",),
        exits="native", corporate_actions={},
    )  # fmt: skip
    path = tmp_path / "signals.json"
    path.write_text(result.to_json())
    rows = json.loads(path.read_text())
    assert len(rows) >= 1 and {"signal_session", "entry_price", "S", "exit_reason"} <= set(rows[0])
    assert pd.Timestamp(rows[0]["signal_session"]) < pd.Timestamp(rows[0]["entry_session"])


def test_common_mode_and_replay_start_smoke(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)
    features = load_feature_history(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("AAA",), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=date(2026, 6, 30),
    )  # fmt: skip
    cfg = load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback.yaml")
    replay_start = date(2026, 3, 2)
    result = run(
        features, cfg, start=date(2025, 6, 2), end=date(2026, 6, 30), symbols=("AAA",),
        exits="common", replay_start=replay_start, corporate_actions={},
    )  # fmt: skip
    rows = json.loads(result.to_json())
    assert result.replay_start == replay_start
    assert len(rows) >= 1 and rows[0]["exits"] == "common" and rows[0]["r_multiple"] is not None
    assert rows[0]["exit_reason"] in {"stop", "target", "time"}
