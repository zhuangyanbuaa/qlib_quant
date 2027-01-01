"""Forward record of the simulated tier accounts."""

# ruff: noqa: RUF001
import sqlite3
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.decision import tier_forward as tf
from quant_system.domain.clocks import NyseSessionClock
from quant_system.settings import get_settings
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.config import load_risk_tiers

CLOCK = NyseSessionClock()
DAYS = pd.DatetimeIndex(CLOCK.calendar.sessions_in_range(date(2026, 6, 1), date(2026, 6, 12)))
D = [d.date() for d in DAYS]
HIGH = load_risk_tiers().model_copy(update={"active_tier": "high"})
STRICT = tf.rule_version(tf.load_ratchet_trend_pullback_config())
LOOSE = tf.rule_version(tf.load_loose_trend_pullback_config())


def market():
    """Bars by symbol; SPY and QQQ rise 1% a session overnight, AAA 2%, SGOV is flat."""
    rows = []
    rates = (("SPY", 0.01), ("QQQ", 0.01), ("SGOV", 0), ("AAA", 0.02), ("BBB", 0))
    for symbol, rate in rates:
        for i, day in enumerate(DAYS):
            price = 100 * (1 + rate) ** i
            rows.append({
                "symbol": symbol, "session_date_ny": day, "open": price, "close": price,
                "dividend": 0.0, "price_quality_pass": True, "split_factor": 1.0,
                "fetched_at_utc": datetime(2026, 7, 1, tzinfo=UTC),
            })  # fmt: skip
    return pd.DataFrame(rows)


@pytest.fixture
def env(tmp_path, monkeypatch):
    """record(day) over an in-memory market; the loop's trades enter at the next open."""
    state = {"bars": market(), "decision": "accepted"}

    def load(*, end, **kwargs):
        bars = state["bars"]
        return bars[bars["session_date_ny"] <= pd.Timestamp(end)]

    def loop(frame, cfg, *, start, end, symbols, **kwargs):
        assert kwargs["suppress_open"] is False
        events = []
        for symbol in symbols:
            z = frame[frame["symbol"] == symbol].set_index("session_date_ny")
            for day in pd.DatetimeIndex(CLOCK.calendar.sessions_in_range(start, end)):
                after = z.index[z.index > day]
                entered = len(after) > 0
                events.append({
                    "symbol": symbol, "signal_session": day.date(),
                    "decision": state["decision"],
                    "entry_status": "entered" if entered else "pending",
                    "entry_session": after[0].date() if entered else None,
                    "entry_price": z.loc[after[0], "open"] if entered else None,
                    "S": z.loc[after[0], "open"] * 0.95 if entered else None,
                    "exit_session": None, "exit_price": None,
                })  # fmt: skip
        return type("R", (), {"events": pd.DataFrame(events)})

    monkeypatch.setattr(tf, "load_feature_history", load)
    monkeypatch.setattr(tf, "daily_stock_themes", lambda *a, **k: {})
    monkeypatch.setattr(tf.daily_loop, "run", loop)
    monkeypatch.setattr(tf.daily_loop, "prepare_frame", lambda f, cfg: f)
    monkeypatch.setattr(tf.LifecycleResolver, "from_repository", lambda r: None)
    database = tmp_path / "db" / "operations.sqlite"

    def record(day, tiers=HIGH, path=database):
        return tf.record_tier_forward(
            repository=None, database_path=None, operations_database_path=path,
            session=day, universe_paths=(), tiers=tiers,
        )  # fmt: skip

    return state, record, database


def log_entry(database, symbol, day, *, version=STRICT, decision="accepted"):
    with OperationsRegistry(database) as registry:
        registry.append_signal_log(
            strategy="trend_pullback", symbol=symbol, signal_kind="entry", event_code="breakout",
            signal_session=day, available_at_utc=CLOCK.available_at_utc(day),
            data_cutoff_utc=CLOCK.available_at_utc(day), rule_version=version,
            payload={"decision": decision},
        )  # fmt: skip


def rows(database):
    with sqlite3.connect(database) as connection:
        return pd.read_sql(
            "SELECT * FROM tier_forward ORDER BY created_at_utc, session, variant", connection
        )


def navs(database):
    return rows(database).pivot(index="session", columns="variant", values="nav")


def test_table_is_append_only_and_ignores_duplicates(env):
    _, record, database = env
    assert record(D[0])["appended_rows"] == 7
    assert record(D[0])["appended_rows"] == 0
    with OperationsRegistry(database) as registry:
        for sql in ("UPDATE tier_forward SET nav = 2", "DELETE FROM tier_forward"):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                registry.connection.execute(sql)
    assert len(rows(database)) == 7


def test_day_by_day_equals_one_run_after_a_gap(env, tmp_path):
    _, record, database = env
    other = tmp_path / "gap.sqlite"
    for path in (database, other):
        log_entry(path, "AAA", D[1])
    for day in D[:6]:
        record(day)
    record(D[0], path=other)
    assert record(D[5], path=other)["appended_rows"] == 35
    pd.testing.assert_frame_equal(navs(database), navs(other))


def test_only_logged_accepted_entries_are_bought_at_the_next_open(env):
    _, record, database = env
    record(D[0])
    log_entry(database, "AAA", D[1])
    log_entry(database, "BBB", D[1], decision="filtered")
    log_entry(database, "QQQ", D[1])  # an index row is never a stock
    log_entry(database, "BBB", D[1], version="old-rules")
    record(D[1])
    assert rows(database)["names"].max() == 0  # the next open has not happened
    record(D[2])
    names = rows(database).pivot(index="session", columns="variant", values="names")
    last = names.loc[D[2].isoformat()]
    assert last["high"] == last["low"] == last["high_no_loose"] == 1
    assert last["high_base"] == last["low_base"] == last["mid_base"] == 0


def test_high_no_loose_never_buys_a_loose_entry(env):
    _, record, database = env
    record(D[0])
    log_entry(database, "AAA", D[0], version=LOOSE)
    record(D[1])
    last = rows(database).set_index(["session", "variant"]).loc[D[1].isoformat(), "names"]
    assert last["high"] == 1 and last["high_no_loose"] == last["mid"] == 0


def test_base_variants_follow_their_index(env):
    _, record, database = env
    record(D[0])
    record(D[4])
    last = navs(database).loc[D[4].isoformat()]
    assert last["high_base"] == pytest.approx(1.01**4)  # QQQ
    assert last["mid_base"] == pytest.approx(1.01**4)  # SPY
    assert last["low_base"] == pytest.approx(1.005**4)  # half SPY, half flat cash


def test_later_bars_do_not_change_stored_values_and_revisions_chain(env):
    state, record, database = env
    record(D[0])
    record(D[1])
    before = navs(database)
    revised = state["bars"].copy()
    revised.loc[revised["session_date_ny"] == DAYS[1], ["open", "close"]] *= 1.05
    state["bars"] = revised
    status = record(D[2])
    assert any(w.startswith(f"high_base {D[1]}") for w in status["revision_warnings"])
    after = navs(database)
    pd.testing.assert_frame_equal(after.iloc[:2], before)
    step = after["high_base"].iloc[2] / after["high_base"].iloc[1]
    assert step == pytest.approx(1.01 / 1.05)  # the recomputed one-day return
    assert tf.tier_forward_summary(database)["revision_warnings"] == status["revision_warnings"]


def test_config_change_starts_a_new_series(env):
    _, record, database = env
    first = record(D[0])
    record(D[1])
    high = HIGH.tiers.high.model_copy(update={"max_names": 5})
    changed = HIGH.model_copy(update={"tiers": HIGH.tiers.model_copy(update={"high": high})})
    second = record(D[2], tiers=changed)
    assert second["series_id"] != first["series_id"] and second["appended_rows"] == 7
    summary = tf.tier_forward_summary(database)
    assert summary["series_start"] == D[2].isoformat() and summary["sessions"] == 1
    assert len(rows(database)) == 21


@pytest.mark.parametrize("symbol", ["SPY", "QQQ", "SGOV"])
@pytest.mark.parametrize("how", ["missing", "low_quality"])
def test_missing_critical_price_appends_nothing(env, symbol, how):
    state, record, database = env
    record(D[0])
    bars = state["bars"].copy()
    hit = (bars["symbol"] == symbol) & (bars["session_date_ny"] == DAYS[1])
    if how == "missing":
        state["bars"] = bars[~hit]
    else:
        bars.loc[hit, "price_quality_pass"] = False
        state["bars"] = bars
    status = record(D[1])
    assert status["status"] == "BLOCKED" and symbol in status["reason"]
    assert len(rows(database)) == 7
    state["bars"] = market()
    assert record(D[2])["appended_rows"] == 14  # the next run fills it


def test_inactive_or_other_tier_records_nothing_and_errors_do_not_raise(env, monkeypatch):
    _, record, database = env
    assert record(D[0], tiers=HIGH.model_copy(update={"active_tier": None})) is None
    assert record(D[0], tiers=HIGH.model_copy(update={"active_tier": "mid"}))["status"] == "SKIPPED"
    assert not database.exists() and tf.tier_forward_summary(database) is None
    monkeypatch.setattr(tf, "load_feature_history", lambda **k: 1 / 0)
    assert record(D[0])["status"] == "UNAVAILABLE"


def test_dividends_count_across_fetch_batches():
    days = DAYS[:4]
    early, late = CLOCK.available_at_utc(D[1]), CLOCK.available_at_utc(D[3]) + timedelta(days=9)
    bars = lambda close, fetched: pd.DataFrame(  # noqa: E731
        {"open": close, "close": close, "dividend": [0, 0, 1, 0], "fetched_at_utc": fetched},
        index=days,
    )
    want = [0, (99 + 1) / 100 - 1, 0]  # a $1 dividend with the price down by $1
    for close, fetched in (
        ([100, 100, 99, 99], [early, early, late, late]),  # appended day by day
        ([99, 99, 99, 99], [late] * 4),  # one backfill: history already adjusted
    ):
        got = tf.total_return_prices(bars(close, fetched))["close"].pct_change().iloc[1:]
        np.testing.assert_allclose(got, want, atol=2e-4)


@pytest.mark.parametrize("returns", [125, 126])  # the first session is no return
@pytest.mark.parametrize(
    "high,no_loose,base,expected",
    [
        (1.0, 1.019, 1.029, []),
        (1.0, 1.021, 1.0, [f"高档：{tf.LOOSE_MESSAGE}"]),
        (1.0, 1.0, 1.031, [f"高档：{tf.STOCK_MESSAGE}"]),
    ],
)
def test_threshold_messages_and_cli(
    tmp_path, monkeypatch, high, no_loose, base, expected, returns
):
    database = tmp_path / "db" / "operations.sqlite"
    values = {
        "high": high, "high_no_loose": no_loose, "high_base": base,
        "mid": 1.0, "mid_base": 1.031, "low": 1.0, "low_base": 1.031,
    }  # fmt: skip
    with OperationsRegistry(database) as registry:
        registry.append_tier_forward([
            {"series_id": "s", "session": f"s{i:03}", "variant": k, "nav": v, "invested": 0.0,
             "names": 0, "data_cutoff_utc": "c", "created_at_utc": "t", "revision": None}
            for i in range(returns + 1) for k, v in values.items()
        ])  # fmt: skip
    expected = expected + [f"{t}档：{tf.STOCK_MESSAGE}" for t in ("中", "低")]
    if returns < 126:
        expected = []
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["decision", "tier-forward"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    assert tf.tier_forward_summary(database)["messages"] == expected
    assert all(message in result.output for message in expected)


def test_cli_without_a_series_and_dashboard_section(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["decision", "tier-forward"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0 and '"series_start": null' in result.output
    assert not (tmp_path / "db" / "operations.sqlite").exists()
    script = (
        "from pathlib import Path\n"
        "from apps.decision_dashboard import _render_tier_forward\n"
        f"_render_tier_forward(Path({str(tmp_path)!r}))\n"
    )
    assert not AppTest.from_string(script, default_timeout=30).run().subheader
    with OperationsRegistry(tmp_path / "db" / "operations.sqlite") as registry:
        registry.append_tier_forward([
            {"series_id": "s", "session": "2026-06-01", "variant": k, "nav": 1.0, "invested": 0.0,
             "names": 0, "data_cutoff_utc": "c", "created_at_utc": "t", "revision": None}
            for k in ("low", "mid", "high", "high_no_loose", "low_base", "mid_base", "high_base")
        ])  # fmt: skip
    page = AppTest.from_string(script, default_timeout=30).run()
    assert not page.exception and page.subheader
    assert tf.NOTE in [c.value for c in page.caption]
    assert "高（不用放宽买点）：累计 +0.00%" in page.markdown[0].value


def test_split_day_blocks_until_the_history_is_revised(env, tmp_path):
    state, record, database = env
    full = market()
    reference = tmp_path / "ref.sqlite"
    for path in (database, reference):
        record(D[0], path=path)
        log_entry(path, "AAA", D[0])
        record(D[1], path=path)
    for day in D[2:4]:
        record(day, path=reference)
    mixed, revised = full.copy(), full.copy()
    split = (full["symbol"] == "AAA") & (full["session_date_ny"] == DAYS[2])
    new = (full["symbol"] == "AAA") & (full["session_date_ny"] >= DAYS[2])
    mixed.loc[new, ["open", "close"]] /= 10
    revised.loc[revised["symbol"] == "AAA", ["open", "close"]] /= 10
    for bars in (mixed, revised):
        bars.loc[split, "split_factor"] = 10.0
    state["bars"] = mixed
    status = record(D[2])
    assert status["status"] == "BLOCKED" and "split_basis_mismatch:AAA" in status["reason"]
    assert len(rows(database)) == 14
    state["bars"] = revised
    assert record(D[3])["appended_rows"] == 14
    pd.testing.assert_frame_equal(navs(database), navs(reference))


@pytest.mark.parametrize("how", ["missing", "low_quality"])
@pytest.mark.parametrize(
    "gap,runs",
    [(1, (D[1], D[2])), (2, (D[2], D[3])), (2, (D[4], D[5]))],
    ids=["entry_due", "held_today", "held_in_an_unstored_session"],
)
def test_a_held_stock_without_a_good_bar_appends_nothing(env, tmp_path, how, gap, runs):
    state, record, database = env
    reference = tmp_path / "ref.sqlite"
    for path in (database, reference):
        record(D[0], path=path)
        log_entry(path, "AAA", D[0])
        for day in D[1 : D.index(runs[0])] if gap == 2 else []:
            record(day, path=path) if day < D[2] else None
    full = state["bars"]
    hit = (full["symbol"] == "AAA") & (full["session_date_ny"] == DAYS[gap])
    bad = full.copy()
    bad.loc[hit, "price_quality_pass"] = False
    state["bars"] = bad if how == "low_quality" else full[~hit]
    before = len(rows(database))
    status = record(runs[0])
    assert status["status"] == "BLOCKED"
    assert f"held_price_unavailable:AAA:{D[gap]}" in status["reason"]
    assert len(rows(database)) == before
    state["bars"] = full
    record(runs[1])
    record(runs[1], path=reference)
    pd.testing.assert_frame_equal(navs(database), navs(reference))


def test_dividends_and_the_cash_return_reach_the_record(env):
    state, record, database = env
    bars = state["bars"].copy()
    cash = bars["symbol"] == "SGOV"
    # +1% a session; on D[2] a $1 dividend takes the price from 102 back to 101
    for column in ("open", "close"):
        bars.loc[cash, column] = np.r_[100.0, np.full(len(DAYS) - 1, 101.0)]
    bars.loc[cash & (bars["session_date_ny"] == DAYS[2]), "dividend"] = 1.0
    for day in DAYS[:2]:  # fetched before the ex-date, so not adjusted for it
        at = cash & (bars["session_date_ny"] == day)
        bars.loc[at, "fetched_at_utc"] = CLOCK.available_at_utc(D[1])
    state["bars"] = bars
    record(D[0])
    record(D[2])
    assert navs(database)["low_base"].iloc[-1] == pytest.approx(1.01**2)


@pytest.mark.parametrize("version,bought", [(STRICT, "AAA"), (LOOSE, "CCC")])
def test_too_few_names_takes_strict_first_then_by_symbol(env, version, bought):
    state, record, database = env
    third = state["bars"][state["bars"]["symbol"] == "BBB"].assign(symbol="CCC")
    state["bars"] = pd.concat([state["bars"], third], ignore_index=True)
    one = HIGH.tiers.high.model_copy(update={"max_names": 1})
    tiers = HIGH.model_copy(update={"tiers": HIGH.tiers.model_copy(update={"high": one})})
    record(D[0], tiers=tiers)
    for symbol, rules in (("AAA", version), ("BBB", version), ("CCC", STRICT)):
        log_entry(database, symbol, D[0], version=rules)
    record(D[2], tiers=tiers)
    nav = navs(database).loc[D[2].isoformat()]
    # AAA rises 2% a session and the others are flat: only AAA beats the base
    assert (nav["high"] > nav["high_base"]) == (bought == "AAA")


def test_rule_versions_start_a_new_series_and_older_sessions_are_skipped(env, monkeypatch):
    _, record, database = env
    first = record(D[0])
    record(D[3])
    assert record(D[1])["status"] == "SKIPPED"
    assert len(rows(database)) == 28
    monkeypatch.setattr(tf, "rule_version", lambda cfg: "new" + str(cfg.allow_red))
    assert record(D[4])["series_id"] != first["series_id"]


@pytest.mark.parametrize(
    "decision,listed", [("chased", True), ("filtered", True), ("gap_skip", False)]
)
def test_a_logged_entry_that_no_longer_recomputes_is_listed(env, decision, listed):
    state, record, database = env
    record(D[0])
    log_entry(database, "AAA", D[0])
    state["decision"] = decision
    want = [f"strict:AAA:{D[0]}"] if listed else []
    assert record(D[1])["unmatched_entries"] == want


def test_a_later_revision_is_reported_and_an_old_one_is_not_repeated(env):
    state, record, database = env
    record(D[0])
    record(D[1])

    def revise(day, factor):
        bars = state["bars"].copy()
        bars.loc[bars["session_date_ny"] == DAYS[day], ["open", "close"]] *= factor
        state["bars"] = bars

    revise(1, 1.05)
    record(D[2])
    old = tf.tier_forward_summary(database)["revision_warnings"]
    for day in D[3:6]:
        record(day)
    assert tf.tier_forward_summary(database)["revision_warnings"] == old
    revise(4, 1.05)
    new = record(D[6])["revision_warnings"]
    assert any(w.startswith(f"high_base {D[4]}") for w in new)
    assert not any(D[3].isoformat() in w or D[6].isoformat() in w for w in new)


def log_scan(database, day, *, versions=(STRICT, LOOSE)):
    with OperationsRegistry(database) as registry:
        for version in versions:
            registry.append_signal_log(
                strategy="trend_pullback", symbol="*", signal_kind="alert",
                event_code="scan_completed", signal_session=day,
                available_at_utc=CLOCK.available_at_utc(day),
                data_cutoff_utc=CLOCK.available_at_utc(day), rule_version=version,
            )  # fmt: skip


def gap(day, which="现行/放宽"):
    return f"{day}：没有扫描记录（{which}），这天的买点未知，不是没有买点"


def test_a_missed_scan_is_reported_once_by_the_next_append(env):
    _, record, database = env
    log_scan(database, D[0])
    record(D[0])
    log_scan(database, D[1])
    assert record(D[1])["scan_gaps"] == []
    assert record(D[2])["scan_gaps"] == []  # today's signals do not value today
    log_scan(database, D[3])
    assert record(D[3])["scan_gaps"] == [gap(D[2])]
    assert record(D[3])["scan_gaps"] == []
    log_scan(database, D[4])
    assert record(D[4])["scan_gaps"] == []
    assert tf.tier_forward_summary(database)["revision_warnings"] == [gap(D[2])]
    assert rows(database)["session"].nunique() == 5


def test_a_missed_first_day_and_a_missed_loose_scan_are_reported(env):
    _, record, database = env
    log_scan(database, date(2026, 5, 29))  # logging was live before the series
    record(D[0])
    log_scan(database, D[1], versions=(STRICT,))
    assert record(D[1])["scan_gaps"] == [gap(D[0])]
    assert record(D[2])["scan_gaps"] == [gap(D[1], "放宽")]


def test_days_before_the_first_marker_and_same_day_rescans_are_not_gaps(env):
    _, record, database = env
    record(D[0])
    log_scan(database, D[3])
    assert record(D[3])["scan_gaps"] == []  # D[0] to D[2] cannot be judged
    record(D[4])  # the scan failed at first
    log_scan(database, D[4])
    assert record(D[5])["scan_gaps"] == []
