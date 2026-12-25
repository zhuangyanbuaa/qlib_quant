"""Fixture bars -> snapshot Parquet -> DuckDB read -> features -> gate states -> JSON."""

import json
from datetime import date
from functools import cache
from uuid import UUID

import numpy as np
import pytest
from typer.testing import CliRunner

from quant_system.backtest import gate_check
from quant_system.cli import app
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.settings import get_settings
from quant_system.storage.snapshots import write_price_snapshot
from quant_system.universe.config import load_rotation_config

RUN = UUID(int=7)
ROTATION = load_rotation_config()
SYMBOLS = (*ROTATION.sector_etfs, "SPY", "QQQ", "^VIX", "^VIX3M", "HYG", "IEF")
DEV_END = date(2019, 12, 31)


@cache
def records(end: date) -> tuple[DailyPrice, ...]:
    clock = NyseSessionClock()
    sessions = [
        d.date() for d in clock.calendar.sessions_in_range(date(2009, 1, 2), date(2020, 3, 31))
    ]
    out = []
    for t, session in enumerate(sessions):
        if session > end:
            break
        stamp = clock.session_close_utc(session)
        for i, symbol in enumerate(SYMBOLS):
            close = 100 * (1 + 0.0004 * t) + 12 * np.sin(t / (40 + i) + i)
            if session > DEV_END:
                close *= 0.3  # any use of 2020 would show
            out.append(
                DailyPrice(
                    symbol=symbol, session_date_ny=session, open=close, high=close + 0.5,
                    low=close - 0.5, close=close, volume=1000, adjusted=True,
                    timestamp_utc=stamp, source="fixture", source_version="1",
                    fetched_at_utc=clock.session_close_utc(date(2020, 4, 1)),
                    available_at_utc=clock.available_at_utc(session), ingestion_run_id=RUN,
                )
            )  # fmt: skip
    return tuple(out)


def invoke(data_dir, monkeypatch, rows):
    manifest = {
        "symbols": sorted({r.symbol for r in rows}),
        "start": rows[0].session_date_ny.isoformat(),
        "end": rows[-1].session_date_ny.isoformat(),
        "fetched_at": rows[-1].fetched_at_utc.isoformat(),
    }
    write_price_snapshot(data_dir, str(RUN), rows, manifest)
    monkeypatch.setenv("QUANT_DATA_DIR", str(data_dir))
    get_settings.cache_clear()
    try:
        return CliRunner().invoke(app, ["backtest", "gate-check", "--snapshot-run-id", str(RUN)])
    finally:
        get_settings.cache_clear()


def run(data_dir, monkeypatch, end: date) -> tuple[bytes, bytes]:
    result = invoke(data_dir, monkeypatch, records(end))
    assert result.exit_code == 0, result.output
    out = data_dir / "reports" / "gate_check" / str(RUN)
    assert result.output == f"{out}\n"  # only the path, no verdict
    return (out / "report.json").read_bytes(), (out / "report.md").read_bytes()


def test_smoke_and_bars_after_the_dev_end_change_nothing(tmp_path, monkeypatch) -> None:
    assert records(date(2020, 3, 31))[-1].session_date_ny.year == 2020
    long = run(tmp_path / "long", monkeypatch, date(2020, 3, 31))
    short = run(tmp_path / "short", monkeypatch, DEV_END)
    assert long == short
    report = json.loads(long[0])
    assert set(report["passed"]) == {"market", "semis"}
    assert report["meta"]["deciding_comparisons"] == 6
    assert report["meta"]["cumulative_deciding_comparisons"] == 14
    for variant in ("G1", "G2"):
        for symbol in ("SPY", "QQQ", "SOXX"):
            system = report["systems"][variant][symbol]
            assert len(system["comparisons"]) == 5 and system["trades"], (variant, symbol)
            for trade in system["trades"]:
                assert trade["snapshot_run_id"] == str(RUN)
                assert trade["signal_session"] < trade["fill_session"] <= "2019-12-31"
    assert long[1].startswith(b"# Market gate check")


def test_snapshot_is_read_only_up_to_the_dev_end(tmp_path, monkeypatch) -> None:
    seen = {}
    read = gate_check.read_price_snapshot

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return read(*args, **kwargs)

    monkeypatch.setattr(gate_check, "read_price_snapshot", spy)
    run(tmp_path, monkeypatch, date(2020, 3, 31))
    assert seen["start_date"] == date(2009, 1, 2)  # the manifest start
    assert seen["end_date"] == DEV_END
    assert seen["cutoff_utc"] == NyseSessionClock().available_at_utc(DEV_END)


@pytest.mark.parametrize("missing", ["XLK", "^VIX3M", "bar"])
def test_incomplete_data_is_blocked(tmp_path, monkeypatch, missing) -> None:
    rows = [
        r
        for r in records(DEV_END)
        if r.symbol != missing
        and not (missing == "bar" and r.symbol == "QQQ" and r.session_date_ny == date(2014, 3, 3))
    ]
    result = invoke(tmp_path, monkeypatch, rows)
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    reason = payload["blocked_reasons"][0]
    assert payload["status"] == "BLOCKED"
    assert ("QQQ lacks a usable bar" if missing == "bar" else missing) in reason
    assert not (tmp_path / "reports" / "gate_check").exists()


def test_existing_report_blocks_before_computing(tmp_path, monkeypatch) -> None:
    out = tmp_path / "reports" / "gate_check" / str(RUN)
    out.mkdir(parents=True)
    (out / "report.json").write_text("old")

    def fail(*args, **kwargs):
        raise AssertionError("computed despite an existing report")

    monkeypatch.setattr("quant_system.cli.run_gate_check", fail)
    result = invoke(tmp_path, monkeypatch, records(DEV_END))
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "BLOCKED" and "backup" in payload["blocked_reasons"][0]
    assert (out / "report.json").read_text() == "old"
    assert not (out / "report.md").exists()
