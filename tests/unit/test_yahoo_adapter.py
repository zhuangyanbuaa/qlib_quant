from dataclasses import asdict
from datetime import UTC, date, datetime
from uuid import uuid4

import pandas as pd
import pytest

from quant_system.domain.models import DailyPrice
from quant_system.ingestion.yahoo import YahooFinancePriceAdapter


def make_download_frame() -> pd.DataFrame:
    index = pd.to_datetime(["2026-06-26", "2026-06-29"])
    columns = pd.MultiIndex.from_product(
        [["AAPL", "MSFT"], ["Open", "High", "Low", "Close", "Volume", "Dividends", "Stock Splits"]],
        names=["Ticker", "Price"],
    )
    frame = pd.DataFrame(index=index, columns=columns, dtype=float)
    for symbol in ("AAPL", "MSFT"):
        frame[(symbol, "Open")] = [100.0, 101.0]
        frame[(symbol, "High")] = [103.0, 104.0]
        frame[(symbol, "Low")] = [99.0, 100.0]
        frame[(symbol, "Close")] = [102.0, 103.0]
        frame[(symbol, "Volume")] = [1_000, 2_000]
        frame[(symbol, "Dividends")] = [0.0, 0.2]
        frame[(symbol, "Stock Splits")] = [0.0, 2.0]
    return frame


def test_adapter_normalizes_multi_ticker_response_and_explicit_options() -> None:
    captured: dict[str, object] = {}

    def download(symbols, **kwargs):
        captured["symbols"] = symbols
        captured.update(kwargs)
        return make_download_frame()

    adapter = YahooFinancePriceAdapter(download=download)
    result = adapter.fetch_daily(
        ("aapl", "MSFT"),
        start=date(2026, 6, 26),
        end_exclusive=date(2026, 6, 30),
    )

    assert len(result.bars) == 4
    assert result.empty_symbols == ()
    assert result.errors == {}
    assert captured["symbols"] == ["AAPL", "MSFT"]
    assert captured["auto_adjust"] is True
    assert captured["repair"] is False
    assert captured["threads"] is False
    aapl_latest = next(
        bar for bar in result.bars if bar.symbol == "AAPL" and bar.session_date.day == 29
    )
    assert aapl_latest.dividend == 0.2
    assert aapl_latest.split_factor == 2.0


def test_adapter_reports_empty_and_invalid_symbols_without_losing_good_data() -> None:
    frame = make_download_frame().drop(columns="MSFT", level=0)
    frame.loc[pd.Timestamp("2026-06-29"), ("AAPL", "Low")] = 105.0
    adapter = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame)

    result = adapter.fetch_daily(
        ("AAPL", "MSFT"),
        start=date(2026, 6, 26),
        end_exclusive=date(2026, 6, 30),
    )

    assert len(result.bars) == 1
    assert result.empty_symbols == ("MSFT",)
    assert result.warnings == {"AAPL": "dropped_invalid_rows:1"}


@pytest.mark.parametrize("column,value", [("Low", 100.0 + 1e-9), ("High", 102.0 - 1e-9)])
def test_adapter_rejects_tiny_ohlc_violations_before_domain_validation(column, value) -> None:
    frame = make_download_frame()
    frame.loc[pd.Timestamp("2026-06-26"), ("AAPL", column)] = value
    adapter = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame)

    result = adapter.fetch_daily(
        ("AAPL", "MSFT"),
        start=date(2026, 6, 26),
        end_exclusive=date(2026, 6, 30),
    )

    assert len(result.bars) == 3
    assert result.warnings == {"AAPL": "dropped_invalid_rows:1"}
    assert result.errors == {}
    for bar in result.bars:
        assert bar.low <= min(bar.open, bar.close)
        assert bar.high >= max(bar.open, bar.close)


def test_adapter_version_records_normalization_revision(monkeypatch) -> None:
    monkeypatch.setattr("quant_system.ingestion.yahoo.version", lambda _package: "1.2.3")

    assert YahooFinancePriceAdapter().version == "yfinance-1.2.3/adapter-6"


def test_padded_symbol_is_empty_and_action_only_is_separate():
    frame = make_download_frame()
    frame["MSFT"] = float("nan")
    frame.loc[pd.Timestamp("2026-06-29"), ("MSFT", "Volume")] = 0
    frame.loc[pd.Timestamp("2026-06-29"), ("MSFT", "Dividends")] = 0.7025
    result = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame).fetch_daily(
        ("AAPL", "MSFT"), start=date(2026, 6, 26), end_exclusive=date(2026, 6, 30)
    )
    assert len(result.bars) == 2
    assert result.empty_symbols == ("MSFT",)
    assert not result.errors
    assert result.warnings == {"MSFT": "padded_rows:1;action_only_rows:1"}


@pytest.mark.parametrize(
    "column,value",
    [("Open", 0), ("High", float("inf")), ("Volume", float("inf")), ("Open", float("nan"))],
)
def test_genuine_invalid_ohlcv_remains_failure(column, value):
    frame = make_download_frame().iloc[:1].astype(float).copy()
    frame.loc[:, ("AAPL", column)] = value
    result = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame).fetch_daily(
        ("AAPL", "MSFT"), start=date(2026, 6, 26), end_exclusive=date(2026, 6, 30)
    )
    assert "AAPL" in result.errors
    assert result.empty_symbols == ()
    assert len(result.bars) == 1


def test_missing_columns_isolated_and_zero_volume_flagged():
    frame = make_download_frame().drop(columns=[("MSFT", "Open")])
    frame.loc[:, ("AAPL", "Volume")] = 0
    result = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame).fetch_daily(
        ("AAPL", "MSFT"), start=date(2026, 6, 26), end_exclusive=date(2026, 6, 30)
    )
    assert result.errors == {"MSFT": "missing Yahoo columns: ['Open']"}
    assert all("zero_volume_review" in bar.quality_flags for bar in result.bars)


def test_index_non_nyse_session_does_not_abort_other_symbols():
    # Cboe index history can include dates outside the application's NYSE clock.
    dates = pd.to_datetime(["2026-04-02", "2026-04-03", "2026-04-06"])
    vix = pd.DataFrame(
        {
            "Open": [20, 21, 22],
            "High": [21, 22, 23],
            "Low": [19, 20, 21],
            "Close": [20, 21, 22],
            "Volume": [0, 0, 0],
        },
        index=dates,
    )
    equity = vix.drop(pd.Timestamp("2026-04-03")).copy()
    equity["Volume"] = 1000
    response = pd.concat({"^VIX": vix, "XLK": equity}, axis=1)
    adapter = YahooFinancePriceAdapter(download=lambda *a, **k: response)
    result = adapter.fetch_daily(
        ("^VIX", "XLK"), start=date(2026, 4, 2), end_exclusive=date(2026, 4, 7)
    )
    assert {(bar.symbol, bar.session_date) for bar in result.bars} == {
        (symbol, day) for symbol in ("^VIX", "XLK") for day in (date(2026, 4, 2), date(2026, 4, 6))
    }
    assert "dropped_non_nyse_session_rows:1" in result.warnings["^VIX"]


def fetch_one_bar(open_, high, low, close):
    frame = make_download_frame().iloc[:1].copy()
    for column, value in (("Open", open_), ("High", high), ("Low", low), ("Close", close)):
        frame.loc[:, ("AAPL", column)] = value
    result = YahooFinancePriceAdapter(download=lambda *_args, **_kwargs: frame).fetch_daily(
        ("AAPL", "MSFT"), start=date(2026, 6, 26), end_exclusive=date(2026, 6, 30)
    )
    return [bar for bar in result.bars if bar.symbol == "AAPL"]


@pytest.mark.parametrize(
    "open_,high,low,close",
    [
        # One ulp short, the size seen after auto_adjust.
        (100.0, 102.34567890123455, 99.0, 102.34567890123456),
        (100.0, 103.0, 99.123456789012359, 99.123456789012345),
        # SOXS back-adjusted prices: absolute error grows with the price.
        (300_000.0, 345_678.90123456, 299_000.0, 345_678.90123462),
        (345_678.90123456, 350_000.0, 345_678.90123462, 346_000.0),
    ],
)
def test_adapter_keeps_bars_with_rounding_error(open_, high, low, close) -> None:
    assert high < max(open_, close) or low > min(open_, close)  # the fixture is really off
    (bar,) = fetch_one_bar(open_, high, low, close)
    assert bar.high == max(high, open_, close) and bar.low == min(low, open_, close)
    assert (bar.open, bar.close) == (open_, close)
    stamp = datetime(2026, 6, 26, 21, tzinfo=UTC)
    DailyPrice(
        **{k: v for k, v in asdict(bar).items() if k not in ("quality_flags", "session_date")},
        session_date_ny=bar.session_date,
        source="t", source_version="1",
        timestamp_utc=stamp, fetched_at_utc=stamp, available_at_utc=stamp,
        ingestion_run_id=uuid4(),
    )  # fmt: skip


@pytest.mark.parametrize("field", ["high", "low"])
def test_adapter_rejects_violation_just_above_tolerance(field) -> None:
    high, low = (102.0 * (1 - 3e-12), 99.0) if field == "high" else (103.0, 100.0 * (1 + 3e-12))
    assert fetch_one_bar(100.0, high, low, 102.0) == []
