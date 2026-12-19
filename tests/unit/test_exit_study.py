import json
from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.exit_study import (
    BUY_HOLD,
    CANDIDATES,
    DEV_DATA_END,
    EPISODES,
    StudyParams,
    SymbolSeries,
    _calendar,
    align_to_sessions,
    compare_population,
    evaluate_population,
    run_exit_study,
    select_rule,
    simulate_rule,
    study_symbol,
    study_window,
    to_json,
    trades_payload,
)
from quant_system.features.technical import build_technical_features
from quant_system.strategy.exits import RULES, ExitDecision

SLIP = 0.001
PARAMS = StudyParams(cooldown_sessions=5, max_hold=252, slippage=SLIP, commission=0.0)


def bars(opens, closes, *, ma50=100.0, atr=1.0, start=date(2015, 1, 2), drop=()):
    n = len(closes)
    sessions = _calendar(start, date(2016, 12, 30))[:n]
    o, c = np.asarray(opens, float), np.asarray(closes, float)
    frame = pd.DataFrame(
        {
            "symbol": "XYZ",
            "session_date_ny": sessions,
            "open": o,
            "high": np.maximum(o, c) + 0.5,
            "low": np.minimum(o, c) - 0.5,
            "close": c,
            "volume": 1e6,
            "ma50": ma50,
            "ma50_slope20": 0.01,
            "atr20": atr,
        }
    )
    return frame.drop(index=list(drop)).reset_index(drop=True), sessions


def run(rule, frame, sessions, params=PARAMS):
    aligned = align_to_sessions(frame, sessions)
    window = study_window(aligned, params)
    trades, returns, _ = simulate_rule("XYZ", aligned, rule, params, "snap-1", window)
    return trades, returns, aligned


def end_params(sessions):
    return replace(PARAMS, data_end=sessions[-1].date())


def test_single_trade_fills_slippage_and_timing_fields() -> None:
    closes = [105, 106, 107, 108, 99, 98, 97, 97, 97, 97]
    opens = [104, 106, 107, 108, 108, 98, 96, 97, 97, 97]
    frame, sessions = bars(opens, closes)
    trades, _, _ = run("ma50_break", frame, sessions, end_params(sessions))

    assert len(trades) == 1
    t = trades[0]
    assert t["entry_fill_price"] == pytest.approx(106 * (1 + SLIP))
    assert t["exit_fill_price"] == pytest.approx(96 * (1 - SLIP))
    assert t["reason"] == "ma50_break" and not t["forced_dev_end"]
    assert t["signal_session"] == sessions[0].date().isoformat()
    assert t["earliest_order_session"] == sessions[1].date().isoformat()
    assert t["fill_session"] == sessions[1].date().isoformat()
    assert t["exit_signal_session"] == sessions[5].date().isoformat()
    assert t["exit_fill_session"] == sessions[6].date().isoformat()
    assert t["snapshot_run_id"] == "snap-1"
    assert t["mfe"] == pytest.approx(108 / t["entry_fill_price"] - 1)
    assert t["realized"] == pytest.approx(t["exit_fill_price"] / t["entry_fill_price"] - 1)
    assert t["giveback"] == pytest.approx((t["mfe"] - t["realized"]) / t["mfe"])


def test_gap_through_stop_fills_at_the_open() -> None:
    closes = [105, 106, 108, 110, 106, 100, 100, 100, 100, 100]
    opens = [105, 106, 108, 110, 110, 100, 100, 100, 100, 100]
    frame, sessions = bars(opens, closes)
    trades, _, _ = run("chandelier_3", frame, sessions, end_params(sessions))

    t = trades[0]
    assert t["reason"] == "chandelier_3"
    assert t["exit_signal_session"] == sessions[4].date().isoformat()  # 106 < 110 - 3
    assert t["exit_fill_price"] == pytest.approx(100 * (1 - SLIP))  # open 100, well below 107


def test_non_positive_mfe_is_reported_without_giveback() -> None:
    closes = [105, 104, 103, 99, 98, 97, 97, 97]
    opens = [105, 104, 103, 102, 98, 97, 97, 97]
    frame, sessions = bars(opens, closes)
    t = run("ma50_break", frame, sessions, end_params(sessions))[0][0]
    assert t["mfe"] <= 0 and t["giveback"] is None


def test_cooldown_blocks_reentry_for_five_sessions() -> None:
    frame, sessions = bars([100.0] * 40, [101.0] * 40, ma50=100.0)
    trades, _, _ = run("hold_5", frame, sessions, replace(PARAMS, data_end=sessions[-1].date()))
    fills = [sessions.get_loc(pd.Timestamp(t["fill_session"])) for t in trades[:3]]
    exits = [sessions.get_loc(pd.Timestamp(t["exit_fill_session"])) for t in trades[:3]]
    assert fills[0] == 1 and exits[0] == 6  # exit fill is exactly 5 sessions after entry fill
    assert fills[1] - exits[0] == 6  # signal 11 = exit fill + 5, fill at 12
    longer = replace(PARAMS, cooldown_sessions=9, data_end=sessions[-1].date())
    again, _, _ = run("hold_5", frame, sessions, longer)
    assert sessions.get_loc(pd.Timestamp(again[1]["fill_session"])) - exits[0] == 10


def test_missing_bar_keeps_session_index_and_is_unavailable() -> None:
    frame, sessions = bars([100.0] * 30, [101.0] * 30, drop=(4,))
    aligned = align_to_sessions(frame, sessions)

    assert len(aligned) == 30
    assert aligned.loc[4, ["open", "close", "ma50", "atr20"]].isna().all()
    assert (aligned["session_date_ny"] == sessions).all()
    assert aligned.loc[5, "close"] == 101.0
    trades, _, _ = run("hold_5", frame, sessions, end_params(sessions))
    first = trades[0]  # entry at 1; exit fill is exactly 5 sessions later despite missing row 4
    assert first["exit_signal_session"] == sessions[5].date().isoformat()
    assert first["exit_fill_session"] == sessions[6].date().isoformat()


def test_quality_failing_row_is_not_filled_or_forward_filled() -> None:
    frame, sessions = bars([100.0] * 12, [101.0] * 12)
    frame["is_stale"] = False
    frame.loc[1, "is_stale"] = True
    aligned = align_to_sessions(frame, sessions)
    assert aligned.loc[1, ["open", "close"]].isna().all()
    trades, _, _ = run("hold_5", frame, sessions, end_params(sessions))
    # session 1 is unavailable as both fill and signal, so the first entry fills at 3
    assert trades[0]["signal_session"] == sessions[2].date().isoformat()
    assert trades[0]["fill_session"] == sessions[3].date().isoformat()


def test_open_trade_is_force_closed_at_the_last_close() -> None:
    frame, sessions = bars([105.0 + i for i in range(30)], [105.0 + i for i in range(30)])
    trades, returns, _ = run("hold_252", frame, sessions, end_params(sessions))

    assert len(trades) == 1
    t = trades[0]
    assert t["forced_dev_end"] and t["reason"] == "forced_dev_end"
    assert t["exit_fill_session"] == sessions[-1].date().isoformat()
    assert t["exit_fill_price"] == pytest.approx(134.0 * (1 - SLIP))
    assert np.isfinite(returns).all()


# --- truncation and future-shuffle on random-walk bars -----------------------------------------


def make_prices(seed: int, first=date(2019, 1, 2), last=date(2021, 3, 31)) -> pd.DataFrame:
    sessions = _calendar(first, last)
    frames = []
    for offset, symbol in enumerate(("SPY", "XYZ")):
        rng = np.random.default_rng(seed + offset)
        close = 100 * np.exp(np.cumsum(rng.normal(0.0008, 0.012, len(sessions))))
        open_ = close * (1 + rng.normal(0, 0.003, len(sessions)))
        frames.append(
            pd.DataFrame(
                {
                    "symbol": symbol,
                    "session_date_ny": sessions,
                    "open": open_,
                    "high": np.maximum(open_, close) * 1.004,
                    "low": np.minimum(open_, close) * 0.996,
                    "close": close,
                    "volume": 1e6,
                }
            )
        )
    return pd.concat(frames, ignore_index=True)


POPULATIONS = {
    "etfs": ("SPY", "XYZ"),
    "basket_b": ("XYZ",),
    "basket_a": (),
    "semiconductors": (),
}


def study(prices: pd.DataFrame):
    features = build_technical_features(prices, benchmark_symbol="SPY")
    params = StudyParams(
        cooldown_sessions=5,
        max_hold=252,
        slippage=0.0005,
        commission=0.0002,
        entry_start=date(2019, 7, 1),
    )
    return run_exit_study(features, POPULATIONS, params, "snap-1")


def serialize(result) -> str:
    report, trades = result
    return to_json(report) + to_json(trades_payload(trades))


def test_truncation_after_dev_end_is_byte_identical() -> None:
    prices = make_prices(7)
    day = pd.to_datetime(prices["session_date_ny"]).dt.date
    full = study(prices)
    cut = study(prices[day <= DEV_DATA_END])
    assert full[0]["trade_count"] > 0
    assert serialize(full) == serialize(cut)

    altered = prices.copy()
    later = day > DEV_DATA_END
    altered.loc[later, ["open", "high", "low", "close"]] *= 0.1
    assert serialize(study(altered)) == serialize(full)


def test_future_shuffle_leaves_earlier_decisions_unchanged() -> None:
    prices = make_prices(11)
    cutoff = pd.Timestamp("2019-12-02")
    day = pd.to_datetime(prices["session_date_ny"])
    shuffled = prices.copy()
    columns = ["open", "high", "low", "close", "volume"]
    for symbol in ("SPY", "XYZ"):
        rows = shuffled.index[(shuffled["symbol"] == symbol) & (day > cutoff)]
        order = np.random.default_rng(3).permutation(len(rows))
        shuffled.loc[rows, columns] = prices.loc[rows[order], columns].to_numpy()

    base, other = study(prices)[1], study(shuffled)[1]
    known = base[pd.to_datetime(base["exit_fill_session"]) <= cutoff]
    assert len(known) > 0
    pd.testing.assert_frame_equal(
        known.reset_index(drop=True),
        other[pd.to_datetime(other["exit_fill_session"]) <= cutoff].reset_index(drop=True),
    )
    entries = ["rule", "symbol", "signal_session", "fill_session", "entry_fill_price"]
    early = base[pd.to_datetime(base["fill_session"]) <= cutoff][entries]
    later = other[pd.to_datetime(other["fill_session"]) <= cutoff][entries]
    pd.testing.assert_frame_equal(early.reset_index(drop=True), later.reset_index(drop=True))


def test_report_serializes_to_strict_json() -> None:
    report, trades = study(make_prices(5))
    assert json.loads(to_json(report))["meta"]["multiple_comparisons"] == 8
    assert set(json.loads(to_json(trades_payload(trades)))[0]) >= {
        "signal_session", "earliest_order_session", "fill_session", "exit_signal_session",
        "exit_fill_session", "snapshot_run_id", "reason", "mfe", "realized", "giveback",
    }  # fmt: skip


# --- pass logic on synthetic return series -----------------------------------------------------


def synthetic(symbol, dates, shocks, *, up=0.001, trips=5, control_scale=1.0):
    """buy-and-hold takes each shock; the rule takes shock * scale; control = buy-and-hold."""
    n = len(dates)
    bh = np.full(n, up)
    rule = np.full(n, up)
    for index, (size, scale) in shocks.items():
        bh[index] = size
        rule[index] = size * scale
    returns = {BUY_HOLD: bh, "hold_252": bh * control_scale + (1 - control_scale) * up}
    returns.update({name: rule.copy() for name in CANDIDATES})
    return SymbolSeries(symbol, dates, returns, {name: trips for name in (*CANDIDATES, "hold_252")})


@pytest.fixture
def dates():
    return pd.bdate_range("2013-01-02", periods=300)


def series_set(dates, ratios, **kwargs):
    return {
        f"S{i}": synthetic(f"S{i}", dates, {150: (-0.2, k)}, **kwargs) for i, k in enumerate(ratios)
    }


def test_median_drawdown_ratio_threshold_is_inclusive(dates) -> None:
    series = series_set(dates, [0.5, 0.6, 0.7, 0.8, 0.9])
    members = list(series)
    median = compare_population(members, series, "ma50_break", PARAMS)["median_max_dd_ratio"]
    assert median == pytest.approx(0.7)
    at = replace(PARAMS, max_dd_ratio=median)
    below = replace(PARAMS, max_dd_ratio=np.nextafter(median, 0))
    assert compare_population(members, series, "ma50_break", at)["checks"]["max_dd_ratio"]
    assert not compare_population(members, series, "ma50_break", below)["checks"]["max_dd_ratio"]


def test_cagr_shortfall_threshold_is_inclusive(dates) -> None:
    series = {}
    for i in range(5):
        item = synthetic(f"S{i}", dates, {150: (-0.2, 1.0)})
        for name in CANDIDATES:
            item.returns[name] = item.returns[name] - 0.0001 * (i + 1)  # lag grows with i
        series[f"S{i}"] = item
    members = list(series)
    gap = compare_population(members, series, "ma50_break", PARAMS)["median_cagr_gap_pp"]
    assert gap > 0
    assert compare_population(
        members, series, "ma50_break", replace(PARAMS, max_cagr_gap_pp=gap)
    )["checks"]["cagr_gap_pp"]
    assert not compare_population(
        members, series, "ma50_break", replace(PARAMS, max_cagr_gap_pp=gap - 1e-9)
    )["checks"]["cagr_gap_pp"]


def test_mar_must_reach_the_hold_252_control(dates) -> None:
    good = series_set(dates, [0.5] * 5)
    worse = series_set(dates, [0.5] * 5, control_scale=1.0)
    for item in worse.values():  # control avoids the whole shock, so it has a higher MAR
        item.returns["hold_252"] = np.full(len(dates), 0.001)
    assert compare_population(list(good), good, "ma50_break", PARAMS)["checks"]["mar_vs_control"]
    result = compare_population(list(worse), worse, "ma50_break", PARAMS)
    assert not result["checks"]["mar_vs_control"] or np.isnan(result["median_control_mar"])


def test_eligible_share_needs_80_percent_and_lists_exclusions(dates) -> None:
    series = series_set(dates, [0.5] * 5)
    members = list(series)
    series["S4"].round_trips["ma50_break"] = 2
    ok = evaluate_population(members, series, "ma50_break", PARAMS, episodes={})
    assert ok["eligible_ok"] and ok["passed"] and ok["eligible_share"] == pytest.approx(0.8)
    assert ok["excluded"] == [{"symbol": "S4", "reason": "few_round_trips", "round_trips": 2}]

    series["S3"].round_trips["ma50_break"] = 0
    bad = evaluate_population(members, series, "ma50_break", PARAMS, episodes={})
    assert not bad["eligible_ok"] and not bad["passed"]
    assert all(bad["checks"].values())  # the numbers pass; the eligibility rule fails it

    missing = evaluate_population([*members, "GONE"], series_set(dates, [0.5] * 5), "ma50_break",
                                  PARAMS, episodes={})  # fmt: skip
    assert {"symbol": "GONE", "reason": "no_data"} in missing["excluded"]


def episode_series(dates_, shocks):
    return {"X": synthetic("X", dates_, shocks)}


def test_removing_an_episode_can_reverse_a_pass(dates) -> None:
    span = pd.bdate_range("2011-01-03", "2012-12-31")
    inside = span.get_loc(pd.Timestamp("2011-08-10"))
    outside = span.get_loc(pd.Timestamp("2012-03-15"))
    # The rule dodges the 2011 episode shock but is hurt more than buy-and-hold by a later one.
    fragile = episode_series(span, {inside: (-0.30, 0.3), outside: (-0.10, 1.2)})
    full = compare_population(["X"], fragile, "ma50_break", PARAMS)
    assert all(full["checks"].values())
    result = evaluate_population(["X"], fragile, "ma50_break", PARAMS)
    assert not result["episode_robust"] and not result["passed"]
    assert "max_dd_ratio" in result["episode_removal"]["2011-07..10"]["reversed"]

    stable = episode_series(span, {outside: (-0.20, 0.5)})
    assert evaluate_population(["X"], stable, "ma50_break", PARAMS)["passed"]
    assert set(EPISODES) == set(result["episode_removal"])


def evaluation(scores, passed=None):
    passed = passed or {}
    return {
        pop: {
            rule: {"passed": passed.get(rule, True), "median_mar": scores[rule]}
            for rule in CANDIDATES
        }
        for pop in ("etfs", "basket_b")
    }


def test_selection_best_mar_then_simplest_within_tie_margin() -> None:
    scores = {"chandelier_3": 1.00, "chandelier_4": 0.94, "ma50_break": 0.96, "profit_lock": 0.99}
    picked = select_rule(evaluation(scores), PARAMS)
    assert picked["chosen"] == "ma50_break"  # 0.04 behind the best: tie, simpler wins
    assert "chandelier_4" not in picked["tied"]  # 0.06 behind: not a tie

    close = {**scores, "ma50_break": 0.94}
    assert select_rule(evaluation(close), PARAMS)["chosen"] == "chandelier_3"  # exactly 0.06 gap

    tie_order = {rule: 1.0 for rule in CANDIDATES}
    assert select_rule(evaluation(tie_order), PARAMS)["chosen"] == "ma50_break"
    no_ma50 = select_rule(evaluation(tie_order, {"ma50_break": False}), PARAMS)
    assert no_ma50["chosen"] == "chandelier_4"
    only_pl = {rule: False for rule in CANDIDATES if rule != "profit_lock"}
    assert select_rule(evaluation(tie_order, only_pl), PARAMS)["chosen"] == "profit_lock"
    none_pass = select_rule(evaluation(tie_order, {r: False for r in CANDIDATES}), PARAMS)
    assert none_pass["chosen"] is None


def test_rule_must_pass_both_populations() -> None:
    scores = {rule: 1.0 for rule in CANDIDATES}
    data = evaluation(scores)
    data["basket_b"]["ma50_break"]["passed"] = False
    assert select_rule(data, PARAMS)["chosen"] == "chandelier_4"


def test_chandelier_missing_bar_exits_later_not_at_the_cap_and_is_counted() -> None:
    closes = [105, 106, 108, 110, 110, 100, 100, 100, 100, 100]
    frame, sessions = bars(closes, closes, ma50=100.0)
    frame = frame.drop(index=4).reset_index(drop=True)  # gap on the day before the break
    aligned = align_to_sessions(frame, sessions)
    params = end_params(sessions)
    window = study_window(aligned, params)
    trades, _, counts = simulate_rule("XYZ", aligned, "chandelier_3", params, "s", window)
    assert trades[0]["reason"] == "chandelier_3"
    assert trades[0]["exit_signal_session"] == sessions[5].date().isoformat()
    assert counts == {"input_unavailable_days": 1, "rule_unavailable_trades": 0}


def test_rule_unavailable_trade_is_not_entered_and_counted(monkeypatch) -> None:
    monkeypatch.setitem(
        RULES, "hold_5", lambda *args, **kwargs: ExitDecision(False, "rule_unavailable", None)
    )
    frame, sessions = bars([100.0] * 12, [101.0] * 12)
    trades, _, counts = run_with_counts("hold_5", frame, sessions)
    assert trades == [] and counts["rule_unavailable_trades"] > 0


def run_with_counts(rule, frame, sessions):
    params = end_params(sessions)
    aligned = align_to_sessions(frame, sessions)
    return simulate_rule("XYZ", aligned, rule, params, "s", study_window(aligned, params))


# --- dev coverage gate -----------------------------------------------------------------------


COVERAGE_PARAMS = StudyParams(
    cooldown_sessions=5,
    max_hold=252,
    slippage=0.0005,
    commission=0.0002,
    entry_start=date(2019, 7, 1),
)


def coverage_study(prices: pd.DataFrame, members=("SPY", "XYZ", "LATE", "EARLY", "STALE")):
    populations = {"etfs": members, "basket_b": ("XYZ",), "basket_a": (), "semiconductors": ()}
    features = build_technical_features(prices, benchmark_symbol="SPY")
    return run_exit_study(features, populations, COVERAGE_PARAMS, "snap-1")


def test_symbols_without_dev_coverage_are_reported_and_counted_in_the_share() -> None:
    prices = make_prices(11).assign(is_stale=False)
    day = prices["session_date_ny"].dt.date
    base = prices[prices["symbol"] == "XYZ"]
    late = base[base["session_date_ny"] >= pd.Timestamp("2019-06-01")].assign(symbol="LATE")
    early = base[base["session_date_ny"] <= pd.Timestamp("2020-06-30")].assign(symbol="EARLY")
    stale = base.assign(symbol="STALE")
    stale.loc[stale["session_date_ny"] > pd.Timestamp("2020-12-01"), "is_stale"] = True
    prices = pd.concat([prices, late, early, stale], ignore_index=True)
    assert (day <= DEV_DATA_END).any()

    report, trades = coverage_study(prices)

    reasons = {i["symbol"]: i["reason"] for i in report["insufficient_coverage"]}
    assert reasons == {"LATE": "late_start", "EARLY": "early_end", "STALE": "early_end"}
    assert not set(trades["symbol"]) & set(reasons)
    cell = report["evaluation"]["etfs"]["ma50_break"]
    assert {e["symbol"] for e in cell["excluded"]} >= set(reasons)
    assert cell["eligible_share"] <= 2 / 5
    assert not cell["eligible_ok"]
    forced = trades[trades["forced_dev_end"]]
    last_dev = pd.Timestamp(DEV_DATA_END)
    assert (pd.to_datetime(forced["exit_fill_session"]) == last_dev).all()


def test_gap_does_not_leak_into_ma50_used_by_the_study() -> None:
    prices = make_prices(12)
    gapped = prices.drop(index=prices.index[(prices["symbol"] == "XYZ")][[100, 300]])
    full = coverage_study(prices, ("SPY", "XYZ"))[1]
    holed = coverage_study(gapped, ("SPY", "XYZ"))[1]
    # a missing bar makes the windows spanning it unavailable, so histories differ
    assert not full.equals(holed)
    assert not holed.empty


def test_late_revision_survives_study_preparation():
    from quant_system.domain.clocks import NyseSessionClock
    from quant_system.features.point_in_time import build_point_in_time_features
    from quant_system.features.session_bars import mask_gap_features

    prices = make_prices(7)
    prices = pd.concat(
        [prices, prices.query("symbol == 'SPY'").assign(symbol="QQQ")], ignore_index=True
    )
    clock = NyseSessionClock()
    prices["available_at_utc"] = pd.to_datetime(
        prices["session_date_ny"].dt.date.map(clock.available_at_utc), utc=True
    )
    prices["fetched_at_utc"] = prices["available_at_utc"]
    xyz = prices.query("symbol == 'XYZ'")
    t = xyz.iloc[110]["session_date_ny"]
    revision = xyz.iloc[[90]].copy()
    revision[["open", "high", "low", "close"]] *= 1.5
    revision["available_at_utc"] = clock.available_at_utc(t.date())
    revision["fetched_at_utc"] = revision["available_at_utc"]

    features = build_point_in_time_features(
        pd.concat([prices, revision], ignore_index=True), benchmark_symbol="SPY"
    )
    part = features.query("symbol == 'XYZ'")
    sessions = _calendar(part["session_date_ny"].min().date(), t.date())
    # the study keeps the point-in-time values (no recompute from revised-away closes)
    prepared = mask_gap_features(align_to_sessions(part, sessions))
    expected = part.loc[part["session_date_ny"] == t, "ma50"].item()
    actual = prepared.loc[prepared["session_date_ny"] == t, "ma50"].item()
    assert actual == pytest.approx(expected)


def test_time_in_market_excludes_exit_open_session():
    frame, sessions = bars([100.0] * 12, [101.0] * 12)
    params = replace(PARAMS, entry_end=sessions[1].date(), data_end=sessions[-1].date())
    item, trades = study_symbol("XYZ", align_to_sessions(frame, sessions), params, "snap")
    trade = next(t for t in trades if t["rule"] == "hold_5")
    assert trade["held_sessions"] == 5
    assert item.in_market["hold_5"] == pytest.approx(5 / 11)
