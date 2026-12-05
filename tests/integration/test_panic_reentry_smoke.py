import json
from datetime import date

import numpy as np
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, SESSIONS

from quant_system.backtest.workflow import load_feature_history
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.strategy.config import load_panic_reentry_config
from quant_system.strategy.panic_reentry import replay_panic

ALL = ("SOXX", "QQQ", "SPY", "^VIX")


def closes(symbol):
    n = len(SESSIONS)
    if symbol == "SOXX":  # flat, VIX spike, crash to B=80, rebound, higher low, new highs
        o = 150
        pts = [(0, 100), (o, 100), (o + 20, 110), (o + 30, 95), (o + 35, 80), (o + 41, 90),
               (o + 46, 84), (o + 60, 87), (o + 61, 84.5), (o + 62, 85.6), (o + 75, 95),
               (n - 1, 112)]  # fmt: skip
        return np.interp(np.arange(n), *zip(*pts, strict=True))
    if symbol == "^VIX":
        vix = np.full(n, 15.0)
        vix[180] = 35.0
        return vix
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


def test_fixture_to_panic_reentry_json(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)  # fixture -> Parquet -> DuckDB views
    features = load_feature_history(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("SOXX", "^VIX"), benchmark_symbol="QQQ", start=date(2025, 6, 2),
        end=date(2026, 6, 30),
    )  # fmt: skip
    cfg = load_panic_reentry_config(PROJECT_ROOT / "configs/strategy/panic_reentry.yaml")
    result = replay_panic(  # structure and pivot columns are added inside replay_panic
        features, cfg, symbols=("SOXX",), signal_map={"SOXX": "SOXX"},
        start=date(2025, 6, 2), end=date(2026, 6, 30),
    )  # fmt: skip
    path = tmp_path / "panic.json"
    path.write_text(result.to_json())
    rows = json.loads(path.read_text())
    assert len(rows) == 1 and rows[0]["symbol"] == "SOXX"
    assert {"signal_session", "earliest_order_time_utc", "fill_session", "exit_signal_session",
            "exit_reason", "B_sym", "batch1_price", "r_multiple"} <= set(rows[0])  # fmt: skip
    assert rows[0]["batch1_fill_session"] is not None
    assert result.signal_episodes.iloc[0]["end_reason"] == "entry_window"
    assert cfg.rearm_cooldown == 5
    old = replay_panic(
        features, cfg.model_copy(update={"rearm_cooldown": None}), symbols=("SOXX",),
        signal_map={"SOXX": "SOXX"}, start=date(2025, 6, 2), end=date(2026, 6, 30),
    )  # fmt: skip
    assert old.to_json() == result.to_json()  # no panic after the episode ends: rule is inert here
