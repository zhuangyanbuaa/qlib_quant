"""Fixture bars -> raw Parquet and snapshot -> DuckDB -> features -> rule inputs -> JSON."""

import json
from dataclasses import asdict, replace
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import numpy as np
import pytest
from test_price_update_service import FakeProvider, service
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.ingestion.base import ProviderBar, ProviderBatchResult
from quant_system.ingestion.snapshots import create_price_snapshot
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import snapshot_directory
from quant_system.universe.config import load_rotation_config

RUN = UUID(int=7)
NOW = datetime(2010, 7, 1, 12, tzinfo=UTC)
ROTATION = load_rotation_config()
SYMBOLS = (*ROTATION.sector_etfs, "SPY", "QQQ", "^VIX", "^VIX3M", "HYG", "IEF")
SESSIONS = tuple(
    d.date()
    for d in NyseSessionClock().calendar.sessions_in_range(date(2009, 1, 2), date(2010, 6, 30))
)
GATES = {
    "market_G1": ("close_gt_ma200", "close_lt_ma200", "slope_gt0", "slope_lt0", "breadth_ge50"),
    "semis_G1": ("close_gt_ma200", "close_lt_ma200", "slope_gt0", "slope_lt0",
                 "close_gt_ma50", "close_lt_ma50"),
}  # fmt: skip
G2_TERMS = ("credit_gt_ma50", "credit_lt_ma50", "vix_stress")
GATES |= {g.replace("G1", "G2"): (*terms, *G2_TERMS) for g, terms in GATES.items()}
INPUTS = {
    "composite_rank_le3", "composite_rank_gt6", "composite_rank_change20_sign",
    "absolute_filter", "close_gt_ma50", "breadth_ge50",
    *(f"{gate}.{term}" for gate, terms in GATES.items() for term in (*terms, "raw_state")),
}  # fmt: skip


def close_of(index: int, t: int) -> float:
    return 100 * (1 + 0.0004 * t) + 8 * np.sin(t / (9 + index % 5) + index)


BARS = tuple(
    ProviderBar(
        symbol=symbol, session_date=session, open=close_of(i, t), high=close_of(i, t) + 0.5,
        low=close_of(i, t) - 0.5, close=close_of(i, t), volume=1000, adjusted=True,
    )
    for i, symbol in enumerate(SYMBOLS)
    for t, session in enumerate(SESSIONS)
)  # fmt: skip


class Provider(FakeProvider):
    def fetch_daily(self, symbols, *, start, end_exclusive):
        return ProviderBatchResult(
            bars=tuple(
                b for b in BARS if b.symbol in symbols and start <= b.session_date < end_exclusive
            )
        )


def write_raw(repository, bars, fetched_at: datetime) -> None:
    clock = NyseSessionClock()
    run_id = uuid4()
    rows = [
        DailyPrice(
            **{k: v for k, v in asdict(bar).items() if k not in ("quality_flags", "session_date")},
            session_date_ny=bar.session_date,
            timestamp_utc=clock.session_close_utc(bar.session_date), source="fixture",
            source_version="1", fetched_at_utc=fetched_at,
            available_at_utc=clock.available_at_utc(bar.session_date), ingestion_run_id=run_id,
        )
        for bar in bars
    ]  # fmt: skip
    repository.write_daily_prices(rows, run_id=run_id, batch_id=str(run_id))


def snapshot(tmp_path, repository, symbols=SYMBOLS) -> None:
    svc = service(tmp_path, repository, Provider(), core_symbols=("QQQ", "SPY"))
    create_price_snapshot(svc, symbols, start=SESSIONS[0], now_utc=NOW, run_id=RUN)


def invoke(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        return CliRunner().invoke(app, ["backtest", "data-gate", "--snapshot-run-id", str(RUN)])
    finally:
        get_settings.cache_clear()


def run_gate(
    tmp_path, monkeypatch, raw_bars, later_bars=(), older_bars=()
) -> tuple[dict, str]:
    repository = ParquetRepository(tmp_path)
    if older_bars:  # superseded by raw_bars before the snapshot fetch
        write_raw(repository, older_bars, NOW - timedelta(hours=2))
    write_raw(repository, raw_bars, NOW - timedelta(hours=1))
    if later_bars:  # fetched after the snapshot: must not count
        write_raw(repository, later_bars, NOW + timedelta(days=1))
    snapshot(tmp_path, repository)
    result = invoke(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    assert (tmp_path / "db" / "data_gate.duckdb").exists()
    assert not (tmp_path / "db" / "analytics.duckdb").exists()
    out = tmp_path / "reports" / "data_gate" / str(RUN)
    return json.loads((out / "data_gate.json").read_text()), (out / "data_gate.md").read_text()


def assert_available_while_covered(report) -> None:
    """The snapshot ends 2010-06-30: every later dev session, and no earlier one, is missing."""
    names = ("composite_rank", "composite_rank_change20", "breadth", *GATES)
    assert set(report["unavailable_dates"]) == set(names)
    for name in names:
        assert report["unavailable_dates"][name][0] == "2010-07-01", name
        assert report["unavailable_dates"][name][-1] == "2019-12-31", name


def test_identical_raw_and_snapshot_have_no_differences(tmp_path, monkeypatch) -> None:
    later = tuple(replace(b, close=b.close + 0.4) for b in BARS)
    report, markdown = run_gate(tmp_path, monkeypatch, BARS, later_bars=later)
    seam = report["seam"]
    assert set(seam["inputs"]) == INPUTS
    for name, counts in seam["inputs"].items():
        assert counts["both_available_sessions"] > 0, name
        assert counts["value_differs_sessions"] == counts["one_sided_sessions"] == 0, name
        assert counts["differing_sessions"] == 0 and counts["first_dates"] == [], name
    assert seam["differing_sessions"] == 0 and seam["live_input_path"] == "raw"
    assert len(seam["features"]) == 15
    assert all(f["max_abs_diff"] == 0 for f in seam["features"].values())
    assert seam["closes"]["XLK"] == {
        "common_sessions": len(SESSIONS), "max_abs_deviation": 0.0, "steps": 0,
        "raw_fetch_runs": 1,
    }  # fmt: skip
    assert report["g2"] == {"vix3m_first_session": "2009-01-02", "kept": True}
    assert report["symbols"]["XLK"]["rows"] == len(SESSIONS)
    assert not report["split_check"]["SOXL"]["passed"]  # not part of this fixture
    assert [row["year"] for row in report["availability"]] == list(range(2010, 2020))
    assert_available_while_covered(report)
    assert "- breadth: " in markdown
    assert markdown.startswith("# R0 data gate") and "live_input_path: raw" in markdown


def test_scaled_raw_segment_is_reported(tmp_path, monkeypatch) -> None:
    seam_day = date(2010, 3, 15)
    raw = tuple(
        replace(b, **{k: getattr(b, k) * 0.99 for k in ("open", "high", "low", "close")})
        if b.symbol in ("SOXX", "SPY", "HYG", "^VIX") and b.session_date < seam_day
        else b
        for b in BARS
    )
    report, _ = run_gate(tmp_path, monkeypatch, raw)
    seam = report["seam"]
    assert seam["live_input_path"] == "blocked_until_amendment"
    assert seam["differing_sessions"] == seam["value_differing_sessions"] > 0
    assert set(seam["inputs"]) == INPUTS
    for name, counts in seam["inputs"].items():
        assert counts["one_sided_sessions"] == 0, name
        assert counts["differing_sessions"] == counts["value_differs_sessions"], name
    for name in ("absolute_filter", "close_gt_ma50", "semis_G1.close_gt_ma50"):
        assert seam["inputs"][name]["value_differs_sessions"] > 0, name
    closes = seam["closes"]["SOXX"]
    assert closes["max_abs_deviation"] == pytest.approx(0.01) and closes["steps"] == 1
    assert seam["closes"]["XLK"]["steps"] == 0
    for name in ("return126", "vix_term", "credit_ratio", "high_close_252"):
        diff = seam["features"][name]
        assert diff["max_abs_diff"] > 0 and diff["session"], name
    assert seam["features"]["return126"]["symbol"] == "SOXX"


def test_one_missing_raw_bar_counts_as_availability_difference(tmp_path, monkeypatch) -> None:
    gap = date(2010, 3, 15)
    raw = tuple(b for b in BARS if (b.symbol, b.session_date) != ("SOXX", gap))
    report, _ = run_gate(tmp_path, monkeypatch, raw)
    seam = report["seam"]
    assert set(seam["inputs"]) == INPUTS
    for name, counts in seam["inputs"].items():
        assert counts["one_sided_sessions"] > 0, name
        assert counts["differing_sessions"] >= counts["one_sided_sessions"], name
        assert gap.isoformat() in counts["first_dates"], name
    assert seam["live_input_path"] == "blocked_until_amendment"
    assert seam["closes"]["SOXX"]["common_sessions"] == len(SESSIONS) - 1
    # Availability is read from the snapshot, which has no gap.
    assert_available_while_covered(report)


def test_newest_raw_version_before_the_snapshot_wins(tmp_path, monkeypatch) -> None:
    older = tuple(replace(b, close=b.close + 0.4) for b in BARS)
    report, _ = run_gate(tmp_path, monkeypatch, BARS, older_bars=older)
    assert report["seam"]["differing_sessions"] == 0
    assert report["seam"]["closes"]["XLK"]["max_abs_deviation"] == 0


@pytest.mark.parametrize("missing", ["^VIX3M", "XLK", "first_session_by_symbol"])
def test_incomplete_snapshot_is_blocked(tmp_path, monkeypatch, missing) -> None:
    repository = ParquetRepository(tmp_path)
    write_raw(repository, BARS, NOW - timedelta(hours=1))
    snapshot(tmp_path, repository, tuple(s for s in SYMBOLS if s != missing))
    if missing == "first_session_by_symbol":
        path = snapshot_directory(tmp_path, str(RUN)) / "manifest.json"
        manifest = json.loads(path.read_text())
        del manifest[missing]
        path.chmod(0o644)
        path.write_text(json.dumps(manifest))
    result = invoke(tmp_path, monkeypatch)
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "BLOCKED" and missing in payload["blocked_reasons"][0]
    assert not (tmp_path / "reports" / "data_gate").exists()


def test_gate_sees_raw_versions_fetched_while_the_snapshot_was_in_flight(
    tmp_path, monkeypatch
) -> None:
    repository = ParquetRepository(tmp_path)
    write_raw(repository, BARS, NOW + timedelta(minutes=1))
    svc = service(tmp_path, repository, Provider(), core_symbols=("QQQ", "SPY"))
    create_price_snapshot(
        svc,
        SYMBOLS,
        start=SESSIONS[0],
        now_utc=NOW,
        run_id=RUN,
        clock=lambda: NOW + timedelta(minutes=2),
    )
    result = invoke(tmp_path, monkeypatch)
    assert result.exit_code == 0, result.output
    out = tmp_path / "reports" / "data_gate" / str(RUN)
    report = json.loads((out / "data_gate.json").read_text())
    assert report["seam"]["closes"]["XLK"]["common_sessions"] == len(SESSIONS)
