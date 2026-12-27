import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from uuid import UUID

import pandas as pd
import pytest
from test_daily_pipeline import Service, context
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, bars

from quant_system.backtest.workflow import load_feature_history
from quant_system.decision import trend_scan, workbench
from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.base import ProviderBatchResult
from quant_system.operations.pipeline import run_daily_pipeline
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy import daily_loop
from quant_system.strategy.config import load_ratchet_trend_pullback_config

END = date(2026, 6, 30)
cutoff = NyseSessionClock().available_at_utc


@pytest.fixture(autouse=True)
def universe(monkeypatch):
    themes = {"AAA": None, "BBB": None}
    monkeypatch.setattr(trend_scan, "daily_stock_themes", lambda *a, **k: themes)


def store(root, rows):
    repository = ParquetRepository(root)
    svc = service(
        root, repository, FakeProvider(ProviderBatchResult(bars=tuple(rows))),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(tuple(dict.fromkeys(b.symbol for b in rows)), now_utc=NOW)
    return dict(repository=repository, database_path=root / "db" / "analytics.duckdb")


def scan(env, as_of, **kwargs):
    return trend_scan.run_trend_scan(
        **env, as_of=as_of, universe_paths=(), now_utc=cutoff(as_of), **kwargs
    )


@pytest.fixture(scope="module")
def triggered(tmp_path_factory):
    """(store, direct daily_loop events, a session on which AAA triggered)."""
    env = store(tmp_path_factory.mktemp("trend"), bars())
    features = load_feature_history(
        **env, symbols=("AAA",), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=END,
        critical_gap_policy="block_historical",
    )  # fmt: skip
    events = daily_loop.run(
        features, load_ratchet_trend_pullback_config(), start=date(2025, 6, 2), end=END,
        symbols=("AAA",), suppress_open=False, corporate_actions={},
    ).events  # fmt: skip
    assert len(events)
    return env, events, events["signal_session"].iloc[-1]


def test_scan_equals_daily_loop_and_single_symbol(triggered) -> None:
    env, events, day = triggered
    full = scan(env, day)
    want = events[events["signal_session"] == day].iloc[0]
    (row,) = full["entries"]
    assert (row["symbol"], row["trigger"]) == ("AAA", want["trigger"])
    assert row["S"] == pytest.approx(want["S"])
    assert row["signal_close"] == pytest.approx(want["signal_close"])
    assert row["abandon_above"] == pytest.approx(want["signal_close"] * 1.03)
    # on the signal day the next bar does not exist yet
    assert row["status"] == ("ACTIONABLE" if row["decision"] == "accepted" else "BLOCKED")
    assert scan(env, day, symbols=("aaa",))["entries"] == [row]
    assert row["products"] == []  # no leveraged product is mapped to AAA
    assert full["status"] == "COMPLETED" and "BBB" in full["dropped"]  # no prices at all
    stale = trend_scan.run_trend_scan(
        **env, as_of=day, universe_paths=(), now_utc=cutoff(END)
    )["entries"][0]  # fmt: skip
    assert day == END or stale["status"] == "BLOCKED"


def test_prices_after_the_cutoff_do_not_change_the_scan(triggered, tmp_path) -> None:
    env, _events, day = triggered
    past = store(tmp_path, [b for b in bars() if b.session_date <= day])
    assert scan(past, day) == scan(env, day)


def test_missing_critical_price_lists_no_entries(tmp_path) -> None:
    env = store(tmp_path, [b for b in bars() if (b.symbol, b.session_date) != ("SPY", END)])
    result = scan(env, END)
    assert result["status"] == "BLOCKED" and result["blocked_reasons"]
    assert not result["entries"] and not result["research"] and not result["index"]["entries"]


def test_mixed_basis_stock_is_dropped_alone(tmp_path) -> None:
    split_day = NyseSessionClock().calendar.sessions[
        NyseSessionClock().calendar.sessions.get_loc(pd.Timestamp(END)) - 5
    ].date()
    extra = []
    for bar in (b for b in bars() if b.symbol == "AAA"):
        k = 3 if bar.session_date < split_day else 1
        prices = {name: getattr(bar, name) * k for name in ("open", "high", "low", "close")}
        factor = 3.0 if bar.session_date == split_day else 1.0
        extra.append(replace(bar, symbol="BBB", split_factor=factor, **prices))
    result = scan(store(tmp_path, [*bars(), *extra]), END)
    assert result["status"] == "COMPLETED"
    assert result["dropped"]["BBB"][0].startswith("split_basis_mismatch:BBB")
    assert "AAA" not in result["dropped"] and "AAA" in _researched(result)


def _researched(result):
    return [s for group in result["research"] for s in group["symbols"]]


def signals(path):
    with OperationsRegistry(path) as registry:
        return registry.signal_log(strategy="trend_pullback")


def test_only_live_runs_log_and_a_rerun_keeps_the_first(triggered, tmp_path) -> None:
    env, _events, day = triggered
    journal = tmp_path / "operations.sqlite"

    def section(*, live, now, run):
        return workbench._trend_section(
            **env, operations_database_path=journal, report_root=tmp_path, signal_session=day,
            universe_paths=(), run_id=UUID(int=run), now_utc=now, live=live,
        )  # fmt: skip

    replay = section(live=False, now=cutoff(day), run=1)
    assert replay["status"] == "COMPLETED" and not signals(journal)
    assert json.loads(Path(replay["artifact"]).read_text())["run_id"] == str(UUID(int=1))
    if day != END:  # "live" for an old session is still a backfill
        section(live=True, now=cutoff(END), run=2)
        assert not signals(journal)
    section(live=True, now=cutoff(day), run=3)
    first = signals(journal)
    section(live=True, now=cutoff(day), run=4)
    assert signals(journal) == first and len(first) == 1
    assert first[0]["signal_kind"] == "entry"
    assert first[0]["rule_version"] == trend_scan.rule_version()
    assert set(json.loads(first[0]["payload_json"])) == {
        "decision", "signal_close", "S", "abandon_above", "atr14",
    }  # fmt: skip


def test_scan_error_leaves_the_daily_report(tmp_path, monkeypatch) -> None:
    def boom(**_):
        raise RuntimeError("boom")

    monkeypatch.setattr(workbench, "run_trend_scan", boom)
    settings, kwargs = context(tmp_path)
    result = run_daily_pipeline(settings, price_service=Service(), news_service=Service(), **kwargs)
    daily = json.loads(Path(result["report_path"]).read_text())
    assert daily["trend_scan"]["status"] == "UNAVAILABLE"
    assert daily["trend_scan"]["error"] == "boom"
    assert daily["digest"]["status"]


def test_sector_strength_never_changes_entries(triggered, monkeypatch) -> None:
    env, _events, day = triggered
    keys = ("sector_etf", "sector_name", "strength")
    with_strength = scan(env, day)
    monkeypatch.setattr(trend_scan, "_sector_fields", lambda *a: dict.fromkeys(keys))
    other = scan(env, day)
    strip = [
        [{k: v for k, v in row.items() if k not in keys} for row in result["entries"]]
        for result in (with_strength, other)
    ]
    assert strip[0] == strip[1] and strip[0]
    assert with_strength["rule_version"] == other["rule_version"]


def test_nothing_left_to_scan_is_blocked_not_empty(triggered) -> None:
    env, _events, day = triggered
    result = scan(env, day, symbols=("BBB",))  # no prices at all
    assert result["status"] == "BLOCKED" and result["blocked_reasons"] == ["no_stock_checked"]
    assert result["dropped"]["BBB"] == ["price_unavailable:BBB"]


def test_a_live_index_does_not_hide_that_no_stock_was_checked(triggered) -> None:
    env, _events, day = triggered
    result = scan(env, day, symbols=("QQQ", "BBB"))
    assert result["status"] == "BLOCKED" and result["blocked_reasons"] == ["no_stock_checked"]
    assert scan(env, day, symbols=("QQQ",))["status"] == "COMPLETED"
