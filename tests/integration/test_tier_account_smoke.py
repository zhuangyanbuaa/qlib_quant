"""Fixture bars -> snapshot Parquet -> DuckDB -> features -> entries -> account -> JSON."""

import json
from datetime import date
from uuid import UUID

import numpy as np
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.settings import get_settings
from quant_system.storage.snapshots import write_price_snapshot

RUN, BILL = UUID(int=8), UUID(int=9)
CLOCK = NyseSessionClock()
SESSIONS = [d.date() for d in CLOCK.calendar.sessions_in_range(date(2009, 1, 2), date(2011, 6, 30))]


def closes(symbol):
    n = len(SESSIONS)
    if symbol == "AAPL":  # long uptrend, then a pullback, a swing high and a higher low
        pts = [(0, 100), (n - 45, 260), (n - 39, 240), (n - 33, 252), (n - 29, 244), (n - 1, 290)]
        return np.interp(np.arange(n), *zip(*pts, strict=True))
    if symbol == "XLK":  # falling, so AAPL is never weaker than its sector
        return np.linspace(105, 100, n)
    return np.linspace(4, 5, n) if symbol == "^IRX" else np.linspace(100, 105, n)


def snapshot(data_dir, run_id, symbols):
    rows = [
        DailyPrice(
            symbol=symbol, session_date_ny=session, open=float(c), high=float(c) + 0.3,
            low=float(c) - 0.3, close=float(c), volume=1_000_000, adjusted=True,
            timestamp_utc=CLOCK.session_close_utc(session), source="fixture", source_version="1",
            fetched_at_utc=CLOCK.session_close_utc(date(2011, 7, 1)),
            available_at_utc=CLOCK.available_at_utc(session), ingestion_run_id=run_id,
        )
        for symbol in symbols
        for session, c in zip(SESSIONS, closes(symbol), strict=True)
    ]  # fmt: skip
    manifest = {"start": SESSIONS[0].isoformat(), "end": SESSIONS[-1].isoformat()}
    write_price_snapshot(data_dir, str(run_id), rows, manifest)


def test_tier_account_cli_smoke(tmp_path, monkeypatch) -> None:
    snapshot(tmp_path, RUN, ("AAPL", "XLK", "QQQ", "SPY", "^VIX"))
    snapshot(tmp_path, BILL, ("^IRX",))
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    out = tmp_path / "out"
    try:
        result = CliRunner().invoke(app, [
            "backtest", "tier-account", "--snapshot", str(RUN), "--tbill-snapshot", str(BILL),
            "--basket", "A", "--seeds", "2", "--output-dir", str(out),
        ])  # fmt: skip
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    report = json.loads((out / "report.json").read_text())
    assert report["entries"]["strict"] >= 1
    rows = {(r["basket"], r["tier"]): r for r in report["results"] if r["period"] == "2010-2020"}
    assert set(rows) == {
        ("base", "low"), ("base", "mid"), ("base", "high"),
        ("A", "low"), ("A", "mid"), ("A", "high"), ("A", "high_no_loose"),
    }  # fmt: skip
    markdown = (out / "report.md").read_text()
    assert markdown.startswith("# Risk tier account")
    assert "AAPL" not in report["missing_symbols"] and "NVDA" in report["missing_symbols"]
    assert "no price rows for:" in markdown
    assert report["max_position"] == 0.15 and report["tiers"]["high"]["max_names"] == 8
