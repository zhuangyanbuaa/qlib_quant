import json
from dataclasses import replace
from datetime import date, timedelta
from uuid import UUID

import pandas as pd
from test_panic_reentry_smoke import ALL, bars
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, SESSIONS

from quant_system.backtest.workflow import load_feature_history
from quant_system.decision.panic_scan import run_panic_scan, summarize_scan
from quant_system.decision.workbench import render_daily_workbench_markdown
from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.base import ProviderBatchResult
from quant_system.ingestion.snapshots import create_price_snapshot
from quant_system.settings import PROJECT_ROOT
from quant_system.storage.parquet import ParquetRepository
from quant_system.strategy.config import load_panic_reentry_config
from quant_system.strategy.panic_reentry import replay_panic

END = date(2026, 6, 30)
AS_OF = SESSIONS[195].date()  # VIX spike on session 180, SOXX armed a few sessions later


def test_fixture_to_parquet_duckdb_route_scan_json_workbench(tmp_path) -> None:
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)  # fixture -> Parquet -> DuckDB views
    scan = run_panic_scan(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        as_of=AS_OF, history_start=date(2025, 6, 2),
    )  # fmt: skip
    path = tmp_path / "panic_scan.json"
    path.write_text(json.dumps(scan, sort_keys=True, allow_nan=False))  # strict JSON
    scan = json.loads(path.read_text())
    assert scan["status"] == "COMPLETED" and scan["simulated_state"] is True
    by = {r["symbol"]: r for r in scan["symbols"]}
    soxx = by["SOXX"]
    assert soxx["status"] == "OK" and soxx["signal_state"] in {"ALERT", "ARMED"}
    assert soxx["route_mode"] == "panic_reentry"
    assert soxx["episodes"] and soxx["episodes"][0]["B_sym"] > 0
    # sector ETFs that the fixture never loaded are blocked by the critical price gate
    assert by["XLK"]["status"] == "BLOCKED"
    assert scan["signal_etf_states"]["SOXX"]["state"] in {"ALERT", "ARMED"}
    summary = summarize_scan(scan, artifact=str(path))
    assert summary["counts"]["with_episode"] >= 1 and summary["status"] == "COMPLETED"
    report = {
        "metadata": {"signal_session": AS_OF.isoformat(), "generated_at_utc": "x",
                     "earliest_order_session": "y", "decision_scope": "z"},
        "summary": {"market_regime": "GREEN", "posture": "p", "candidate_count": 0,
                    "research_candidate_count": 0, "leverage_attention_count": 0,
                    "position_action_required_count": 0},
        "components": {}, "panic_reentry": summary,
    }  # fmt: skip
    text = render_daily_workbench_markdown(report)
    assert "## Panic re-entry (simulated)" in text and "SOXX=" in text
    assert "NOT A REAL POSITION" in text


def test_snapshot_and_live_paths_give_identical_features_and_daily_state(tmp_path) -> None:
    # block_session (snapshot) and block_historical (DuckDB) must feed replay_panic the same
    # features; this test checks the numeric feature columns and the full daily_state,
    # including P, Z_lo, Z_hi, H1, H0 added in Phase 6a. Lineage columns differ by design.
    repository = ParquetRepository(tmp_path)
    svc = service(
        tmp_path, repository, FakeProvider(ProviderBatchResult(bars=bars())),
        core_symbols=("QQQ", "SPY"),
    )  # fmt: skip
    svc.run(ALL, now_utc=NOW)
    run = UUID(int=11)
    create_price_snapshot(svc, ALL, start=date(2025, 6, 2), now_utc=NOW, run_id=run)
    common = dict(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("SOXX", "^VIX"), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=END,
    )  # fmt: skip
    live = load_feature_history(**common, critical_gap_policy="block_historical")
    snap = load_feature_history(
        **common, snapshot_run_id=str(run), critical_gap_policy="block_session"
    )
    assert live.attrs["blocked_critical_sessions"] == snap.attrs["blocked_critical_sessions"] == []
    key = ["symbol", "session_date_ny"]
    live, snap = (f.sort_values(key).reset_index(drop=True) for f in (live, snap))
    numeric = [c for c in live.select_dtypes("number").columns if c in snap.columns]
    assert "ma200" in numeric and len(live) == len(snap)
    pd.testing.assert_frame_equal(live[key + numeric], snap[key + numeric])
    cfg = load_panic_reentry_config(PROJECT_ROOT / "configs/strategy/panic_reentry.yaml")
    daily = [
        replay_panic(
            f, cfg, symbols=("SOXX",), signal_map={"SOXX": "SOXX"},
            start=date(2025, 6, 2), end=END,
        ).daily_state
        for f in (live, snap)
    ]  # fmt: skip
    assert daily[0]["Z_lo"].notna().any() and daily[0]["Z_hi"].notna().any()
    pd.testing.assert_frame_equal(daily[0], daily[1])


SPLIT = 188  # SOXX 1:3 split after the crash, before AS_OF


def split_bars(*, old_basis):
    """bars() up to the split in the pre-split basis, or all of them in the post-split basis."""
    day = SESSIONS[SPLIT].date()
    out = []
    for bar in bars():
        if bar.symbol == "SOXX" and old_basis and bar.session_date < day:
            prices = {k: getattr(bar, k) * 3 for k in ("open", "high", "low", "close")}
            bar = replace(bar, **prices)
        elif bar.symbol == "SOXX" and bar.session_date == day:
            bar = replace(bar, split_factor=3.0)
        if not old_basis or bar.session_date < day:
            out.append(bar)
    return tuple(out)


def scan_after(tmp_path, runs, as_of):
    repository = ParquetRepository(tmp_path)
    for now, provided in runs:
        svc = service(
            tmp_path, repository, FakeProvider(ProviderBatchResult(bars=provided)),
            core_symbols=("QQQ", "SPY"),
        )  # fmt: skip
        svc.run(ALL, now_utc=now)
    scan = run_panic_scan(
        repository=repository, database_path=tmp_path / "db" / "analytics.duckdb",
        as_of=as_of, history_start=date(2025, 6, 2),
    )  # fmt: skip
    path = tmp_path / "panic_scan.json"
    path.write_text(json.dumps(scan, sort_keys=True, allow_nan=False))
    return {r["symbol"]: r for r in json.loads(path.read_text())["symbols"]}


def test_split_revisions_give_one_price_basis_in_the_replay(tmp_path) -> None:
    cutoff = NyseSessionClock().available_at_utc
    split_day = SESSIONS[SPLIT].date()
    runs = [
        (cutoff(SESSIONS[SPLIT - 1].date()), split_bars(old_basis=True)),
        # the refetch lands after the split day's cutoff: revisions are not visible that day
        (cutoff(split_day) + timedelta(hours=1), split_bars(old_basis=False)),
        (cutoff(AS_OF), split_bars(old_basis=False)),
    ]
    mixed = scan_after(tmp_path / "split", runs, AS_OF)["SOXX"]
    uniform = scan_after(tmp_path / "uniform", [(cutoff(AS_OF), bars())], AS_OF)["SOXX"]
    assert mixed["status"] == uniform["status"] == "OK" and uniform["episodes"]
    keys = ("H0", "B_sym", "S", "batches", "state")
    assert [[e[k] for k in keys] for e in mixed["episodes"]] == [
        [e[k] for k in keys] for e in uniform["episodes"]
    ]
    on_split_day = scan_after(tmp_path / "split", [], split_day)["SOXX"]
    assert on_split_day["status"] == "BLOCKED"
    assert f"split_basis_mismatch:SOXX:{split_day}" in on_split_day["blocked_reasons"]
