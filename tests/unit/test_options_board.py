import json
import math
from datetime import UTC, date, datetime
from uuid import uuid4

import pandas as pd
import pytest
from options_helpers import (
    marker,
    pair,
    quote,
    sessions_ending,
    write,
)

from quant_system.board.options import (
    atm_metrics,
    build_board,
    iv_rank_percentile,
    usable_quote,
    write_board,
)
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

SESSION = date(2027, 1, 4)
CUTOFF = datetime(2027, 1, 4, 23, 0, tzinfo=UTC)


def frame(rows) -> pd.DataFrame:
    return pd.DataFrame([r.model_dump() for r in rows])


def board(tmp_path, cutoff=CUTOFF):
    repo = ParquetRepository(tmp_path)
    with DuckDBAnalytics(tmp_path / "db" / "a.duckdb", repo.daily_prices_root) as db:
        return build_board(db, cutoff=cutoff)


def rows_by_symbol(result):
    return {r["symbol"]: r for r in result["rows"]}


def test_usable_quote_rules() -> None:
    assert usable_quote(1.0, 1.2, 0.4)
    assert not usable_quote(0.0, 0.2, 0.4)  # bid must be > 0
    assert not usable_quote(1.2, 1.0, 0.4)  # crossed
    assert not usable_quote(1.0, 2.0, 0.4)  # spread / mid = 0.667 > 0.5
    assert usable_quote(1.0, 1.0 * 5 / 3, 0.4)  # spread / mid = 0.5 exactly
    assert not usable_quote(1.0, 1.2, 0.005) and not usable_quote(1.0, 1.2, 3.5)
    assert usable_quote(1.0, 1.2, 0.01) and usable_quote(1.0, 1.2, 3.0)
    assert not usable_quote(None, 1.2, 0.4) and not usable_quote(1.0, 1.2, float("nan"))


def test_atm_metrics_mean_iv_straddle_and_implied_move() -> None:
    run = uuid4()
    rows = [
        quote(session=SESSION, right="C", strike=100.0, bid=2.0, ask=2.2, iv=0.40, run_id=run),
        quote(session=SESSION, right="P", strike=100.0, bid=1.8, ask=2.0, iv=0.50, run_id=run),
    ]
    post = atm_metrics(frame(rows), purpose="post_earnings")
    assert post.atm_iv == pytest.approx(0.45)
    assert post.straddle_mid == pytest.approx(2.1 + 1.9)
    assert post.implied_move_pct == pytest.approx(4.0 / 100.0)
    assert atm_metrics(frame(rows), purpose="atm_30d").implied_move_pct is None


def test_unusable_nearest_strike_does_not_fall_back() -> None:
    run = uuid4()
    rows = [  # strike 100 (ATM) has a zero bid; strike 110 is fine
        quote(session=SESSION, right="C", strike=100.0, bid=0.0, ask=0.2, iv=0.4, run_id=run),
        quote(session=SESSION, right="P", strike=100.0, bid=1.0, ask=1.2, iv=0.4, run_id=run),
        *pair(session=SESSION, strike=110.0, run_id=run),
    ]
    result = atm_metrics(frame(rows))
    assert result.atm_iv is None and result.flags == ("no_usable_atm",)


def test_atm_strike_must_be_within_two_and_a_half_percent() -> None:
    run = uuid4()
    far = frame(pair(session=SESSION, strike=103.0, run_id=run))  # 3% away
    assert atm_metrics(far).flags == ("no_usable_atm",)
    near = frame(pair(session=SESSION, strike=102.5, run_id=run))
    assert atm_metrics(near).atm_iv == pytest.approx(0.40)
    assert atm_metrics(frame([])).flags == ("no_usable_atm",)


def test_iv_rank_and_percentile_hand_computed() -> None:
    ranked = iv_rank_percentile([0.20] * 198 + [1.00, 0.30])
    assert ranked.iv_rank == pytest.approx(12.5) and ranked.n_obs == 200
    assert ranked.iv_percentile == pytest.approx(99.5, abs=0.01)
    assert ranked.flags == ()


def test_flat_and_short_history() -> None:
    flat = iv_rank_percentile([0.20] * 200)
    assert flat.iv_rank is None and flat.flags == ("flat_history",)
    short = iv_rank_percentile([0.20] * 198 + [0.3])
    assert (short.iv_rank, short.iv_percentile) == (None, None)
    assert short.flags == ("insufficient_history",)
    # only the last 252 values count
    long = iv_rank_percentile([5.0] * 100 + [0.20] * 251 + [0.30])
    assert long.n_obs == 252 and long.iv_rank == pytest.approx(100.0)


def seed_history(tmp_path, values, *, symbol="NVDA", flags=("quote_time_unverified",)):
    repo = ParquetRepository(tmp_path)
    quotes, markers = [], []
    for session, iv in zip(sessions_ending(SESSION, len(values)), values, strict=True):
        run = uuid4()
        quotes += pair(symbol, session=session, iv=iv, run_id=run, flags=flags)
        markers.append(marker(symbol, session, run))
    write(repo, quotes, markers)


def test_board_history_rank_from_own_snapshots(tmp_path) -> None:
    seed_history(tmp_path, [0.20] * 198 + [1.00, 0.30])
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert row["atm_iv"] == pytest.approx(0.30)
    assert row["iv_rank"] == pytest.approx(12.5)
    assert row["iv_percentile"] == pytest.approx(99.5, abs=0.01)
    assert row["iv_history_n"] == 200 and row["flags"] == ["quote_time_unverified"]
    assert row["quote_session"] == SESSION.isoformat()
    assert row["source_version"] == "yfinance-test/options-1"


def test_board_flat_history(tmp_path) -> None:
    seed_history(tmp_path, [0.20] * 200)
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert row["iv_rank"] is None and "flat_history" in row["flags"]


def test_board_insufficient_history(tmp_path) -> None:
    seed_history(tmp_path, [0.20, 0.30, 0.25])
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert row["atm_iv"] == pytest.approx(0.25)
    assert row["iv_rank"] is None and row["iv_percentile"] is None
    assert "insufficient_history" in row["flags"]


def test_stale_and_unverified_flags_pass_through(tmp_path) -> None:
    seed_history(tmp_path, [0.30], flags=("quote_time_unverified", "stale_quote"))
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert {"stale_quote", "quote_time_unverified"} <= set(row["flags"])
    assert row["atm_iv"] == pytest.approx(0.30)


def test_no_usable_atm_flag_and_null_metrics(tmp_path) -> None:
    run = uuid4()
    rows = [
        quote(session=SESSION, right="C", strike=100.0, bid=0.0, ask=0.0, iv=0.4, run_id=run),
        quote(session=SESSION, right="P", strike=100.0, bid=1.0, ask=1.2, iv=0.4, run_id=run),
        *pair(session=SESSION, strike=110.0, run_id=run),
    ]
    write(ParquetRepository(tmp_path), rows, [marker("NVDA", SESSION, run)])
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert row["atm_iv"] is None and row["iv_rank"] is None and "no_usable_atm" in row["flags"]


def test_latest_empty_run_is_missing_not_the_earlier_snapshot(tmp_path) -> None:
    run1 = uuid4()
    later = datetime(2027, 1, 4, 22, 0, tzinfo=UTC)
    write(
        ParquetRepository(tmp_path),
        pair(session=SESSION, run_id=run1),
        [marker("NVDA", SESSION, run1), marker("NVDA", SESSION, uuid4(), status="empty",
                                                fetched=later)],
    )
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert "missing" in row["flags"] and row["atm_iv"] is None


def test_symbol_without_report_session_snapshot_is_missing(tmp_path) -> None:
    prior = sessions_ending(SESSION, 2)[0]
    run = uuid4()
    write(
        ParquetRepository(tmp_path), pair(session=prior, run_id=run), [marker("NVDA", prior, run)]
    )
    assert rows_by_symbol(board(tmp_path))["NVDA"]["flags"] == ["missing"]


def test_post_earnings_implied_move_in_board(tmp_path) -> None:
    run = uuid4()
    rows = pair(
        session=SESSION, run_id=run, purpose="post_earnings", earnings=date(2027, 1, 20),
        expiry=date(2027, 1, 22),
    )
    rows += pair(session=SESSION, run_id=run)
    write(ParquetRepository(tmp_path), rows, [marker("NVDA", SESSION, run)])
    row = rows_by_symbol(board(tmp_path))["NVDA"]
    assert row["implied_move_pct"] == pytest.approx(2.2 / 100.0)
    assert row["earnings_date"] == "2027-01-20" and row["post_earnings_expiry"] == "2027-01-22"


def test_cutoff_hides_later_runs(tmp_path) -> None:
    run = uuid4()
    write(ParquetRepository(tmp_path), pair(session=SESSION, run_id=run),
          [marker("NVDA", SESSION, run)])  # fmt: skip
    early = datetime(2027, 1, 4, 20, 0, tzinfo=UTC)  # before the close: previous session
    assert board(tmp_path, early)["rows"] == []


def test_write_board_json_has_no_nan(tmp_path) -> None:
    seed_history(tmp_path, [0.20, 0.30])
    result = board(tmp_path)
    path = write_board(result, tmp_path / "reports")
    assert path == tmp_path / "reports" / "options" / SESSION.isoformat() / "options.json"
    text = path.read_text()
    assert "NaN" not in text and "Infinity" not in text
    parsed = json.loads(text, parse_constant=lambda c: pytest.fail(c))

    def finite(value):
        if isinstance(value, float):
            assert math.isfinite(value)
        elif isinstance(value, dict):
            [finite(v) for v in value.values()]
        elif isinstance(value, list):
            [finite(v) for v in value]

    finite(parsed)
