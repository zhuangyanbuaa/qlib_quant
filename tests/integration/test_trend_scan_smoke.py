# ruff: noqa: RUF001
import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from uuid import UUID

import numpy as np
import pandas as pd
import pytest
from test_daily_pipeline import Service, context
from test_price_update_service import FakeProvider, service
from test_trend_pullback_smoke import NOW, SESSIONS, bars

from quant_system.backtest.workflow import load_feature_history
from quant_system.decision import tier_forward, trend_scan, workbench
from quant_system.domain.clocks import NyseSessionClock
from quant_system.ingestion.base import ProviderBatchResult
from quant_system.operations.pipeline import run_daily_pipeline
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy import daily_loop
from quant_system.strategy.config import (
    load_loose_trend_pullback_config,
    load_ratchet_trend_pullback_config,
    load_risk_tiers,
)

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


def stepped(symbol, *steps):
    """Flat bars at 100; each step is (sessions before the last one, price from then on)."""
    n = len(SESSIONS)
    out = []
    for i, b in enumerate(b for b in bars() if b.symbol == "AAA"):
        c = float(([100] + [price for back, price in steps if i >= n - 1 - back])[-1])
        out.append(replace(b, symbol=symbol, open=c, high=c + 0.3, low=c - 0.3, close=c))
    return out


def ago(back):
    return SESSIONS[-1 - back].date().isoformat()


@pytest.mark.parametrize(
    ("steps", "back"),
    [
        ([(5, 300)], 5),  # 3 times, with no split record
        ([(6, 300), (4, 100)], 4),  # two bad days: the recovery is the latest break
        ([(5, 181)], 5),
        ([(5, 100 / 1.81)], 5),
        ([(250, 300)], 250),  # the earliest pair inside the last 252 rows
        ([(5, 179)], None),
        ([(5, 100 / 1.79)], None),
        ([(251, 300)], None),  # one row earlier
    ],
    ids=["3x", "two_bad_days", "up_1.81", "down_1.81", "first_pair", "up_1.79", "down_1.79",
         "before_window"],
)  # fmt: skip
def test_price_break_drops_only_that_stock(tmp_path, steps, back) -> None:
    env = store(tmp_path, [*bars(), *stepped("BBB", *steps)])
    result = scan(env, END, symbols=("AAA", "BBB"))
    assert result["status"] == "COMPLETED" and "AAA" in _researched(result)
    want = {} if back is None else {"BBB": [f"price_break:BBB:{ago(back)}"]}
    assert result["dropped"] == want


def test_zero_price_bar_is_not_a_price_break(triggered, monkeypatch) -> None:
    def with_zero_bar(**kwargs):  # ingestion rejects a zero price, so it is put in after the load
        features = load_feature_history(**kwargs)
        day = features["session_date_ny"] == pd.Timestamp(SESSIONS[-6])
        bad = day & features["symbol"].isin(("AAA", "QQQ"))
        features.loc[bad, ["open", "high", "low", "close"]] = 0.0
        return features

    monkeypatch.setattr(trend_scan, "load_feature_history", with_zero_bar)
    result = scan(triggered[0], END, symbols=("AAA",))
    assert result["status"] == "COMPLETED" and result["dropped"] == {}


def test_sector_etf_price_break_drops_its_stocks(tmp_path) -> None:
    nvda = [replace(b, symbol="NVDA") for b in bars() if b.symbol == "AAA"]  # signal ETF: SOXX
    env = store(tmp_path, [*bars(), *nvda, *stepped("SOXX", (5, 300))])
    result = scan(env, END, symbols=("AAA", "NVDA"))
    assert result["status"] == "COMPLETED"
    assert result["dropped"] == {"NVDA": [f"price_break:SOXX:{ago(5)}"]}


def test_index_price_break_blocks_the_scan(tmp_path) -> None:
    rows = [b for b in bars() if b.symbol != "QQQ"]
    result = scan(store(tmp_path, [*rows, *stepped("QQQ", (5, 300))]), END)
    assert result["status"] == "BLOCKED"
    assert result["blocked_reasons"] == [f"price_break:QQQ:{ago(5)}"]
    assert not result["entries"] and not result["research"]


def signals(path, kind="entry"):
    with OperationsRegistry(path) as registry:
        rows = registry.signal_log(strategy="trend_pullback")
    return [row for row in rows if row["signal_kind"] == kind]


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
    markers = signals(journal, "alert")
    assert markers and {(m["symbol"], m["event_code"]) for m in markers} == {
        ("*", "scan_completed")
    }
    section(live=True, now=cutoff(day), run=4)
    assert signals(journal) == first and len(first) == 1
    assert signals(journal, "alert") == markers
    assert first[0]["signal_kind"] == "entry"
    assert first[0]["rule_version"] == trend_scan.rule_version()
    assert set(json.loads(first[0]["payload_json"])) == {
        "decision", "signal_close", "S", "abandon_above", "atr14",
    }  # fmt: skip


@pytest.mark.parametrize("mode,recorded", [("live", 1), ("replay", 0)])
def test_only_live_workbench_runs_record_the_tiers(tmp_path, monkeypatch, mode, recorded) -> None:
    calls = []
    monkeypatch.setattr(workbench, "record_tier_forward", lambda **k: calls.append(k))
    settings, kwargs = context(tmp_path)
    result = run_daily_pipeline(
        settings, price_service=Service(), news_service=Service(), mode=mode, **kwargs
    )
    assert "report_path" in result and len(calls) == recorded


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


def tiers(name):
    return load_risk_tiers().model_copy(update={"active_tier": name})


def shaped(symbol, points):
    """AAA's bars re-priced along `points` of (sessions before the last one, close)."""
    n = len(SESSIONS)
    x, y = zip(*((n - 1 - back, price) for back, price in points), strict=True)
    return [
        replace(b, symbol=symbol, open=float(c), high=float(c) + 0.3, low=float(c) - 0.3,
                close=float(c))
        for b, c in zip((b for b in bars() if b.symbol == "AAA"), np.interp(np.arange(n), x, y),
                        strict=True)
    ]  # fmt: skip


def red_market():
    """The fixture with a falling QQQ."""
    falling = shaped("QQQ", [(len(SESSIONS) - 1, 105), (0, 100)])
    return [*(b for b in bars() if b.symbol != "QQQ"), *falling]


def breakout_only(*, pullback, breakout):
    """A green market and a breakout on average volume, which only the loose rules see."""
    points = [(len(SESSIONS) - 1, 100), (44, 260), (38, pullback), (32, 255), (28, 253.5),
              (27, breakout), (0, 290)]  # fmt: skip
    return [*(b for b in bars() if b.symbol != "AAA"), *shaped("AAA", points)]


def day_of(env, symbol="AAA"):
    """The last session on which the high tier has a loose row for `symbol`."""
    for day in reversed(SESSIONS[-60:]):
        result = scan(env, day.date(), tiers=tiers("high"), symbols=(symbol,))
        if any(r["gate"] == "loose" for r in result["entries"]):
            return day.date(), result
    raise AssertionError(f"{symbol} never had a loose entry")


def test_no_tier_output_is_unchanged(triggered) -> None:
    env = triggered[0]
    # recorded from the scan as it was before the tiers existed
    assert scan(env, date(2026, 5, 22), symbols=("AAA",)) == {
        "schema_version": "1",
        "status": "COMPLETED",
        "scanned_rule_versions": [trend_scan.rule_version()],
        "as_of": "2026-05-22",
        "data_cutoff_utc": "2026-05-22T20:30:00+00:00",
        "earliest_order_session": "2026-05-26",
        "earliest_order_time_utc": "2026-05-26T13:30:00+00:00",
        "rule_version": "34469b7d22a6a287b2dbc74ac01ac882b44e701655f05aa321efd6a1413ab01e",
        "blocked_reasons": [],
        "entries": [
            {
                "symbol": "AAA",
                "trigger": "higher_low",
                "decision": "accepted",
                "status": "ACTIONABLE",
                "reason": "",
                "signal_close": pytest.approx(248.92857142857142),
                "S": pytest.approx(242.67923839267016),
                "atr14": pytest.approx(2.0415232146596787),
                "stop_distance_pct": pytest.approx(0.02510492467793906),
                "abandon_above": pytest.approx(256.39642857142854),
                "sector_etf": None,
                "sector_name": "无对应板块",
                "strength": None,
                "products": [],
            }
        ],
        "research": [
            {"sector_etf": None, "sector_name": "无对应板块", "strength": None, "symbols": ["AAA"]}
        ],
        "index": {"note": trend_scan.INDEX_NOTE, "entries": []},
        "dropped": {},
    }


def test_strict_wins_and_low_mid_never_show_loose(triggered) -> None:
    env = triggered[0]
    day = date(2026, 5, 22)
    plain = scan(env, day)
    high = scan(env, day, tiers=tiers("high"))
    (row,) = high["entries"]
    assert row == plain["entries"][0] | {"gate": "strict", "rule_version": plain["rule_version"]}
    assert high["active_tier"] == "high" and high["rule_version"] == plain["rule_version"]
    assert high["research"] == plain["research"]


@pytest.mark.parametrize(
    ("rows", "blocked"),
    [
        (red_market, "regime_red"),
        # a breakout on average volume: below 1.2 times, so the current rules filter nothing in
        (
            lambda: breakout_only(pullback=251, breakout=255.5),
            None,
        ),
    ],
    ids=["red_light", "loose_thresholds_only"],
)  # fmt: skip
def test_loose_row_only_in_the_high_tier(tmp_path, rows, blocked) -> None:
    env = store(tmp_path, rows())
    day, high = day_of(env)
    loose = high["entries"][-1]
    assert [loose[k] for k in ("gate", "decision", "status")] == ["loose", "accepted", "ACTIONABLE"]
    assert loose["rule_version"] == trend_scan.rule_version(load_loose_trend_pullback_config())
    assert loose["rule_version"] != high["rule_version"] and loose["products"] == []
    assert [(r["gate"], r["decision"]) for r in high["entries"][:-1]] == (
        [("strict", blocked)] if blocked else []
    )
    for name in ("low", "mid"):
        other = scan(env, day, tiers=tiers(name), symbols=("AAA",))
        assert other["entries"] == high["entries"][:-1]
    assert len(scan(env, day, symbols=("AAA",))["entries"]) == len(high["entries"]) - 1

    journal = tmp_path / "operations.sqlite"
    for _rerun in range(2):
        trend_scan.log_trend_signals(high, operations_database_path=journal)
    records = signals(journal)
    assert len({r["log_id"] for r in records}) == len(records) == len(high["entries"])
    assert {(json.loads(r["payload_json"])["gate"], r["rule_version"]) for r in records} == {
        (r["gate"], r["rule_version"]) for r in high["entries"]
    }

    past = store(tmp_path / "past", [b for b in rows() if b.session_date <= day])
    assert scan(past, day, tiers=tiers("high"), symbols=("AAA",)) == scan(
        env, day, tiers=tiers("high"), symbols=("AAA",)
    ) | {"entries": high["entries"]}


def test_index_symbols_never_get_the_loose_rules(tmp_path) -> None:
    soxx = [replace(b, symbol="SOXX") for b in bars() if b.symbol == "AAA"]
    env = store(tmp_path, [*red_market(), *soxx])
    day, _ = day_of(env)
    result = scan(env, day, tiers=tiers("high"), symbols=("AAA", "SOXX"))
    assert [r["gate"] for r in result["entries"]] == ["strict", "loose"]
    assert [(r["gate"], r["decision"]) for r in result["index"]["entries"]] == [
        ("strict", "regime_red")
    ]


def test_loose_row_suggests_no_leveraged_product(tmp_path) -> None:
    rows = [replace(b, symbol="NVDA") if b.symbol == "AAA" else b for b in red_market()]
    soxx = shaped("SOXX", [(len(SESSIONS) - 1, 100), (0, 105)])  # NVDA's signal ETF
    env = store(tmp_path, [*rows, *soxx])
    _day, result = day_of(env, "NVDA")
    strict, loose = result["entries"]
    assert strict["gate"] == "strict" and "NVDL" in strict["products"]
    assert loose["gate"] == "loose" and loose["products"] == []


def test_loose_row_of_a_past_session_is_not_actionable(tmp_path) -> None:
    env = store(tmp_path, red_market())
    day, _ = day_of(env)
    assert day < END
    result = trend_scan.run_trend_scan(
        **env, as_of=day, universe_paths=(), now_utc=cutoff(END), tiers=tiers("high"),
        symbols=("AAA",),
    )  # fmt: skip
    loose = result["entries"][-1]
    assert [loose[k] for k in ("gate", "status", "reason")] == [
        "loose", "BLOCKED", "not_latest_completed_session",
    ]  # fmt: skip


def test_a_trigger_the_loose_rules_reject_has_no_row(tmp_path) -> None:
    day = date(2026, 5, 20)
    env = store(tmp_path, breakout_only(pullback=249.7, breakout=256))
    features = load_feature_history(
        **env, symbols=("AAA",), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=day,
        critical_gap_policy="block_historical",
    )  # fmt: skip
    (event,) = daily_loop.run(
        features, load_loose_trend_pullback_config(), start=day, end=day, symbols=("AAA",),
        replay_start=daily_loop.replay_start_for_scan(day), suppress_open=False,
    ).events.to_dict("records")  # fmt: skip
    assert event["decision"] == "chased"  # more than 5 ATR above the stop
    assert scan(env, day, tiers=tiers("high"), symbols=("AAA",))["entries"] == []


def test_research_stays_on_the_current_relative_strength(tmp_path) -> None:
    last = len(SESSIONS) - 1
    rows = [b for b in bars() if b.symbol != "QQQ"]
    rows += shaped("QQQ", [(last, 100), (0, 125)])
    rows += shaped("BBB", [(last, 100), (0, 120)])  # trails QQQ by under 5 points
    env = store(tmp_path, rows)
    features = load_feature_history(
        **env, symbols=("BBB",), benchmark_symbol="QQQ", start=date(2025, 6, 2), end=END,
        critical_gap_policy="block_historical",
    )  # fmt: skip
    today = features[features["session_date_ny"] == pd.Timestamp(END)].set_index("symbol")
    assert -0.05 < today["return60"]["BBB"] - today["return60"]["QQQ"] < 0
    result = scan(env, END, tiers=tiers("high"), symbols=("BBB",))
    assert result["status"] == "COMPLETED" and result["research"] == []


@pytest.mark.parametrize("etf", ["XLK", "XBI"])  # a sector ETF, and one only the loose yaml lists
def test_an_etf_never_gets_the_loose_rules(tmp_path, etf) -> None:
    rows = [replace(b, symbol=etf) if b.symbol == "AAA" else b for b in red_market()]
    env = store(tmp_path, rows)
    seen = []
    for day in reversed(SESSIONS[-60:]):
        result = scan(env, day.date(), tiers=tiers("high"), symbols=(etf,))
        seen += [(r["gate"], r["decision"]) for r in result["entries"]]
    assert seen and {gate for gate, _ in seen} == {"strict"}


def test_missing_critical_price_blocks_both_gates(tmp_path) -> None:
    env = store(tmp_path, [b for b in red_market() if (b.symbol, b.session_date) != ("SPY", END)])
    result = scan(env, END, tiers=tiers("high"))
    assert result["status"] == "BLOCKED" and result["active_tier"] == "high"
    assert not result["entries"] and not result["index"]["entries"]


def test_high_tier_smoke_to_workbench_digest_and_reports(tmp_path, monkeypatch) -> None:
    """Fixture -> Parquet -> DuckDB -> features -> scan -> daily workbench -> JSON and reports."""
    settings, kwargs = context(tmp_path)
    # a store of its own (the context's prices would hide the red market), plus AAPL for premarket
    settings = settings.model_copy(update={"data_dir": tmp_path / "red"})
    stand_in = [replace(b, symbol="AAPL") for b in bars() if b.symbol == "AAA"]
    cash = shaped("SGOV", [(len(SESSIONS) - 1, 100), (0, 101)])
    env = store(settings.resolved_data_dir, [*red_market(), *stand_in, *cash])
    day, _ = day_of(env)
    monkeypatch.setattr(trend_scan, "load_risk_tiers", lambda: tiers("high"))
    monkeypatch.setattr(tier_forward, "load_risk_tiers", lambda: tiers("high"))
    kwargs |= {"signal_session": day, "now_utc": cutoff(day)}
    result = run_daily_pipeline(settings, price_service=Service(), news_service=Service(), **kwargs)
    daily = json.loads(Path(result["report_path"]).read_text())
    trend = daily["digest"]["trend_scan"]
    assert trend["active_tier"] == "high"
    assert daily["tier_forward"]["status"] == "RECORDED", daily["tier_forward"]
    record = tier_forward.tier_forward_summary(settings.resolved_data_dir / "db/operations.sqlite")
    assert record["series_start"] == day.isoformat() and record["sessions"] == 1
    assert set(record["cumulative_return"].values()) == {0.0}
    assert len(record["cumulative_return"]) == 7
    assert [r["gate"] for r in trend["entries"] if r["symbol"] == "AAA"] == ["loose", "strict"]
    saved = json.loads(Path(daily["artifacts"]["digest_json"]).read_text())
    assert saved["trend_scan"] == trend
    body = Path(daily["artifacts"]["digest_markdown"]).read_text()
    assert body.count("档位：高") == 1
    assert "买点：放宽，未见改善" in body and "买点：现行" in body


@pytest.mark.parametrize("name,loose", [("mid", False), ("high", True)])
def test_a_completed_scan_marks_the_versions_it_ran(triggered, tmp_path, name, loose) -> None:
    env, _events, day = triggered
    journal = tmp_path / "operations.sqlite"
    # no single stock here, so the loose rules had nothing to run on; that still counts
    result = scan(env, day, symbols=("QQQ",), tiers=tiers(name))
    for _ in range(2):
        trend_scan.log_trend_signals(result, operations_database_path=journal)
    want = [trend_scan.rule_version()]
    if loose:
        want.append(trend_scan.rule_version(load_loose_trend_pullback_config()))
    assert sorted(m["rule_version"] for m in signals(journal, "alert")) == sorted(want)


def test_a_blocked_scan_is_not_marked(triggered, tmp_path) -> None:
    env, _events, day = triggered
    journal = tmp_path / "operations.sqlite"
    result = scan(env, day, symbols=("BBB",))
    assert result["status"] == "BLOCKED"
    trend_scan.log_trend_signals(result, operations_database_path=journal)
    assert not signals(journal, "alert")
