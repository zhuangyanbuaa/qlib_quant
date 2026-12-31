import json
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import numpy as np
import pytest

from quant_system.board.sentiment import build_board, write_board
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice, SurveyObservation
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.universe.config import load_rotation_config

ROTATION = load_rotation_config()
SESSIONS = NyseSessionClock().calendar.sessions_in_range(date(2023, 1, 3), date(2026, 12, 18))
N = len(SESSIONS)
CUTOFF = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)  # session 2026-12-18
LAST = SESSIONS[-1].date()
HALF = (N - 1) // 2


def pattern(symbol: str) -> np.ndarray:
    t = np.arange(N, dtype=float)
    rising = 100 + 0.05 * t
    if symbol == "XLY":
        return 100 + t  # XLY/XLP: strictly increasing, last is the max
    if symbol == "SPHB":
        return 1000 - t  # SPHB/SPLV: strictly decreasing, last is the min
    if symbol == "SOXX":
        values = 100 + t
        values[-1] = 100 + HALF  # ties exactly one earlier value
        return values
    if symbol == "^VIX":
        return np.full(N, 20.0)
    if symbol == "^VIX3M":
        return np.full(N, 20.0)
    if symbol == "HYG":
        return np.full(N, 80.0)
    return rising


def write_prices(root, *, skip: set[tuple[str, date]] = frozenset(), drop: set[str] = frozenset()):
    repository = ParquetRepository(root)
    symbols = (*ROTATION.sector_etfs, "SPY", "^VIX", "^VIX3M", "HYG", "IEF", "SPHB", "SPLV",
               "^VVIX", "^SKEW")
    for symbol in dict.fromkeys(symbols):
        if symbol in drop:
            continue
        rows = []
        for session, close in zip(SESSIONS, pattern(symbol), strict=True):
            if (symbol, session.date()) in skip:
                continue
            bar = datetime.combine(session.date(), datetime.min.time(), tzinfo=UTC).replace(hour=21)
            rows.append(DailyPrice(
                symbol=symbol, timestamp_utc=bar, session_date_ny=session.date(),
                open=float(close), high=float(close) + 0.1, low=float(close) - 0.1,
                close=float(close), volume=1_000_000, adjusted=True, source="fixture",
                source_version="sentiment-board-1", fetched_at_utc=bar + timedelta(hours=1),
                available_at_utc=bar + timedelta(minutes=30), ingestion_run_id=uuid4(),
            ))  # fmt: skip
        run_id = uuid4()
        repository.write_daily_prices(
            [r.model_copy(update={"ingestion_run_id": run_id}) for r in rows], run_id=run_id
        )
    return repository


def board(root, cutoff=CUTOFF):
    repo = ParquetRepository(root)
    with DuckDBAnalytics(root / "db" / "a.duckdb", repo.daily_prices_root) as db:
        return build_board(db, cutoff=cutoff, rotation=ROTATION)


def by_name(result):
    return {r["name"]: r for r in result["indicators"]}


def test_price_indicators_and_hand_computed_percentiles(tmp_path) -> None:
    write_prices(tmp_path)
    result = board(tmp_path)
    rows = by_name(result)
    assert result["session"] == LAST.isoformat() and set(rows) == {
        "vix_term", "credit_ratio", "breadth", "xly_xlp", "sphb_splv", "soxx_spy", "vvix", "skew",
        "gex", "dix",
    }  # fmt: skip
    # ^VVIX / ^SKEW rise steadily: the latest close is the 5-year maximum
    for name, close in (("vvix", 100 + 0.05 * (N - 1)), ("skew", 100 + 0.05 * (N - 1))):
        assert rows[name]["value"] == pytest.approx(close)
        assert rows[name]["percentile_5y"] == 100.0 and rows[name]["extreme"]
    assert rows["gex"]["flags"] == rows["dix"]["flags"] == ["missing"]
    for row in (r for name, r in rows.items() if name not in ("gex", "dix")):
        assert row["flags"] == [] and row["as_of_date"] == LAST.isoformat(), row
    # XLY rises 1/session vs XLP 0.05/session: ratio strictly increasing, latest is the maximum
    assert rows["xly_xlp"]["value"] == pytest.approx((100 + N - 1) / (100 + 0.05 * (N - 1)))
    assert rows["xly_xlp"]["percentile_5y"] == 100.0 and rows["xly_xlp"]["extreme"]
    # SPHB falling over a rising SPLV: latest is the minimum
    assert rows["sphb_splv"]["percentile_5y"] == 0.0 and rows["sphb_splv"]["extreme"]
    # SOXX ties one earlier value: avg rank = HALF + 1.5, percentile = (HALF + 0.5)/(N-1)*100
    soxx_spy = rows["soxx_spy"]
    spy = 100 + 0.05 * (N - 1)
    assert soxx_spy["value"] == pytest.approx((100 + HALF) / spy)
    assert soxx_spy["percentile_5y"] is not None
    # constant VIX / VIX3M and HYG / rising IEF
    assert rows["vix_term"]["value"] == 1.0 and rows["vix_term"]["percentile_5y"] == 50.0
    assert not rows["vix_term"]["extreme"]
    assert rows["credit_ratio"]["value"] == pytest.approx(80 / (100 + 0.05 * (N - 1)))
    assert rows["credit_ratio"]["percentile_5y"] == 0.0  # HYG flat, IEF rising: ratio falls
    # rising sector ETFs: all 11 above MA50 -> breadth 1.0, constant -> average-rank percentile 50
    assert rows["breadth"]["value"] == 1.0 and rows["breadth"]["percentile_5y"] == 50.0
    path = write_board(result, tmp_path / "reports")
    assert path == tmp_path / "reports" / "sentiment" / LAST.isoformat() / "board.json"
    assert json.loads(path.read_text())["session"] == LAST.isoformat()


def test_soxx_spy_percentile_value(tmp_path) -> None:
    write_prices(tmp_path)
    row = by_name(board(tmp_path))["soxx_spy"]
    # ratios SOXX_t / SPY_t with SOXX_t = 100 + t, SPY_t = 100 + 0.05 t is increasing in t, so
    # the HALF-valued tail ratio ranks below every ratio from t > HALF; compute by definition.
    t = np.arange(N, dtype=float)
    ratio = (100 + t) / (100 + 0.05 * t)
    ratio[-1] = (100 + HALF) / (100 + 0.05 * (N - 1))
    less = (ratio[:-1] < ratio[-1]).sum()
    assert (ratio[:-1] == ratio[-1]).sum() == 0
    assert row["percentile_5y"] == pytest.approx(less / (N - 1) * 100)


def test_missing_latest_bar_is_stale_not_carried_forward(tmp_path) -> None:
    write_prices(tmp_path, skip={("XLY", LAST)})
    rows = by_name(board(tmp_path))
    previous = SESSIONS[-2].date().isoformat()
    assert rows["xly_xlp"]["flags"] == ["stale"]
    assert rows["xly_xlp"]["as_of_date"] == previous and not rows["xly_xlp"]["extreme"]
    assert rows["xly_xlp"]["value"] == pytest.approx((100 + N - 2) / (100 + 0.05 * (N - 2)))
    assert rows["sphb_splv"]["flags"] == [] and rows["soxx_spy"]["as_of_date"] == LAST.isoformat()


def test_no_data_is_missing(tmp_path) -> None:
    write_prices(tmp_path, drop={"SPHB", "SPLV"})
    rows = by_name(board(tmp_path))
    assert rows["sphb_splv"] == {
        "name": "sphb_splv", "value": None, "as_of_date": None, "percentile_5y": None,
        "extreme": False, "source": rows["sphb_splv"]["source"], "flags": ["missing"],
    }  # fmt: skip
    assert rows["xly_xlp"]["flags"] == []

    empty = board(tmp_path / "empty")
    assert all(r["flags"] == ["missing"] for r in empty["indicators"])
    assert all(r["flags"] == ["missing"] for r in empty["surveys"])
    assert empty["cnn_fear_greed"] is None


def write_survey(root, fetched, count=3, series="NAAIM_EXPOSURE"):
    run_id = uuid4()
    records = [
        SurveyObservation(
            source="manual", source_version="survey-manual-v1", fetched_at_utc=fetched,
            available_at_utc=fetched, ingestion_run_id=run_id,
            quality_flags=("manual_transcription",),
            series_id=series, observation_date=date(2026, 12, 17) - timedelta(weeks=i),
            value=float(50 + i), units="percent",
        )
        for i in range(count)
    ]  # fmt: skip
    ParquetRepository(root).write_survey_observations(records, run_id=run_id, batch_id="t")


def test_survey_visible_only_after_fetch(tmp_path) -> None:
    write_prices(tmp_path)
    write_survey(tmp_path, datetime(2026, 12, 19, 18, 0, tzinfo=UTC))
    before = {s["series"]: s for s in board(tmp_path)["surveys"]}
    assert before["NAAIM_EXPOSURE"]["flags"] == ["missing"]  # cutoff earlier than the fetch
    later = board(tmp_path, datetime(2026, 12, 21, 12, tzinfo=UTC))
    after = {s["series"]: s for s in later["surveys"]}
    naaim = after["NAAIM_EXPOSURE"]
    assert naaim["value"] == 50.0 and naaim["observation_date"] == "2026-12-17"
    assert naaim["percentile_own_history"] is None  # < 156 weeks
    assert "insufficient_history" in naaim["flags"] and "manual_transcription" in naaim["flags"]
    assert after["AAII_BULLISH"]["flags"] == ["missing"]


def test_survey_percentile_needs_156_weeks(tmp_path) -> None:
    write_survey(tmp_path, datetime(2026, 12, 19, 18, 0, tzinfo=UTC), count=160)
    naaim = {
        s["series"]: s for s in board(tmp_path, datetime(2026, 12, 21, 12, tzinfo=UTC))["surveys"]
    }["NAAIM_EXPOSURE"]
    assert naaim["percentile_own_history"] == 0.0  # latest (i=0, value 50) is the minimum
    assert "insufficient_history" not in naaim["flags"]


def test_vvix_skew_missing_and_stale_like_other_price_indicators(tmp_path) -> None:
    write_prices(tmp_path, drop={"^VVIX"}, skip={("^SKEW", LAST)})
    rows = by_name(board(tmp_path))
    assert rows["vvix"]["flags"] == ["missing"] and rows["vvix"]["value"] is None
    assert rows["skew"]["flags"] == ["stale"] and not rows["skew"]["extreme"]
    assert rows["skew"]["as_of_date"] != LAST.isoformat()


def write_squeeze(root, gex: list[float], dix: list[float]):
    """Values for the first len(values) sessions, fetched before the cutoff."""
    run_id = uuid4()
    fetched = CUTOFF - timedelta(hours=1)
    records = [
        SurveyObservation(
            source="squeezemetrics", source_version="squeezemetrics-dix-csv-v1",
            fetched_at_utc=fetched, available_at_utc=fetched, ingestion_run_id=run_id,
            series_id=series, observation_date=session.date(), value=value, units=units,
        )
        for series, units, values in (
            ("SQZME_GEX", "usd_estimate", gex), ("SQZME_DIX", "fraction", dix)
        )
        for session, value in zip(SESSIONS, values, strict=False)
    ]  # fmt: skip
    ParquetRepository(root).write_survey_observations(records, run_id=run_id, batch_id="sqzme")


def test_negative_gex_is_a_value_and_the_other_indicators_do_not_change(tmp_path) -> None:
    write_prices(tmp_path)
    before = board(tmp_path)["indicators"]
    write_squeeze(tmp_path, [-1e9 - i for i in range(N)], [0.3 + i / 10_000 for i in range(N)])
    after = board(tmp_path)["indicators"]
    assert after[:8] == before[:8]
    rows = {r["name"]: r for r in after}
    assert rows["gex"]["value"] == -1e9 - (N - 1) and rows["gex"]["percentile_5y"] == 0.0
    assert rows["dix"]["percentile_5y"] == 100.0 and rows["dix"]["extreme"]
    assert rows["gex"]["flags"] == [] and rows["gex"]["as_of_date"] == LAST.isoformat()
    assert "squeezemetrics.com/monitor/static/DIX.csv" in rows["gex"]["source"]


def test_squeeze_last_day_missing_is_stale_and_no_data_is_missing(tmp_path) -> None:
    write_squeeze(tmp_path, [float(i) for i in range(N - 1)], [])
    rows = by_name(board(tmp_path))
    assert rows["gex"]["flags"] == ["stale"] and not rows["gex"]["extreme"]
    assert rows["gex"]["as_of_date"] == SESSIONS[-2].date().isoformat()
    assert rows["dix"]["flags"] == ["missing"] and rows["dix"]["value"] is None
