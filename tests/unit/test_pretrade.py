"""Pre-trade check: limits, share count, signal validity and the printed commands."""
# ruff: noqa: RUF001

import shlex
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from test_portfolio_risk import (
    CLOCK,
    HIGH,
    LOW,
    MID,
    NONE,
    SESSION,
    SESSIONS,
    STRATEGY,
    TIERS,
    UNIVERSE,
    bar,
    journal,
    run,
    seed,
)
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.decision import portfolio_risk, pretrade, trend_scan
from quant_system.decision.journal import reconstruct_open_positions
from quant_system.decision.portfolio_risk import leverage_map, load_risk_limits
from quant_system.settings import get_settings
from quant_system.storage.events import ManualEarnings
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.universe.config import resolve_signal_etf

LIMITS = load_risk_limits(Path("configs/portfolio/risk_limits.yaml"))
CONFIG = pretrade.load_pretrade_config(Path("configs/portfolio/pretrade.yaml"))
CAPS = pretrade.product_caps(CONFIG, UNIVERSE)
NOW = datetime(2026, 11, 22, 15, tzinfo=UTC)  # the Sunday after SESSION
SYMBOLS = ("SPY", "QQQ", "SOXX", "MU", "MUU", "AAA", "TQQQ", "SOXL", "SGOV")
NAMES = pretrade.CHECK_NAMES


@pytest.fixture(autouse=True)
def listed(monkeypatch):
    monkeypatch.setattr(
        pretrade, "scan_universe", lambda *a, **k: {"AAA", "ZZZ", "SQQQ", "MU", "QQQ", "SOXX"}
    )


def holding(symbol, value, underlying=None, multiplier=1.0):
    return {
        "symbol": symbol,
        "market_value": value,
        "underlying": underlying or symbol,
        "multiplier": multiplier,
    }


def size(symbol, *, rows=(), cash=100_000.0, price=100.0, risk=5.0, under=None, multiplier=1.0,
         limits=LIMITS, config=CONFIG):  # fmt: skip
    new = {"symbol": symbol, "underlying": under or symbol, "multiplier": multiplier}
    return pretrade.max_shares(
        price=price, per_share_risk=risk, new=new, rows=list(rows), cash=cash, limits=limits,
        config=config, caps=CAPS,
    )  # fmt: skip


def test_each_limit_can_bind_and_exactly_at_a_limit_is_allowed() -> None:
    assert size("AAA") == (100, "单笔风险")  # 500 / 5
    assert size("AAA", risk=1.0) == (150, "单只上限")  # exactly 15%
    held = [holding("BBB", 14_000.0), holding("CCC", 14_000.0), holding("DDD", 14_000.0)]
    assert size("AAA", rows=held, cash=58_000.0, risk=1.0) == (80, "最低现金")
    # float error: three 0.1-ish pieces adding up to exactly the limit are not over it
    assert not pretrade.breaches(
        [holding("AAA", 15_000.000000000002)], 85_000.0, LIMITS, CONFIG, CAPS
    )
    assert pretrade.breaches([holding("AAA", 15_001.0)], 84_999.0, LIMITS, CONFIG, CAPS)


def test_product_group_and_exposure_caps() -> None:
    soxl = dict(under="SOXX", multiplier=3.0, price=10.0, risk=0.1)
    assert size("SOXL", **soxl) == (200, "该产品上限")  # 2%
    assert size("TQQQ", under="QQQ", multiplier=3.0, price=10.0, risk=0.1)[0] == 350
    muu = [holding("MUU", 1_500.0, "MU", 2.0)]
    assert size("SOXL", rows=muu, cash=98_500.0, **soxl) == (150, "半导体杠杆合计上限")
    total = [holding("TQQQ", 3_500.0, "QQQ", 3.0), holding("TSLL", 1_500.0, "TSLA", 2.0),
             holding("AAPU", 1_500.0, "AAPL", 2.0)]  # fmt: skip
    assert size("SOXL", rows=total, cash=93_500.0, **soxl) == (150, "杠杆产品合计上限")
    mu = [holding("MU", 15_000.0), holding("MUU", 1_000.0, "MU", 2.0)]
    assert size("MUU", rows=mu, cash=84_000.0, under="MU", multiplier=2.0, price=10.0,
                risk=0.1) == (50, "该产品上限")  # fmt: skip
    wide = CONFIG.model_copy(update={"single_stock_2x_cap": 0.15})
    caps = dict(CAPS, MUU=0.15)
    new = {"symbol": "MUU", "underlying": "MU", "multiplier": 2.0}
    assert pretrade.max_shares(
        price=10.0, per_share_risk=0.01, new=new, rows=mu[:1], cash=85_000.0, limits=LIMITS,
        config=wide, caps=caps,
    ) == (250, "单一标的敞口上限")  # fmt: skip


def test_zero_shares_stock_count_and_cash_etfs() -> None:
    assert size("AAA", price=30_000.0, risk=600.0)[0] == 0
    assert size("AAA", risk=0.0)[0] == 0
    six = [holding(f"S{i}", 1_000.0) for i in range(6)]
    assert size("AAA", rows=six, cash=94_000.0) == (0, "普通股票持股数")
    assert size("AAA", rows=six[:5], cash=95_000.0)[0] == 100  # the sixth is allowed
    # SGOV is cash: 80% of it breaks nothing, is not a holding, and funds the minimum cash
    sgov = [*six[:5], holding("SGOV", 80_000.0)]
    assert size("AAA", rows=sgov, cash=15_000.0)[0] == 100
    assert not pretrade.breaches(sgov, 15_000.0, LIMITS, CONFIG, CAPS)
    over = [holding("BBB", 20_000.0)]
    assert size("AAA", rows=over, cash=80_000.0)[0] == 0


def test_null_or_missing_settings_are_listed() -> None:
    stock = [holding("AAA", 0.0)]
    assert not pretrade.missing_settings(stock, LIMITS, CONFIG, CAPS)
    nothing = pretrade.missing_settings(stock, type(LIMITS)(), pretrade.PretradeConfig(), {})
    assert len(nothing) == 7
    qld = [holding("QLD", 0.0, "QQQ", 2.0), holding("USD", 0.0, "SOXX", 2.0)]
    assert pretrade.missing_settings(qld, LIMITS, CONFIG, CAPS) == [
        "pretrade.product_caps.QLD",
        "pretrade.product_caps.USD",
    ]
    empty = CONFIG.model_copy(update={"semiconductor_leveraged": pretrade.SemiconductorGroup()})
    assert len(pretrade.missing_settings(qld[:1], LIMITS, empty, {"QLD": 0.01})) == 2
    assert CAPS["SNDU"] == CAPS["MUU"] == 0.015 and CAPS["SOXL"] == 0.02
    with pytest.raises(ValueError):
        pretrade.PretradeConfig(extra=1)


def test_every_semiconductor_leveraged_product_is_in_the_group() -> None:
    mapping, _ = leverage_map(UNIVERSE, LIMITS)
    sectors = {p.underlying_symbol: p.sector_etf for p in UNIVERSE.pairs}
    group = set(CONFIG.semiconductor_leveraged.underlyings)
    for product, (underlying, _) in mapping.items():
        if sectors.get(underlying) == "SOXX" or resolve_signal_etf(underlying, None) == "SOXX":
            assert underlying in group, product
    assert {"SOXX", "MU", "SNDK"} <= group


def test_cash_etfs_in_the_risk_report(tmp_path) -> None:
    repo = seed(tmp_path, symbols=("SPY", "QQQ", "SOXX", "SGOV"))
    ops = journal(tmp_path, [("SGOV", 800, 100.0, datetime(2026, 10, 1, 15, tzinfo=UTC))])
    report = run(tmp_path, repo, ops, LIMITS, cash=20_000.0)
    assert report["status"] == "SUCCESS" and report["violations"] == []
    assert report["underlying_exposure"] == [] and report["assumed_1x"] == []
    assert report["summary"]["cash_pct"] == 1.0
    assert report["stress_tests"][0]["total_loss"] == 0


def entry(symbol, *, status="ACTIONABLE", stop=95.0, reason=""):
    return {
        "symbol": symbol, "trigger": "pivot", "status": status, "reason": reason, "S": stop,
        "signal_close": 100.0, "abandon_above": 103.0,
    }  # fmt: skip


def stub(monkeypatch, *entries, signal_session=SESSION, dropped=None):
    def fake(*, as_of, symbols, **_):
        rows = [e for e in entries if e["symbol"] in symbols and as_of == signal_session]
        return {
            "status": "COMPLETED", "blocked_reasons": [], "dropped": dropped or {},
            "entries": rows, "index": {"entries": []}, "rule_version": "v1",
        }  # fmt: skip

    monkeypatch.setattr(pretrade, "run_trend_scan", fake)


def log_signal(ops, symbol, stop, session=SESSION):
    with OperationsRegistry(ops) as registry:
        return registry.append_signal_log(
            strategy="trend_pullback", symbol=symbol, signal_kind="entry", event_code="pivot",
            signal_session=session, available_at_utc=CLOCK.available_at_utc(session),
            data_cutoff_utc=CLOCK.available_at_utc(session), rule_version="v1",
            payload={"S": stop},
        )[0]  # fmt: skip


def check(tmp_path, symbol="AAA", *, repo=None, fills=(), cash=100_000.0, price=None,
          now=NOW, limits=LIMITS, config=CONFIG, tiers=None):  # fmt: skip
    repo = repo or seed(tmp_path, symbols=SYMBOLS)
    ops = tmp_path / "ops.sqlite"
    if fills:
        journal(tmp_path, [(*f, datetime(2026, 10, 1, 15, tzinfo=UTC)) for f in fills])
    return pretrade.run_pretrade_check(
        repository=repo, database_path=tmp_path / "analytics.duckdb",
        operations_database_path=ops, symbol=symbol, price=price, limits=limits, config=config,
        leverage_universe=UNIVERSE, strategy_config=STRATEGY, universe_paths=(),
        portfolio_cash=cash, portfolio_cash_as_of=SESSION if cash is not None else None, now=now,
        tiers=tiers,
    )  # fmt: skip


def failed(result):
    return {number for number, (_, found) in enumerate(result["checks"], 1) if found}


def test_stock_passes_with_and_without_a_record(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    repo = seed(tmp_path, symbols=SYMBOLS)

    bare = check(tmp_path, repo=repo)

    assert bare["passed"] and failed(bare) == set()
    assert bare["shares"] == 100 and bare["shares_at_abandon"] == 62  # 500 / 8 at 103
    assert "--signal-id" not in bare["command"] and "--stop-price 95.00" in bare["command"]
    text = pretrade.render_pretrade(bare)
    for part in (
        "没有当日记录",
        "不表示建议买入",
        "财报日未知",
        "次日开盘高于 103.00 或不高于 95.00",
    ):
        assert part in text
    log_id = log_signal(tmp_path / "ops.sqlite", "AAA", 95.0)
    assert f"--signal-id {log_id}" in check(tmp_path, repo=repo)["command"]


@pytest.mark.parametrize(("drift", "ok"), [(0.004, True), (0.006, False)])
def test_logged_stop_drift(tmp_path, monkeypatch, drift, ok) -> None:
    stub(monkeypatch, entry("AAA"))
    log_signal(tmp_path / "ops.sqlite", "AAA", 95.0 / (1 + drift))
    result = check(tmp_path)
    assert result["passed"] is ok
    if not ok:
        assert "95.00" in pretrade.render_pretrade(result) and "94.43" in str(result["checks"])


def test_each_check_fails_and_all_are_listed(tmp_path, monkeypatch) -> None:
    repo = seed(tmp_path, symbols=SYMBOLS)
    stub(monkeypatch, entry("AAA", status="BLOCKED", reason="filtered:regime_red"))
    red = check(tmp_path, repo=repo)
    assert failed(red) == {2} and red["command"] is None and red["abandon_above"] == 103.0
    stub(monkeypatch)
    assert failed(check(tmp_path, repo=repo)) == {2, 3, 6}
    stub(monkeypatch, entry("AAA"))
    assert failed(check(tmp_path, repo=repo, price=103.5)) == {3}
    assert failed(check(tmp_path, repo=repo, price=103.0)) == set()  # at the abandon line
    assert failed(check(tmp_path, repo=repo, price=95.0)) == {3, 6}
    assert failed(check(tmp_path, repo=repo, cash=None)) == {1, 5, 6, 7}
    unset = check(tmp_path, repo=repo, limits=type(LIMITS)())
    assert failed(unset) == {5, 6} and "risk_limits.min_cash_pct" in str(unset["checks"])
    stub(monkeypatch, entry("AAA"), dropped={"AAA": ["price_unavailable:AAA"]})
    assert failed(check(tmp_path, repo=repo)) == {1}
    stub(monkeypatch, entry("ZZZ"))
    assert 1 in failed(check(tmp_path, "ZZZ", repo=repo))  # no price at all
    stub(monkeypatch, entry("AAA"))
    assert failed(check(tmp_path, repo=repo, fills=[("AAA", 10, 100.0)], cash=100_000.0)) == {4}


def test_holding_sgov_still_passes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    result = check(tmp_path, fills=[("SGOV", 500, 100.0)], cash=50_000.0)
    assert result["passed"] and result["shares"] > 0


def test_leveraged_product_uses_the_underlying(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("SOXX"))
    repo = seed(tmp_path, symbols=SYMBOLS)

    unlogged = check(tmp_path, "SOXL", repo=repo)
    assert failed(unlogged) == {2} and unlogged["command"] is None

    log_id = log_signal(tmp_path / "ops.sqlite", "SOXX", 95.0)
    # the product trades below S: its own price is never compared with S or the abandon line
    result = check(tmp_path, "SOXL", repo=repo, price=90.0)
    assert result["passed"], result["checks"]
    # risk per share 90 * 3 * 5% = 13.5 -> 37; the 2% product cap allows 22
    assert result["shares"] == 22 and result["binding"] == "该产品上限"
    loose = CONFIG.model_copy(update={"product_caps": {"SOXL": 1.0}})
    wide = LIMITS.model_copy(
        update={"max_leveraged_product_pct": 1.0, "max_underlying_exposure_pct": 1.0}
    )
    loose = loose.model_copy(
        update={"semiconductor_leveraged": CONFIG.semiconductor_leveraged.model_copy(
            update={"max_pct": 1.0})}
    )  # fmt: skip
    uncapped = check(tmp_path, "SOXL", repo=repo, price=90.0, limits=wide, config=loose)
    assert uncapped["shares"] == 37
    assert "标的开盘高于 103.00 或不高于 95.00，今天不买" in pretrade.render_pretrade(result)
    assert "--stop-price" not in result["command"] and log_id in result["command"]


def test_signal_stays_valid_until_the_next_session_completes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    repo = seed(tmp_path, symbols=SYMBOLS)
    monday = CLOCK.session_open_utc(date(2026, 11, 23)) + timedelta(hours=1)
    assert check(tmp_path, repo=repo, now=NOW)["passed"]  # weekend
    assert check(tmp_path, repo=repo, now=monday)["passed"]
    later = check(tmp_path, repo=repo, now=CLOCK.available_at_utc(date(2026, 11, 23)))
    assert later["session"] == "2026-11-23" and {1, 2} <= failed(later)
    # holiday: Thanksgiving 2026-11-26 still uses the 25th's signal
    stub(monkeypatch, entry("AAA"), signal_session=date(2026, 11, 25))
    extra = [
        bar(s, d, 100.0)
        for s in ("SPY", "QQQ", "SOXX", "AAA")
        for d in (date(2026, 11, 23), date(2026, 11, 24), date(2026, 11, 25))
    ]
    repo = seed(tmp_path / "h", symbols=SYMBOLS, extra=extra)
    holiday = check(tmp_path, repo=repo, now=datetime(2026, 11, 26, 16, tzinfo=UTC))
    assert holiday["session"] == "2026-11-25" and holiday["passed"], holiday["checks"]


def test_real_scan_signal_expires(tmp_path, monkeypatch) -> None:
    from test_trend_pullback_smoke import bars as trend_bars
    from test_trend_scan_smoke import END, scan, store

    monkeypatch.setattr(trend_scan, "daily_stock_themes", lambda *a, **k: {"AAA": None})
    monkeypatch.setattr(pretrade, "scan_universe", trend_scan.scan_universe)
    full = store(tmp_path / "full", trend_bars())
    sessions = [d.date() for d in CLOCK.calendar.sessions_in_range("2026-04-01", END)]
    day = next(
        d for d in reversed(sessions[:-1])
        if any(e["status"] == "ACTIONABLE" for e in scan(full, d)["entries"])
    )  # fmt: skip
    env = store(tmp_path / "cut", [b for b in trend_bars() if b.session_date <= day])
    following = CLOCK.next_session(day)

    def real(now):
        return pretrade.run_pretrade_check(
            **env, operations_database_path=tmp_path / "ops.sqlite", symbol="AAA", price=None,
            limits=LIMITS, config=CONFIG, leverage_universe=UNIVERSE, strategy_config=STRATEGY,
            universe_paths=(), portfolio_cash=100_000.0, portfolio_cash_as_of=day, now=now,
        )  # fmt: skip

    during = real(CLOCK.session_open_utc(following) + timedelta(hours=1))
    assert during["session"] == day.isoformat() and not during["checks"][1][1]
    assert real(CLOCK.available_at_utc(following))["checks"][1][1]


def test_cli_prints_a_runnable_command_and_records_a_skip(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    repo = seed(tmp_path, symbols=SYMBOLS)
    ops = tmp_path / "data" / "db" / "operations.sqlite"
    ops.parent.mkdir(parents=True)
    log_id = log_signal(ops, "AAA", 95.0)
    monkeypatch.setenv("QUANT_DATA_DIR", str(repo.data_root))
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH", "100000")
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH_AS_OF", SESSION.isoformat())
    monkeypatch.setattr(
        "quant_system.cli.run_pretrade_check",
        lambda **kwargs: pretrade.run_pretrade_check(**kwargs, now=NOW),
    )
    get_settings.cache_clear()
    runner = CliRunner()
    try:
        passed = runner.invoke(app, ["trade", "check", "--symbol", "aaa"])
        assert passed.exit_code == 0, passed.output
        assert "财报日未知，请自己查" in passed.output
        report_day = ManualEarnings(date(2099, 1, 5), NOW)
        monkeypatch.setattr("quant_system.cli.load_manual_earnings", lambda *a: (report_day,))
        dated = runner.invoke(app, ["trade", "check", "--symbol", "AAA"])
        assert dated.exit_code == 0 and "财报日：2099-01-05" in dated.output
        monkeypatch.setattr("quant_system.cli.load_manual_earnings", lambda *a: 1 / 0)
        broken = runner.invoke(app, ["trade", "check", "--symbol", "AAA"])
        assert broken.exit_code == 0 and "财报日未知" in broken.output
        assert not list((tmp_path / "data").rglob("*.md"))
        failed_run = runner.invoke(app, ["trade", "check", "--symbol", "AAA", "--price", "110"])
        assert failed_run.exit_code == 2
        skipped = runner.invoke(app, ["trade", "check", "--symbol", "AAA", "--skip", "太贵"])
        assert skipped.exit_code == 0, skipped.output
        line = next(x for x in passed.output.splitlines() if x.startswith("quant journal"))
        line = line.replace("成交股数", "10").replace("成交价", "101")
        line = line.replace("成交时间UTC", "2026-11-23T15:00:00+00:00")
        added = runner.invoke(app, shlex.split(line)[1:])
        assert added.exit_code == 0, added.output
    finally:
        get_settings.cache_clear()
    with OperationsRegistry(ops) as registry:
        (decision,) = registry.manual_decisions()
        (fill,) = registry.manual_fills()
    assert (decision["action"], decision["reason"], decision["signal_id"]) == (
        "SKIP", "太贵", log_id,
    )  # fmt: skip
    assert decision["decision_session"] == SESSION.isoformat()
    assert (fill["signal_id"], fill["stop_price"], fill["strategy"]) == (
        log_id, 95.0, "trend_pullback",
    )  # fmt: skip


def test_a_future_cash_date_never_passes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    repo = seed(tmp_path, symbols=SYMBOLS)
    result = pretrade.run_pretrade_check(
        repository=repo, database_path=tmp_path / "analytics.duckdb",
        operations_database_path=tmp_path / "ops.sqlite", symbol="AAA", price=None,
        limits=LIMITS, config=CONFIG, leverage_universe=UNIVERSE, strategy_config=STRATEGY,
        universe_paths=(), portfolio_cash=100_000.0, portfolio_cash_as_of=date(2027, 11, 19),
        now=NOW,
    )  # fmt: skip
    assert 1 in failed(result) and result["shares"] is None and not result["passed"]
    assert "晚于今天" in str(result["checks"])


def test_leveraged_price_far_from_the_close_fails(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("SOXX"))
    log_signal(tmp_path / "ops.sqlite", "SOXX", 95.0)
    repo = seed(tmp_path, symbols=SYMBOLS)  # SOXL closes at 100
    assert check(tmp_path, "SOXL", repo=repo, price=120.0)["passed"]
    far = check(tmp_path, "SOXL", repo=repo, price=79.0)
    assert failed(far) == {3} and "79.00" in str(far["checks"]) and "100.00" in str(far["checks"])


def test_only_listed_and_non_inverse_symbols_pass(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"), entry("SQQQ"))
    repo = seed(tmp_path, symbols=(*SYMBOLS, "SQQQ"))
    inverse = check(tmp_path, "SQQQ", repo=repo)
    assert failed(inverse) == {2} and "反向产品，不支持" in str(inverse["checks"])
    monkeypatch.setattr(pretrade, "scan_universe", lambda *a, **k: set())
    unlisted = check(tmp_path, repo=repo)
    assert failed(unlisted) == {2} and "不在扫描名单里" in str(unlisted["checks"])
    assert {"SQQQ", "SOXS", "NVDS"} <= set(CONFIG.inverse_products)


def test_semiconductor_underlyings_are_uppercased_and_empty_is_unconfigured() -> None:
    assert pretrade.SemiconductorGroup(underlyings=["mu"]).underlyings == ("MU",)
    assert pretrade.SemiconductorGroup(underlyings=[]).underlyings is None


def test_skip_needs_a_trigger(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    repo = seed(tmp_path, symbols=SYMBOLS)
    monkeypatch.setenv("QUANT_DATA_DIR", str(repo.data_root))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["trade", "check", "--symbol", "AAA", "--skip", "x"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 2 and "不记录" in result.output
    with OperationsRegistry(repo.data_root / "db" / "operations.sqlite") as registry:
        assert registry.manual_decisions() == []


@pytest.mark.parametrize("payload", ["[95.0]", "not json", '{"S": "95"}'])
def test_unusable_logged_payload_fails_without_crashing(tmp_path, monkeypatch, payload) -> None:
    stub(monkeypatch, entry("AAA"))
    record = {
        "log_id": "x", "signal_kind": "entry", "event_code": "pivot", "rule_version": "v1",
        "payload_json": payload,
    }  # fmt: skip
    monkeypatch.setattr(OperationsRegistry, "signal_log", lambda self, **_: [record])
    assert failed(check(tmp_path)) == {2}


def test_unchecked_signal_is_not_reported_as_no_entry(tmp_path, monkeypatch) -> None:
    repo = seed(tmp_path, symbols=SYMBOLS)
    stub(monkeypatch, dropped={"AAA": ["price_unavailable:AAA"]})
    result = check(tmp_path, repo=repo)
    assert 2 in failed(result)
    assert dict(result["checks"])["今天有可买的买点"] == [
        f"无法判断 AAA 在 {result['session']} 有没有买点"
    ]


# --- risk tiers ---

def held_row(symbol, value, *, core=False, loose=False, close=100.0):
    return holding(symbol, value) | {"core": core, "loose": loose, "close": close}


def tsize(tier, *, rows=(), cash=100_000.0, risk=5.0, loose=False, symbol="AAA", under=None,
          multiplier=1.0, limits=LIMITS):  # fmt: skip
    new = {"symbol": symbol, "underlying": under or symbol, "multiplier": multiplier}
    if loose:
        new["loose"] = True
    return pretrade.max_shares(
        price=100.0, per_share_risk=risk, new=new, rows=list(rows), cash=cash, limits=limits,
        config=CONFIG, caps=CAPS, tier=getattr(TIERS.tiers, tier),
    )  # fmt: skip


@pytest.mark.parametrize(("tier", "cap", "names"), [("low", 25, 3), ("mid", 50, 6),
                                                     ("high", 30, 8)])  # fmt: skip
def test_tier_stock_cap_and_names(tier, cap, names) -> None:
    rows = [held_row("BBB", (cap - 5) * 1_000.0)]
    wide = LIMITS.model_copy(
        update={"max_single_position_pct": 1.0, "max_underlying_exposure_pct": 1.0}
    )
    # 50% cash is no longer required; the sleeve cap replaces it
    assert tsize(tier, rows=rows, cash=(105 - cap) * 1_000.0, risk=1.0, limits=wide) == (
        50, "个股合计上限",
    )  # fmt: skip
    full = [held_row(f"S{i}", 100.0) for i in range(names)]
    assert tsize(tier, rows=full, cash=100_000.0 - 100 * names) == (0, "个股持股数")
    assert tsize(tier, rows=full[1:], cash=100_100.0 - 100 * names)[0] > 0
    over = [held_row(s, 10_000.0) for s in ("BBB", "CCC", "DDD", "EEE", "FFF")]
    over.append(held_row("GGG", 1_000.0))
    assert tsize(tier, rows=over, cash=49_000.0)[1].startswith("现在已超限")


def test_tier_risk_per_trade_loose_total_and_loose_breach() -> None:
    assert tsize("high", risk=10.0) == (50, "单笔风险")  # 0.5%
    assert tsize("high", risk=10.0, loose=True) == (25, "单笔风险")  # 0.25%
    used = [held_row("BBB", 9_000.0, loose=True)]
    assert tsize("high", rows=used, cash=91_000.0, risk=1.0, loose=True) == (
        10, "放宽买点合计上限",
    )  # fmt: skip
    over = [held_row("BBB", 11_000.0, loose=True)]
    assert tsize("high", rows=over, cash=89_000.0, loose=True)[1] == (
        "现在已超限：放宽买点合计上限"
    )
    assert tsize("high", rows=over, cash=89_000.0) == (100, "单笔风险")
    assert tsize("mid", rows=over, cash=89_000.0) == (100, "单笔风险")  # no loose total there


def test_core_is_unlimited_and_leaves_underlying_room() -> None:
    core = [held_row("QQQ", 100_000.0, core=True)]
    assert not pretrade.breaches(core, 0.0, LIMITS, CONFIG, CAPS, TIERS.tiers.high)
    assert tsize("high", rows=core, cash=0.0, symbol="TQQQ", under="QQQ", multiplier=3.0,
                 risk=0.1) == (35, "该产品上限")  # fmt: skip
    # money is cash, cash ETFs and core: even a 100% sleeve cap never asks for more
    rows = [held_row("QQQ", 3_000.0, core=True), held_row("SGOV", 2_000.0),
            held_row("BBB", 95_000.0)]  # fmt: skip
    wide = LIMITS.model_copy(
        update={"max_single_position_pct": 1.0, "max_underlying_exposure_pct": 1.0}
    )
    tier = TIERS.tiers.high.model_copy(
        update={"stock_cap": 1.0, "strict_risk_per_trade": 0.02}
    )
    new = {"symbol": "AAA", "underlying": "AAA", "multiplier": 1.0}
    assert pretrade.max_shares(
        price=100.0, per_share_risk=0.1, new=new, rows=rows, cash=0.0,
        limits=wide, config=CONFIG,
        caps=CAPS, tier=tier,
    )[0] == 50  # fmt: skip


@pytest.mark.parametrize(("cash", "amount"), [(1_000.0, 9_000.0), (-500.0, 4_000.0),
                                              (20_000.0, 5_000.0), (0.0, 10_000.0)])  # fmt: skip
def test_funding_order_and_split(cash, amount) -> None:
    rows = [held_row("SPY", 30_000.0, core=True, close=700.0),
            held_row("SGOV", 10_000.0, close=100.0), held_row("BBB", 5_000.0)]  # fmt: skip
    for tier in ("low", "mid", "high"):
        paid = pretrade._funding(amount, rows, cash, tier)
        assert cash + sum(x["value"] for x in paid["sell"]) - amount >= -1e-6
        assert all(x["symbol"] != "BBB" for x in paid["sell"])
    mid = pretrade._funding(9_000.0, rows, 1_000.0, "mid")
    assert mid == {"cash": 1_000.0, "sell": [{"symbol": "SGOV", "value": 8_000.0, "shares": 80}]}
    deep = pretrade._funding(15_000.0, rows, 1_000.0, "high")["sell"]
    assert [(x["symbol"], x["shares"]) for x in deep] == [("SGOV", 100), ("SPY", 6)]
    # low: core 30k against a 20k cash side (cash 10k, SGOV 10k)
    low = pretrade._funding(20_000.0, rows, 10_000.0, "low")
    assert low["cash"] == 8_000.0
    assert low["sell"] == [{"symbol": "SPY", "value": 12_600.0, "shares": 18}]


def record(tmp_path, symbol, quantity=10, *, strategy=None, signal_id=None):
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        registry.record_manual_fill(
            symbol=symbol, side="BUY", quantity=quantity, price=100.0, strategy=strategy,
            signal_id=signal_id, fill_time_utc=datetime(2026, 10, 1, 15, tzinfo=UTC),
        )  # fmt: skip


def gated(symbol, gate, **kwargs):
    return entry(symbol, **kwargs) | {"gate": gate, "rule_version": f"v-{gate}"}


def log_gated(ops, symbol, gate, *, version=None, payload_gate=True, decision="accepted"):
    with OperationsRegistry(ops) as registry:
        return registry.append_signal_log(
            strategy="trend_pullback", symbol=symbol, signal_kind="entry", event_code="pivot",
            signal_session=SESSION, available_at_utc=CLOCK.available_at_utc(SESSION),
            data_cutoff_utc=CLOCK.available_at_utc(SESSION),
            rule_version=version or f"v-{gate}",
            payload={"S": 95.0, "decision": decision}
            | ({"gate": gate} if payload_gate else {}),
        )[0]  # fmt: skip


def test_no_tier_keeps_today_output(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    repo = seed(tmp_path, symbols=SYMBOLS)
    record(tmp_path, "QQQ", 200, strategy="core")
    kwargs = dict(
        repository=repo, database_path=tmp_path / "analytics.duckdb",
        operations_database_path=tmp_path / "ops.sqlite", limits=LIMITS,
        leverage_universe=UNIVERSE, strategy_config=STRATEGY, portfolio_cash=80_000.0,
        portfolio_cash_as_of=SESSION, now=NOW,
    )  # fmt: skip
    report = portfolio_risk.run_portfolio_risk_workflow(**kwargs, tiers=NONE, run_id=uuid4())
    assert {v["rule"] for v in report["violations"]} == {"max_single_position_pct"}
    assert "active_tier" not in report and "core" not in report["positions"][0]
    same = portfolio_risk.run_portfolio_risk_workflow(**kwargs, run_id=UUID(report["run_id"]))
    assert same == report
    result = check(tmp_path, repo=repo, cash=80_000.0, tiers=NONE)
    assert not {"active_tier", "gate", "funding"} & set(result)
    assert result == check(tmp_path, repo=repo, cash=80_000.0)
    assert "档位" not in pretrade.render_pretrade(result)


def test_risk_report_marks_core_and_loose(tmp_path) -> None:
    ops = tmp_path / "ops.sqlite"
    current = trend_scan.rule_version()
    old = log_gated(ops, "AAA", "strict", version=current, payload_gate=False)
    stale = log_gated(ops, "MU", "strict", version="older", payload_gate=False)
    record(tmp_path, "SPY", 1000, strategy="core")
    record(tmp_path, "AAA", 10, strategy="trend_pullback", signal_id=old)
    record(tmp_path, "MU", 1, signal_id=stale)
    record(tmp_path, "QQQ", 200)  # no core tag: an ordinary holding, and no signal
    record(tmp_path, "TQQQ", 1)
    report = run(tmp_path, seed(tmp_path, symbols=SYMBOLS), ops, LIMITS, cash=1_000.0, tiers=HIGH)
    rows = {r["symbol"]: r for r in report["positions"]}
    assert {s for s, r in rows.items() if r["core"]} == {"SPY"}
    assert {s for s, r in rows.items() if r["loose"]} == {"MU", "QQQ"}
    found = {(v["rule"], v["subject"]) for v in report["violations"]}
    assert {("loose_total_cap", None), ("max_single_position_pct", "QQQ")} <= found
    assert ("max_single_position_pct", "SPY") not in found
    assert not any(rule == "min_cash_pct" for rule, _ in found)
    assert report["active_tier"] == "high"
    assert "min_cash_pct" not in report["unconfigured_rules"]


def test_tier_check_strict_and_loose(tmp_path, monkeypatch) -> None:
    repo = seed(tmp_path, symbols=SYMBOLS)
    record(tmp_path, "QQQ", 1000, strategy="core")
    strict_id = log_gated(tmp_path / "ops.sqlite", "AAA", "strict", decision="filtered")
    log_id = log_gated(tmp_path / "ops.sqlite", "AAA", "loose")
    stub(monkeypatch, gated("AAA", "strict", status="BLOCKED", reason="filtered:regime_red"),
         gated("AAA", "loose"))  # fmt: skip

    high = check(tmp_path, repo=repo, cash=0.0, tiers=HIGH)
    assert high["passed"], high["checks"]
    assert (high["gate"], high["shares"]) == ("loose", 50)  # 0.25% of 100k / 5
    assert f"--signal-id {log_id}" in high["command"]
    assert high["funding"] == {
        "cash": 0.0, "sell": [{"symbol": "QQQ", "value": 5_000.0, "shares": 50}],
    }  # fmt: skip
    text = pretrade.render_pretrade(high)
    assert "档位：高；买点：放宽，未见改善" in text and "卖出 QQQ 50 股" in text
    # each row finds its own rules' record, whichever the log returns first
    stub(monkeypatch, gated("AAA", "strict"))
    assert f"--signal-id {strict_id}" in check(tmp_path, repo=repo, cash=0.0, tiers=HIGH)["command"]
    stub(monkeypatch, gated("AAA", "strict", status="BLOCKED", reason="filtered:regime_red"),
         gated("AAA", "loose"))  # fmt: skip
    for tiers in (LOW, MID):
        refused = check(tmp_path, repo=repo, cash=0.0, tiers=tiers)
        assert failed(refused) == {2} and "不能买放宽买点" in str(refused["checks"])


def test_leveraged_refuses_a_loose_only_entry(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, gated("MU", "loose"))
    result = check(tmp_path, "MUU", tiers=HIGH)
    assert 2 in failed(result) and "不能用于杠杆产品" in str(result["checks"])
    assert "没有买点" not in str(result["checks"]) and result["command"] is None


def test_only_accepted_strict_records_of_every_buy_count_as_strict(tmp_path) -> None:
    ops = tmp_path / "ops.sqlite"
    good = log_gated(ops, "AAA", "strict")
    mu = log_gated(ops, "MU", "strict")
    filtered = log_gated(ops, "SOXX", "strict", decision="filtered")
    record(tmp_path, "AAA", 140)  # no id first, then a strict one
    record(tmp_path, "AAA", 1, signal_id=good)
    record(tmp_path, "MU", 1, signal_id=mu)  # strict first, then none
    record(tmp_path, "MU", 1)
    record(tmp_path, "SOXX", 1, signal_id=filtered)
    record(tmp_path, "QQQ", 1, signal_id=good)  # another stock's record
    repo = seed(tmp_path, symbols=SYMBOLS)

    def loose():
        report = run(tmp_path, repo, ops, LIMITS, cash=100_000.0, tiers=HIGH)
        return {r["symbol"] for r in report["positions"] if r["loose"]}

    assert loose() == {"AAA", "MU", "SOXX", "QQQ"}
    with OperationsRegistry(ops) as registry:
        registry.record_manual_fill(
            symbol="AAA", side="SELL", quantity=141, price=100.0,
            fill_time_utc=datetime(2026, 10, 2, 15, tzinfo=UTC),
        )  # fmt: skip
        registry.record_manual_fill(
            symbol="AAA", side="BUY", quantity=1, price=100.0, signal_id=good,
            fill_time_utc=datetime(2026, 10, 5, 15, tzinfo=UTC),
        )  # fmt: skip
        (held,) = [p for p in reconstruct_open_positions(registry.manual_fills())
                   if p.symbol == "AAA"]  # fmt: skip
    assert held.signal_ids == (good,) and "signal_ids" not in held.to_dict()
    assert loose() == {"MU", "SOXX", "QQQ"}


@pytest.mark.parametrize("change", [{"strategy": "buy_the_dip"}, {"signal_kind": "exit"},
                                    {"symbol": "BBB"}])  # fmt: skip
def test_strict_entry_needs_its_own_entry_record(change) -> None:
    good = {
        "strategy": "trend_pullback", "signal_kind": "entry", "symbol": "AAA",
        "rule_version": "v", "payload_json": '{"gate": "strict", "decision": "accepted"}',
    }  # fmt: skip
    assert portfolio_risk._strict_entry(good, "AAA", "v")
    assert not portfolio_risk._strict_entry(good | change, "AAA", "v")


def test_core_needs_an_index_symbol(tmp_path) -> None:
    record(tmp_path, "AAA", 500, strategy="core")
    report = run(tmp_path, seed(tmp_path, symbols=SYMBOLS), tmp_path / "ops.sqlite", LIMITS,
                 cash=1_000.0, tiers=HIGH)  # fmt: skip
    assert not report["positions"][0]["core"]
    assert ("max_single_position_pct", "AAA") in {
        (v["rule"], v["subject"]) for v in report["violations"]
    }


def test_too_many_names_after_a_tier_switch_stops_every_buy() -> None:
    rows = [held_row(f"S{i}", 1_000.0) for i in range(4)]  # fine in mid, over in low
    assert pretrade.breaches(rows, 96_000.0, LIMITS, CONFIG, CAPS, TIERS.tiers.low) == [
        ("max_names", None)
    ]
    assert tsize("low", rows=rows, cash=96_000.0, symbol="TQQQ", under="QQQ",
                 multiplier=3.0) == (0, "现在已超限：个股持股数")  # fmt: skip


def test_core_holdings_use_no_name() -> None:
    rows = [held_row("S0", 100.0), held_row("S1", 100.0),
            held_row("SPY", 40_000.0, core=True), held_row("QQQ", 40_000.0, core=True)]  # fmt: skip
    assert tsize("low", rows=rows, cash=19_800.0)[0] > 0


def test_negative_cash_is_said_in_the_funding(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, gated("AAA", "strict"))
    record(tmp_path, "QQQ", 1000, strategy="core")
    result = check(tmp_path, cash=-500.0, tiers=HIGH)
    assert result["passed"], result["checks"]
    assert result["funding"]["deficit"] == 500.0
    assert "现金为负 500.00，卖出金额已包含补足部分" in pretrade.render_pretrade(result)


LOOSE_NOTE = "按放宽买点计算额度"


@pytest.mark.parametrize(
    ("price", "loose_shares", "strict_shares"),
    [(None, 46, 105), (96.0, 46, 158), (102.0, 37, 75)],  # the close is 100
)
@pytest.mark.parametrize("record_kind", ["none", "filtered", "strict", "loose"])
def test_a_passing_check_never_leads_to_a_new_violation(
    tmp_path, monkeypatch, record_kind, price, loose_shares, strict_shares
) -> None:
    shares = strict_shares if record_kind == "strict" else loose_shares
    repo, ops = seed(tmp_path, symbols=SYMBOLS), tmp_path / "ops.sqlite"
    record(tmp_path, "QQQ", 1000, strategy="core")
    record(tmp_path, "MU", 10)  # no signal: 5,956 of loose use
    gate = "loose" if record_kind == "loose" else "strict"
    if record_kind != "none":
        decision = "filtered" if record_kind == "filtered" else "accepted"
        log_gated(ops, "AAA", gate, decision=decision)
    stub(monkeypatch, gated("AAA", gate))

    def violations(cash):
        report = run(tmp_path, repo, ops, LIMITS, cash=cash, tiers=HIGH)
        return {(v["rule"], v["subject"]) for v in report["violations"]}

    result = check(tmp_path, repo=repo, cash=0.0, price=price, tiers=HIGH)
    assert result["passed"], result["checks"]
    assert (result["gate"], result["shares"]) == (gate, shares)
    assert any(LOOSE_NOTE in n for n in result["notes"]) == (record_kind in ("none", "filtered"))
    before = violations(0.0)
    parts = shlex.split(result["command"])
    signal_id = parts[parts.index("--signal-id") + 1] if "--signal-id" in parts else None
    record(tmp_path, "AAA", result["shares"], strategy="trend_pullback", signal_id=signal_id)
    assert violations(-result["price"] * result["shares"]) <= before


@pytest.mark.parametrize("symbol", ["AAA", "QQQ"])  # an untagged index buy is loose too
def test_no_record_and_no_loose_room_does_not_pass(tmp_path, monkeypatch, symbol) -> None:
    record(tmp_path, "MU", 20)  # over the loose total
    stub(monkeypatch, gated(symbol, "strict"))
    result = check(tmp_path, symbol, tiers=HIGH)
    assert not result["passed"] and "放宽买点合计上限" in str(result["checks"])


@pytest.mark.parametrize("tiers", [LOW, MID])
def test_no_record_changes_nothing_without_a_loose_cap(tmp_path, monkeypatch, tiers) -> None:
    record(tmp_path, "MU", 20)
    stub(monkeypatch, gated("AAA", "strict"))
    result = check(tmp_path, tiers=tiers)
    assert result["passed"], result["checks"]
    assert result["shares"] == 111  # 0.5% of 111,913 / 5
    assert not any(LOOSE_NOTE in n for n in result["notes"])


# --- monthly brake, cooldown and reference stop ---

def trade(tmp_path, symbol, side, quantity, price, when, strategy=None):
    with OperationsRegistry(tmp_path / "ops.sqlite") as registry:
        registry.record_manual_fill(
            symbol=symbol, side=side, quantity=quantity, price=price, fill_time_utc=when,
            strategy=strategy,
        )  # fmt: skip


EARLIER = datetime(2026, 11, 3, 15, tzinfo=UTC)


def lose(tmp_path, amount, *, symbol="BBB", sold=EARLIER, strategy=None):
    """Realize `amount` of loss on 100 shares bought at 100."""
    bought = datetime(2026, 10, 1, 15, tzinfo=UTC)
    trade(tmp_path, symbol, "BUY", 100, 100.0, bought, strategy)
    trade(tmp_path, symbol, "SELL", 100, 100.0 - amount / 100, sold)


def brake(result):
    return dict(result["checks"])["月度亏损和冷静期"]


@pytest.mark.parametrize(("amount", "ok"), [(5_000.0, False), (4_999.0, True)])
def test_monthly_loss_limit_at_and_just_under(tmp_path, monkeypatch, amount, ok) -> None:
    stub(monkeypatch, entry("AAA"))
    lose(tmp_path, amount)
    result = check(tmp_path)  # equity is the 100,000 cash
    assert result["passed"] is ok
    if not ok:
        assert brake(result) == ["本月亏损 5.0%，达到上限 5.0%"]


def test_last_month_core_and_cash_etfs_do_not_count(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    lose(tmp_path, 6_000.0, sold=datetime(2026, 10, 30, 15, tzinfo=UTC))
    lose(tmp_path, 6_000.0, symbol="QQQ", strategy="core")
    lose(tmp_path, 6_000.0, symbol="SGOV")
    assert check(tmp_path)["passed"]


@pytest.mark.parametrize("tiers", [NONE, HIGH])
def test_open_losses_count_gains_do_not_offset_and_core_is_skipped(
    tmp_path, monkeypatch, tiers
) -> None:
    stub(monkeypatch, gated("AAA", "strict"))
    # both close at 100
    trade(tmp_path, "SPY", "BUY", 100, 200.0, EARLIER, "core")
    assert not brake(check(tmp_path, tiers=tiers))
    trade(tmp_path, "MU", "BUY", 10, 1.0, EARLIER)  # a large open gain
    trade(tmp_path, "SOXX", "BUY", 100, 200.0, EARLIER)  # 10,000 open loss
    assert "本月亏损" in brake(check(tmp_path, tiers=tiers))[0]


def test_unset_monthly_limit_never_passes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    unset = CONFIG.model_copy(update={"monthly_loss_limit_pct": None})
    result = check(tmp_path, config=unset)
    assert failed(result) == {5, 6, 7} and "未配置" in brake(result)[0]


@pytest.mark.parametrize(
    ("sold", "price", "cooling"),
    [
        (datetime(2026, 11, 22, 14, tzinfo=UTC), 99.0, True),
        (datetime(2026, 11, 21, 14, tzinfo=UTC), 99.0, False),
        (datetime(2026, 11, 22, 14, tzinfo=UTC), 101.0, False),
        (datetime(2026, 11, 22, 14, tzinfo=UTC), 99.995, False),  # split re-entry rounding
        (datetime(2026, 11, 22, 3, tzinfo=UTC), 99.0, False),  # still the 21st in New York
        (datetime(2026, 11, 23, 15, tzinfo=UTC), 99.0, None),  # dated after today
    ],
)
def test_cooldown_after_a_losing_sale(tmp_path, monkeypatch, sold, price, cooling) -> None:
    stub(monkeypatch, entry("AAA"))
    trade(tmp_path, "BBB", "BUY", 10, 100.0, EARLIER)
    trade(tmp_path, "BBB", "SELL", 10, price, sold)
    result = check(tmp_path)
    if cooling is None:  # the risk report blocks on it
        assert not result["passed"]
        assert any("成交时间晚于现在:BBB" in x for _, found in result["checks"] for x in found)
        assert "今天有亏损卖出，明天再看" in brake(result)
        return
    assert brake(result) == (["今天有亏损卖出，明天再看"] if cooling else [])


def test_a_future_winning_sale_never_passes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    trade(tmp_path, "BBB", "BUY", 10, 100.0, EARLIER)
    trade(tmp_path, "BBB", "SELL", 10, 200.0, datetime(2026, 11, 23, 15, tzinfo=UTC))
    assert not check(tmp_path)["passed"]


def test_risk_report_warnings_reach_the_notes(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    real = pretrade.run_portfolio_risk_workflow

    def warned(**kwargs):
        return real(**kwargs) | {"warnings": ["cash_as_of_stale:2026-11-01"]}

    monkeypatch.setattr(pretrade, "run_portfolio_risk_workflow", warned)
    result = check(tmp_path)
    assert result["passed"]
    assert any("现金日期" in note for note in result["notes"])


def test_cooldown_day_is_new_york(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    lose(tmp_path, 100.0, sold=datetime(2026, 11, 22, 15, tzinfo=UTC))
    later = datetime(2026, 11, 23, 3, tzinfo=UTC)  # still the 22nd in New York
    assert "今天有亏损卖出" in brake(check(tmp_path, now=later))[0]


def test_reference_stop_without_an_entry(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    repo = seed(
        tmp_path,
        symbols=SYMBOLS,
        skip={("AAA", d) for d in SESSIONS},
        extra=[bar("AAA", d, 100.0) for d in SESSIONS],
    )

    result = check(tmp_path, repo=repo)

    # flat bars with high/low one point away give ATR14 = 2
    assert result["manual_stop"] == pytest.approx(100.0 - 3 * 2.0, abs=0.01)
    assert result["manual_shares"] == int(500 // (100.0 - result["manual_stop"]))
    assert not result["passed"] and result["command"] is None
    assert result["S"] is None and result["shares"] is None
    assert result["only_signal_missing"]
    lines = pretrade.render_pretrade(result).splitlines()
    assert "系统外买入，规则没有通过" in lines and "除系统买点外：通过" in lines
    assert f"次日开盘不高于 {result['manual_stop']:,.2f}，就不买" in lines


def test_only_signal_missing_is_false_on_any_other_problem(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    repo = seed(tmp_path, symbols=SYMBOLS)

    def refused(result):
        assert not result["only_signal_missing"] and not result["passed"]
        return pretrade.render_pretrade(result).splitlines()

    zero = check(tmp_path, repo=repo, price=30_000.0)
    assert zero["manual_shares"] == 0 and "除系统买点外：不通过" in refused(zero)
    refused(check(tmp_path, repo=repo, cash=None))
    leveraged = check(tmp_path, "SOXL", repo=repo)
    assert leveraged["manual_stop"] is None
    assert not any("除系统买点外" in line for line in refused(leveraged))
    missing = check(tmp_path, "ZZZ", repo=repo)
    assert missing["manual_stop"] is None and "除系统买点外：不通过" in refused(missing)
    lose(tmp_path, 100.0, sold=NOW)
    refused(check(tmp_path, repo=repo))  # cooling down
    record(tmp_path, "AAA", 1)
    refused(check(tmp_path, repo=repo))  # already held
    stub(monkeypatch, dropped={"AAA": ["price_unavailable:AAA"]})
    refused(check(tmp_path, repo=repo))
    stub(monkeypatch, entry("AAA"))
    assert check(tmp_path, repo=repo)["manual_stop"] is None


def test_a_sale_dated_in_a_later_month_counts(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    lose(tmp_path, 6_000.0, sold=datetime(2026, 12, 1, 15, tzinfo=UTC))
    assert any("本月亏损" in item for item in brake(check(tmp_path)))


def test_add_fill_needs_a_time_of_day(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    args = ["journal", "add-fill", "--symbol", "AAA", "--side", "BUY", "--quantity", "1",
            "--price", "100", "--fill-time"]  # fmt: skip
    try:
        for value in ("2026-12-31", "20261231"):
            refused = CliRunner().invoke(app, [*args, value])
            assert refused.exit_code == 2 and "needs a time" in refused.output
        naive = CliRunner().invoke(app, [*args, "2026-11-20T15:00:00"])
        assert naive.exit_code == 0, naive.output
    finally:
        get_settings.cache_clear()
    with OperationsRegistry(tmp_path / "db" / "operations.sqlite") as registry:
        (fill,) = registry.manual_fills()
    assert fill["fill_time_utc"].startswith("2026-11-20T15:00:00")


def flat(tmp_path, close=100.0, spread=1.0, sessions=SESSIONS, symbols=SYMBOLS):
    """AAA with the same bar every session, so ATR14 is twice the spread."""
    return seed(
        tmp_path,
        symbols=symbols,
        skip={("AAA", d) for d in SESSIONS},
        extra=[
            bar("AAA", d, close).model_copy(
                update={"high": close + spread, "low": close - spread}
            )
            for d in sessions
        ],
    )


def test_a_held_stock_is_more_than_a_missing_signal(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    record(tmp_path, "AAA", 1)
    result = check(tmp_path, repo=flat(tmp_path))
    assert failed(result) == {2, 3, 4, 6} and not result["only_signal_missing"]


def test_zero_reference_shares_alone_is_not_only_the_signal(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    result = check(tmp_path, repo=flat(tmp_path, close=2_000.0, spread=300.0))
    assert result["manual_stop"] == pytest.approx(200.0)
    assert result["manual_shares"] == 0 and failed(result) == {2, 3, 6}
    assert not result["only_signal_missing"]


def test_no_reference_stop_without_fourteen_bars(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    result = check(tmp_path, repo=flat(tmp_path, sessions=SESSIONS[-10:]))
    assert result["manual_stop"] is None and result["manual_shares"] is None


def test_no_reference_stop_while_data_is_unusable(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    result = check(tmp_path, repo=flat(tmp_path), cash=None)
    assert 1 in failed(result) and result["manual_stop"] is None


def test_cash_etf_open_losses_do_not_count(tmp_path, monkeypatch) -> None:
    stub(monkeypatch, entry("AAA"))
    for symbol in ("SGOV", "BIL"):  # both close at 100
        trade(tmp_path, symbol, "BUY", 100, 200.0, EARLIER)
    repo = seed(tmp_path, symbols=(*SYMBOLS, "BIL"))
    result = check(tmp_path, repo=repo)
    assert not failed(result) & {1, 7}


def test_reference_shares_are_sized_and_limited_as_loose(tmp_path, monkeypatch) -> None:
    stub(monkeypatch)
    repo = flat(tmp_path)
    result = check(tmp_path, repo=repo, tiers=HIGH)
    assert result["manual_shares"] == 41  # 0.25% of 100k / 6, not the strict 0.5%
    record(tmp_path, "MU", 20)  # over the loose total
    over = check(tmp_path, repo=repo, tiers=HIGH)
    assert "放宽买点合计上限" in str(dict(over["checks"])["买入后不超限额"])
