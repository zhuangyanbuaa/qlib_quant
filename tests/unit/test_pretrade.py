"""Pre-trade check: limits, share count, signal validity and the printed commands."""
# ruff: noqa: RUF001

import shlex
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from test_portfolio_risk import CLOCK, SESSION, STRATEGY, UNIVERSE, bar, journal, run, seed
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.decision import pretrade, trend_scan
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
    assert len(nothing) == 6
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
          now=NOW, limits=LIMITS, config=CONFIG):  # fmt: skip
    repo = repo or seed(tmp_path, symbols=SYMBOLS)
    ops = tmp_path / "ops.sqlite"
    if fills:
        journal(tmp_path, [(*f, datetime(2026, 10, 1, 15, tzinfo=UTC)) for f in fills])
    return pretrade.run_pretrade_check(
        repository=repo, database_path=tmp_path / "analytics.duckdb",
        operations_database_path=ops, symbol=symbol, price=price, limits=limits, config=config,
        leverage_universe=UNIVERSE, strategy_config=STRATEGY, universe_paths=(),
        portfolio_cash=cash, portfolio_cash_as_of=SESSION if cash is not None else None, now=now,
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
    assert failed(check(tmp_path, repo=repo, cash=None)) == {1, 5, 6}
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
