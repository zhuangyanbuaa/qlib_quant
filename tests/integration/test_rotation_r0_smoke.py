import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import numpy as np
import pandas as pd

from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.features.relative_strength import build_relative_strength_features
from quant_system.features.risk_appetite import build_risk_appetite_features
from quant_system.features.technical import build_technical_features
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import load_rotation_config

CONFIG = load_rotation_config()
RISK = ("^VIX", "^VIX3M", "HYG", "IEF")
ALL = (CONFIG.benchmark, *CONFIG.sector_etfs, *RISK)
SESSIONS = NyseSessionClock().calendar.sessions_in_range(date(2025, 3, 3), date(2026, 5, 29))[:300]
CUTOFF = datetime(2030, 1, 1, tzinfo=UTC)
TRUNCATED = 20


def closes(index: int, symbol: str) -> np.ndarray:
    n = len(SESSIONS)
    t = np.arange(n)
    if symbol == "^VIX":
        return 18 + 3 * np.sin(t / 9)
    if symbol == "^VIX3M":
        return 20 + 1.5 * np.sin(t / 17)
    if symbol == "HYG":
        return 80 + 0.01 * t + 0.4 * np.sin(t / 11)
    if symbol == "IEF":
        return 95 + 0.4 * np.sin(t / 13)
    # distinct drift and cycle per symbol so ranks move and have no ties
    return 100 * (1 + (0.0004 + 0.0002 * index) * t) + (index + 2) * np.sin(t / (6 + index))


def write_fixture(root, stale: tuple[str, date] | None = None) -> ParquetRepository:
    repository = ParquetRepository(root)
    for index, symbol in enumerate(ALL):
        rows = []
        for session, close in zip(SESSIONS, closes(index, symbol), strict=True):
            bar_time = datetime.combine(session.date(), datetime.min.time(), tzinfo=UTC).replace(
                hour=21
            )
            is_stale = stale == (symbol, session.date())
            rows.append(DailyPrice(
                symbol=symbol, timestamp_utc=bar_time, session_date_ny=session.date(),
                open=float(close), high=float(close) + 0.3, low=float(close) - 0.3,
                close=float(close), volume=1_000_000, adjusted=True, source="fixture",
                source_version="rotation-r0-smoke-1",
                fetched_at_utc=bar_time + timedelta(hours=1),
                available_at_utc=bar_time + timedelta(minutes=30), ingestion_run_id=uuid4(),
                is_stale=is_stale, quality_flags=("stale_price",) if is_stale else (),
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
            ALL,
            start_date=SESSIONS[0].date(),
            end_date=SESSIONS[-1].date(),
            cutoff_utc=CUTOFF,
        )


def build_features(prices: pd.DataFrame, sessions: pd.DatetimeIndex) -> pd.DataFrame:
    """One row per session and ETF, joining the three R0.3 feature modules."""
    technical = build_technical_features(prices, benchmark_symbol=CONFIG.benchmark)
    technical = technical.loc[
        technical["symbol"].isin(CONFIG.sector_etfs),
        ["session_date_ny", "symbol", "ma200_slope20", "high_close_252", "high_close_50_prior"],
    ]
    strength = build_relative_strength_features(
        prices,
        sector_symbols=CONFIG.sector_etfs,
        sessions=sessions,
        breadth_symbols=CONFIG.breadth_members,
        rank_change_lookback=CONFIG.rank_change_lookback,
    )
    risk = build_risk_appetite_features(prices, sessions=sessions)
    merged = strength.merge(technical, on=["session_date_ny", "symbol"], how="left")
    return merged.merge(risk, on="session_date_ny", how="left")


def to_json(frame: pd.DataFrame, path) -> list[dict]:
    out = frame.astype(object).where(frame.notna(), None)
    out["session_date_ny"] = frame["session_date_ny"].dt.strftime("%Y-%m-%d")
    out["absolute_filter"] = [None if pd.isna(v) else bool(v) for v in frame["absolute_filter"]]
    path.write_text(json.dumps(out.to_dict("records"), allow_nan=False))
    return json.loads(path.read_text())


def test_fixture_to_rotation_features_json(tmp_path) -> None:
    repository = write_fixture(tmp_path)
    prices = read_prices(tmp_path, repository)
    assert set(prices["symbol"]) == set(ALL) and prices["source_version"].notna().all()
    sessions = pd.DatetimeIndex(SESSIONS).tz_localize(None)

    features = build_features(prices, sessions)
    rows = to_json(features, tmp_path / "rotation_r0.json")
    last = [r for r in rows if r["session_date_ny"] == sessions[-1].strftime("%Y-%m-%d")]

    assert len(rows) == 300 * 12 and len(last) == 12
    for row in last:
        for key in (
            "return63", "return126", "composite_rank", "composite_rank_change20", "breadth",
            "ma200_slope20", "high_close_252", "high_close_50_prior", "vix_term",
            "credit_ratio", "credit_ratio_ma50",
        ):  # fmt: skip
            assert row[key] is not None, key
        assert isinstance(row["absolute_filter"], bool)
        assert 1 <= row["composite_rank"] <= 12 and -11 <= row["composite_rank_change20"] <= 11
        assert 0 <= row["breadth"] <= 1 and 0.5 < row["vix_term"] < 1.5
        assert 0.5 < row["credit_ratio"] < 1.5 and abs(row["ma200_slope20"]) < 0.5
        assert row["high_close_252"] > 0 and row["high_close_50_prior"] > 0
    assert sorted(r["composite_rank"] for r in last) == list(range(1, 13))


def test_stale_member_makes_cross_section_unavailable(tmp_path) -> None:
    stale_day = SESSIONS[-1].date()
    repository = write_fixture(tmp_path, stale=("XLE", stale_day))
    prices = read_prices(tmp_path, repository)
    sessions = pd.DatetimeIndex(SESSIONS).tz_localize(None)

    rows = to_json(build_features(prices, sessions), tmp_path / "rotation_stale.json")
    last = [r for r in rows if r["session_date_ny"] == stale_day.isoformat()]
    previous = [r for r in rows if r["session_date_ny"] == sessions[-2].strftime("%Y-%m-%d")]

    assert len(last) == 12
    for row in last:
        for key in ("rank63", "rank126", "composite_rank", "composite_rank_change20", "breadth"):
            assert row[key] is None, (row["symbol"], key)
        if row["symbol"] == "XLE":
            assert row["return63"] is None and row["absolute_filter"] is None
    assert all(r["composite_rank"] is not None and r["breadth"] is not None for r in previous)
    assert last[0]["vix_term"] is not None  # risk inputs are unaffected


def test_truncating_last_sessions_leaves_earlier_features_unchanged(tmp_path) -> None:
    repository = write_fixture(tmp_path)
    prices = read_prices(tmp_path, repository)
    sessions = pd.DatetimeIndex(SESSIONS).tz_localize(None)
    full = build_features(prices, sessions)

    kept = sessions[:-TRUNCATED]
    cut_prices = prices.loc[pd.to_datetime(prices["session_date_ny"]).isin(kept)]
    cut = build_features(cut_prices, kept)

    key = ["session_date_ny", "symbol"]
    earlier = full.loc[full["session_date_ny"].isin(kept)].sort_values(key, ignore_index=True)
    pd.testing.assert_frame_equal(earlier, cut.sort_values(key, ignore_index=True))
    assert cut["composite_rank"].notna().any()
