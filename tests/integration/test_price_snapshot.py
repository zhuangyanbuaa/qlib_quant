import json
import os
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

import pandas as pd
import pytest
from test_price_update_service import FakeProvider, provider_bar, service

from quant_system.backtest.workflow import load_feature_history
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.ingestion.base import ProviderBatchResult
from quant_system.ingestion.snapshots import SnapshotBlocked, create_price_snapshot
from quant_system.quality.prices import PriceDataBlocked
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import read_price_snapshot, snapshot_directory

NOW = datetime(2026, 6, 30, 22, tzinfo=UTC)
SESSIONS = (date(2026, 6, 26), date(2026, 6, 29), date(2026, 6, 30))
RUN = UUID(int=7)
ALL = ("AAA", "QQQ", "SPY", "^VIX")
START = date(2026, 6, 1)


def make(tmp_path, bars=None, **result):
    repository = ParquetRepository(tmp_path)
    if bars is None:
        bars = tuple(provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS)
    provider = FakeProvider(ProviderBatchResult(bars=bars, **result))
    return repository, service(tmp_path, repository, provider, core_symbols=("QQQ", "SPY"))


def read(tmp_path, symbols=ALL, run=RUN, cutoff=NOW):
    return read_price_snapshot(
        tmp_path, str(run), symbols,
        start_date=date(2026, 1, 1), end_date=date(2026, 6, 30), cutoff_utc=cutoff,
    )  # fmt: skip


def test_snapshot_writes_all_bars_with_metadata(tmp_path) -> None:
    _repository, svc = make(tmp_path, warnings={"AAA": "w"})
    directory, manifest = create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    assert directory == snapshot_directory(tmp_path, str(RUN))
    frame = read(tmp_path)
    assert len(frame) == 12 == manifest["rows"]
    assert (frame["source"] == "fake").all() and (frame["source_version"] == "1").all()
    assert (frame["ingestion_run_id"] == str(RUN)).all() and not frame["is_stale"].any()
    assert all("research_snapshot" in flags for flags in frame["quality_flags"])
    assert (frame["fetched_at_utc"] == pd.Timestamp(NOW)).all()
    assert manifest["warnings"] == {"AAA": "w"} and manifest["end"] == "2026-06-30"
    assert manifest["rows_by_symbol"] == dict.fromkeys(ALL, 3)
    assert manifest["missing_sessions_by_symbol"] == {} and manifest["provider_calls"] == 1
    assert manifest["rejected_lifecycle_rows"] == {} and len(manifest["prices_sha256"]) == 64
    assert (directory / "prices.parquet").stat().st_mode & 0o222 == 0
    with pytest.raises(FileExistsError):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)


def test_missing_sessions_recorded(tmp_path) -> None:
    bars = tuple(
        provider_bar(s, d, 101.0)
        for s in ALL
        for d in SESSIONS
        if (s, d) != ("AAA", SESSIONS[1])
    )
    _repository, svc = make(tmp_path, bars=bars)
    _d, manifest = create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    assert manifest["missing_sessions_by_symbol"] == {"AAA": ["2026-06-29"]}


def test_snapshot_keeps_bars_already_in_raw_and_leaves_raw_untouched(tmp_path) -> None:
    _repository, svc = make(tmp_path)
    svc.run(ALL, now_utc=NOW)
    raw_files = sorted(p for p in tmp_path.rglob("*") if p.is_file() and "research" not in p.parts)
    create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    after = sorted(p for p in tmp_path.rglob("*") if p.is_file() and "research" not in p.parts)
    assert after == raw_files
    frame = read(tmp_path)
    assert len(frame) == 12 and (frame["close"] == 101.0).all()


def test_blocked_snapshots_write_nothing(tmp_path) -> None:
    full = tuple(provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS)
    cases = {
        "failed": make(tmp_path / "a", bars=full, errors={"AAA": "boom"}),
        "empty": make(tmp_path / "b", bars=full, empty_symbols=("AAA",)),
        "critical": make(
            tmp_path / "c", bars=tuple(b for b in full if b.symbol != "^VIX")
        ),
        "no rows": make(tmp_path / "d", bars=(provider_bar("AAA", SESSIONS[0], 101.0),)),
    }
    MATCH = {"failed": "failed: AAA", "empty": "empty: AAA", "critical": r"critical symbol",
             "no rows": "no_rows:QQQ"}  # fmt: skip
    for name, (_repo, svc) in cases.items():
        root = svc.repository.data_root
        with pytest.raises(SnapshotBlocked, match=MATCH[name]):
            create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
        assert not (root / "research").exists() or not any(
            (root / "research").rglob("*")
        ), name
    _r, svc = make(tmp_path / "e", bars=())
    with pytest.raises(SnapshotBlocked, match="no rows"):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)


def test_reader_honours_cutoff_and_integrity(tmp_path) -> None:
    _repository, svc = make(tmp_path)
    directory, _m = create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    cutoff = NyseSessionClock().available_at_utc(date(2026, 6, 29))
    frame = read(tmp_path, ("AAA",), cutoff=cutoff)
    assert pd.to_datetime(frame["session_date_ny"]).dt.date.max() == date(2026, 6, 29)
    with pytest.raises(FileNotFoundError):
        read(tmp_path, run=UUID(int=8))
    # Half-written temp dir is not a snapshot.
    temporary = directory.parent / f".{UUID(int=9)}.tmp"
    temporary.mkdir()
    (temporary / "prices.parquet").write_bytes(b"x")
    with pytest.raises(FileNotFoundError):
        read(tmp_path, run=UUID(int=9))
    # Manifest is required and must match the parquet hash.
    manifest = directory / "manifest.json"
    manifest.chmod(0o644)
    data = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**data, "prices_sha256": "0" * 64}))
    with pytest.raises(ValueError, match="sha256"):
        read(tmp_path)
    manifest.unlink()
    with pytest.raises(ValueError, match="manifest"):
        read(tmp_path)


def test_invalid_run_id_rejected(tmp_path) -> None:
    for bad in ("nope", "../x", str(UUID(int=255)).upper(), RUN.hex):
        with pytest.raises(ValueError, match="UUID"):
            snapshot_directory(tmp_path, bad)
        with pytest.raises(ValueError, match="UUID"):
            read(tmp_path, run=bad)


def test_load_feature_history_default_branch_fixed_values(tmp_path) -> None:
    closes = dict(zip(SESSIONS, (100.0, 102.0, 101.0), strict=True))
    bars = tuple(provider_bar(s, d, closes[d]) for s in ALL for d in SESSIONS)
    repository, svc = make(tmp_path, bars=bars)
    svc.run(ALL, now_utc=NOW)
    kwargs = dict(
        repository=repository,
        database_path=tmp_path / "db" / "a.duckdb",
        symbols=("AAA",),
        benchmark_symbol="QQQ",
        start=date(2026, 6, 29),
        end=date(2026, 6, 30),
    )
    raw = load_feature_history(**kwargs)
    assert set(raw["symbol"]) >= {"AAA", "QQQ", "SPY"}
    aaa = raw[raw["symbol"] == "AAA"].sort_values("session_date_ny")
    assert [pd.Timestamp(d).date() for d in aaa["session_date_ny"]] == list(SESSIONS)
    assert aaa["close"].tolist() == [100.0, 102.0, 101.0]
    assert aaa["critical_prices_available"].all()
    create_price_snapshot(svc, ALL, start=date(2026, 1, 1), now_utc=NOW, run_id=RUN)
    snap = load_feature_history(**kwargs, snapshot_run_id=str(RUN))
    assert set(snap["symbol"]) == set(raw["symbol"]) and len(snap) == len(raw)
    assert snap[snap["symbol"] == "AAA"]["close"].tolist() == [100.0, 102.0, 101.0]


def gap_case(tmp_path, missing_day):
    bars = tuple(
        provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS if (s, d) != ("SPY", missing_day)
    )
    repository, svc = make(tmp_path, bars=bars)
    create_price_snapshot(svc, ALL, start=date(2026, 1, 1), now_utc=NOW, run_id=RUN)
    return dict(
        repository=repository,
        database_path=tmp_path / "db" / "a.duckdb",
        symbols=("AAA",),
        benchmark_symbol="QQQ",
        start=SESSIONS[0],
        end=SESSIONS[2],
        snapshot_run_id=str(RUN),
    )


def test_critical_gap_policy_mid_session_gap(tmp_path) -> None:
    kwargs = gap_case(tmp_path, SESSIONS[1])
    with pytest.raises(PriceDataBlocked):
        load_feature_history(**kwargs)
    with pytest.raises(PriceDataBlocked):
        load_feature_history(**kwargs, critical_gap_policy="raise")
    frame = load_feature_history(**kwargs, critical_gap_policy="block_session")
    assert frame.attrs["blocked_critical_sessions"] == ["2026-06-29"]
    day = pd.to_datetime(frame["session_date_ny"]).dt.date
    assert (day == SESSIONS[1]).any()
    assert not frame.loc[day == SESSIONS[1], "critical_prices_available"].any()
    assert frame.loc[day != SESSIONS[1], "critical_prices_available"].all()


def test_critical_end_gap_cannot_even_be_snapshotted(tmp_path) -> None:
    with pytest.raises(SnapshotBlocked, match="stale:SPY"):
        gap_case(tmp_path, SESSIONS[2])


def test_block_session_requires_snapshot(tmp_path) -> None:
    kwargs = gap_case(tmp_path, SESSIONS[1])
    del kwargs["snapshot_run_id"]
    with pytest.raises(ValueError, match="snapshot"):
        load_feature_history(**kwargs, critical_gap_policy="block_session")


def test_requested_noncritical_symbol_without_rows_blocks(tmp_path) -> None:
    bars = tuple(provider_bar(s, d, 101.0) for s in ALL if s != "AAA" for d in SESSIONS)
    _r, svc = make(tmp_path, bars=bars)
    with pytest.raises(SnapshotBlocked, match="no_rows:AAA"):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)


def test_tail_gap_blocks_and_head_gap_only_recorded(tmp_path) -> None:
    bars = tuple(
        provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS if (s, d) != ("AAA", SESSIONS[2])
    )
    _r, svc = make(tmp_path / "t", bars=bars)
    with pytest.raises(SnapshotBlocked, match="stale:AAA"):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    bars = tuple(
        provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS if (s, d) != ("AAA", SESSIONS[0])
    )
    _r, svc = make(tmp_path / "h", bars=bars)
    _d, manifest = create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    assert manifest["first_session_by_symbol"]["AAA"] == "2026-06-29"
    assert manifest["last_session_by_symbol"]["AAA"] == "2026-06-30"


def test_rename_failure_leaves_no_directories(tmp_path, monkeypatch) -> None:
    _r, svc = make(tmp_path)

    def boom(*_args, **_kwargs):
        raise OSError("rename failed")

    monkeypatch.setattr(os, "rename", boom)
    with pytest.raises(OSError, match="rename failed"):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    final = snapshot_directory(tmp_path, str(RUN))
    assert not final.exists() and not (final.parent / f".{RUN}.tmp").exists()


def test_snapshot_branch_equals_default_branch(tmp_path) -> None:
    repository, svc = make(tmp_path)
    svc.run(ALL, now_utc=NOW)
    kwargs = dict(
        repository=repository,
        database_path=tmp_path / "db" / "a.duckdb",
        symbols=("AAA",),
        benchmark_symbol="QQQ",
        start=SESSIONS[0],
        end=SESSIONS[2],
    )
    raw = load_feature_history(**kwargs)
    create_price_snapshot(svc, ALL, start=date(2026, 1, 1), now_utc=NOW, run_id=RUN)
    snap = load_feature_history(**kwargs, snapshot_run_id=str(RUN))
    ignore = {
        "filename", "source", "quality_flags", "ingestion_run_id", "fetched_at_utc",
        "available_at_utc", "source_version",
    }  # fmt: skip
    cols = sorted((set(raw.columns) & set(snap.columns)) - ignore)
    assert len(cols) > 10

    def prep(frame):
        return frame[cols].sort_values(["symbol", "session_date_ny"]).reset_index(drop=True)

    pd.testing.assert_frame_equal(prep(raw), prep(snap))


def live_case(tmp_path, missing_day):
    """Same gap as gap_case but on the live DuckDB view: no snapshot at all."""
    bars = tuple(
        provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS if (s, d) != ("SPY", missing_day)
    )
    repository, svc = make(tmp_path, bars=bars)
    svc.run(ALL, now_utc=NOW)
    return dict(
        repository=repository,
        database_path=tmp_path / "db" / "analytics.duckdb",
        symbols=("AAA",),
        benchmark_symbol="QQQ",
        start=SESSIONS[0],
        end=SESSIONS[2],
    )


def test_block_historical_blocks_only_the_old_session_without_snapshot(tmp_path) -> None:
    kwargs = live_case(tmp_path, SESSIONS[1])
    with pytest.raises(PriceDataBlocked):
        load_feature_history(**kwargs)  # default policy still raises
    frame = load_feature_history(**kwargs, critical_gap_policy="block_historical")
    assert frame.attrs["blocked_critical_sessions"] == ["2026-06-29"]
    day = pd.to_datetime(frame["session_date_ny"]).dt.date
    assert not frame.loc[day == SESSIONS[1], "critical_prices_available"].any()
    assert frame.loc[day != SESSIONS[1], "critical_prices_available"].all()


def test_block_historical_still_raises_for_the_as_of_session(tmp_path) -> None:
    kwargs = live_case(tmp_path, SESSIONS[2])
    with pytest.raises(PriceDataBlocked, match="critical_price_not_current:SPY"):
        load_feature_history(**kwargs, critical_gap_policy="block_historical")
    from quant_system.decision.panic_scan import run_panic_scan

    scan = run_panic_scan(
        repository=kwargs["repository"], database_path=kwargs["database_path"],
        as_of=SESSIONS[2], history_start=SESSIONS[0],
    )  # fmt: skip
    assert scan["status"] == "BLOCKED"
    assert any("critical_price_not_current:SPY" in r for r in scan["blocked_reasons"])


def late_spy(kwargs, **update) -> None:
    """A SPY bar for SESSIONS[1] that only becomes visible at the final cutoff."""
    clock = NyseSessionClock()
    bar = DailyPrice(
        symbol="SPY", timestamp_utc=clock.session_close_utc(SESSIONS[1]),
        session_date_ny=SESSIONS[1], open=100.0, high=102.0, low=99.0, close=101.0,
        volume=1_000, adjusted=True, source="late", source_version="1",
        fetched_at_utc=NOW + timedelta(hours=1),  # newer than the service run
        available_at_utc=clock.available_at_utc(SESSIONS[2]), ingestion_run_id=RUN,
        is_stale=False,
    )  # fmt: skip
    kwargs["repository"].write_daily_prices([bar.model_copy(update=update)], run_id=uuid4())


@pytest.mark.parametrize(
    ("missing", "stale"), [(SESSIONS[1], False), (None, True)], ids=["backfilled", "bad_revision"]
)
def test_block_historical_late_versions_never_clear_or_hide_a_gap(tmp_path, missing, stale):
    kwargs = live_case(tmp_path, missing)
    late_spy(kwargs, is_stale=stale)
    frame = load_feature_history(**kwargs, critical_gap_policy="block_historical")
    assert frame.attrs["blocked_critical_sessions"] == ["2026-06-29"]
    day = pd.to_datetime(frame["session_date_ny"]).dt.date
    assert not frame.loc[day == SESSIONS[1], "critical_prices_available"].any()
    assert frame.loc[day != SESSIONS[1], "critical_prices_available"].all()


def test_block_historical_good_revision_is_not_a_gap(tmp_path) -> None:
    kwargs = live_case(tmp_path, None)
    late_spy(kwargs)
    frame = load_feature_history(**kwargs, critical_gap_policy="block_historical")
    assert frame.attrs["blocked_critical_sessions"] == []


def test_unknown_gap_policy_is_rejected(tmp_path) -> None:
    kwargs = live_case(tmp_path, SESSIONS[1])
    with pytest.raises(ValueError, match="unknown critical_gap_policy"):
        load_feature_history(**kwargs, critical_gap_policy="skip_all")


def test_end_drops_later_bars_and_applies_tail_rule_to_it(tmp_path) -> None:
    # AAA stops at SESSIONS[1]: stale by default, complete for end=SESSIONS[1].
    bars = tuple(
        provider_bar(s, d, 101.0) for s in ALL for d in SESSIONS if (s, d) != ("AAA", SESSIONS[2])
    )
    _r, svc = make(tmp_path, bars=bars)
    with pytest.raises(SnapshotBlocked, match="stale:AAA"):
        create_price_snapshot(svc, ALL, start=START, now_utc=NOW, run_id=RUN)
    _d, manifest = create_price_snapshot(
        svc, ALL, start=START, end=SESSIONS[1], now_utc=NOW, run_id=RUN
    )
    assert manifest["end"] == "2026-06-29" and manifest["fetched_at"] == NOW.isoformat()
    frame = read(tmp_path)
    assert pd.to_datetime(frame["session_date_ny"]).dt.date.max() == SESSIONS[1]
    assert len(frame) == 8 and svc.provider.calls[-1][2] == SESSIONS[2]


@pytest.mark.parametrize(
    "end,match",
    [
        (date(2026, 7, 1), "latest completed"),
        (date(2026, 6, 28), "not an NYSE session"),
        (date(2026, 5, 29), "start is later"),
    ],
)
def test_invalid_end_rejected_before_any_fetch(tmp_path, end, match) -> None:
    _r, svc = make(tmp_path)
    with pytest.raises(ValueError, match=match):
        create_price_snapshot(svc, ALL, start=START, end=end, now_utc=NOW, run_id=RUN)
    assert not svc.provider.calls


def test_bars_and_manifest_carry_the_arrival_time(tmp_path) -> None:
    _repository, svc = make(tmp_path)
    arrives = NOW + timedelta(minutes=2)
    now = [NOW]
    fetch = svc.provider.fetch_daily

    def slow(*args, **kwargs):
        now[0] = arrives
        return fetch(*args, **kwargs)

    svc.provider.fetch_daily = slow
    _d, manifest = create_price_snapshot(
        svc, ALL, start=START, now_utc=NOW, run_id=RUN, clock=lambda: now[0]
    )
    assert manifest["fetched_at"] == arrives.isoformat()
    assert (read(tmp_path)["fetched_at_utc"] == pd.Timestamp(arrives)).all()
