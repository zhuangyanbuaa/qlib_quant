import json
from datetime import UTC, date, datetime

import numpy as np
import pandas as pd
from test_price_update_service import FakeProvider, service

from quant_system.backtest.workflow import load_feature_history
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.levels import compute_levels_series
from quant_system.features.structure import add_structure_features, pivot_columns
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.storage.parquet import ParquetRepository

NOW = datetime(2026, 6, 30, 22, tzinfo=UTC)
ALL = ("AAA", "QQQ", "SPY", "^VIX")


def bars():
    sessions = NyseSessionClock().calendar.sessions_in_range(date(2026, 1, 2), date(2026, 6, 30))
    rng = np.random.default_rng(3)
    out = []
    for symbol in ALL:
        close = 100 + np.cumsum(rng.normal(0, 1.2, len(sessions)))
        for session, c in zip(sessions, close, strict=True):
            out.append(ProviderBar(
                symbol=symbol, session_date=session.date(), open=float(c), high=float(c) + 1.0,
                low=float(c) - 1.0, close=float(c), volume=1_000_000, adjusted=True,
            ))  # fmt: skip
    return tuple(out)


def test_fixture_to_levels_json(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)  # fixture -> Parquet -> DuckDB views
    features = load_feature_history(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("AAA",), benchmark_symbol="QQQ", start=date(2026, 3, 2), end=date(2026, 6, 30),
    )  # fmt: skip
    features = add_structure_features(features)
    features = features.join(pivot_columns(features))
    sessions = pd.to_datetime(features.loc[features["symbol"] == "AAA", "session_date_ny"])
    table = compute_levels_series(features, "AAA", sessions.iloc[-5:])
    assert not table.empty and (table["gaps_in_window"] >= 0).all()
    path = tmp_path / "levels.json"
    path.write_text(table.to_json(orient="records", date_format="iso"))
    rows = json.loads(path.read_text())
    assert len(rows) == len(table) and {"lower", "upper", "grade", "sources"} <= set(rows[0])
