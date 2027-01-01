# ruff: noqa: RUF001
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pandas as pd
import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.decision.labels import label, tier_lines
from quant_system.decision.portfolio_risk import (
    HISTORY_CALENDAR_DAYS,
    RiskLimits,
    _key_levels,
    leverage_map,
    load_risk_limits,
    render_markdown,
    run_portfolio_risk_workflow,
    tier_block,
    tradable_price_symbols,
)
from quant_system.decision.positions import run_position_check_workflow
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.settings import Settings, get_settings
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.sqlite import OperationsRegistry
from quant_system.strategy.config import RiskTiersConfig, load_buy_the_dip_config
from quant_system.strategy.leverage_overlay import load_leverage_overlay_universe_config

CLOCK = NyseSessionClock()
SESSION = date(2026, 11, 20)
NOW = datetime(2026, 11, 22, 15, tzinfo=UTC)
SESSIONS = [s.date() for s in CLOCK.calendar.sessions_in_range("2025-09-01", SESSION)]
CLOSES = {"MU": 595.64, "MUU": 9.64, "APLD": 11.49}
UNIVERSE = load_leverage_overlay_universe_config(
    Path("configs/universe/leverage_overlay_universe.yaml")
)
STRATEGY = load_buy_the_dip_config(Path("configs/strategy/buy_the_dip.yaml"))


def bar(symbol, session, close, *, split=1.0, fetched=None, flags=(), stale=False):
    available = CLOCK.available_at_utc(session)
    return DailyPrice(
        symbol=symbol,
        session_date_ny=session,
        timestamp_utc=CLOCK.session_close_utc(session),
        open=close,
        high=close + 1,
        low=close - 1,
        close=close,
        volume=1_000_000,
        adjusted=True,
        split_factor=split,
        source="fixture",
        source_version="1",
        available_at_utc=available,
        fetched_at_utc=fetched or available,
        ingestion_run_id=uuid4(),
        quality_flags=flags,
        is_stale=stale,
    )


def seed(tmp_path, *, skip=(), extra=(), symbols=("SPY", "QQQ", "SOXX", *CLOSES)):
    repo = ParquetRepository(tmp_path / "data")
    records = []
    for i, session in enumerate(SESSIONS):
        for symbol in symbols:
            if (symbol, session) in skip:
                continue
            last = session == SESSION
            close = CLOSES.get(symbol, 100.0) if last else 100.0 + i * 0.01
            records.append(bar(symbol, session, close))
    records += list(extra)
    run_id = uuid4()
    repo.write_daily_prices(
        [r.model_copy(update={"ingestion_run_id": run_id}) for r in records], run_id=run_id
    )
    return repo


def journal(tmp_path, fills=None, path=None):
    path = path or tmp_path / "ops.sqlite"
    fills = fills or [
        ("MU", 100, 500.0, datetime(2026, 10, 1, 15, tzinfo=UTC)),
        ("MUU", 1100, 8.0, datetime(2026, 10, 1, 15, tzinfo=UTC)),
        ("APLD", 500, 10.0, datetime(2026, 10, 1, 15, tzinfo=UTC)),
    ]
    with OperationsRegistry(path) as registry:
        for symbol, qty, price, when in fills:
            registry.record_manual_fill(
                symbol=symbol, side="BUY", quantity=qty, price=price, fill_time_utc=when
            )
    return path


def run(
    tmp_path, repo=None, ops=None, limits=None, cash=20000.0, as_of=date(2026, 11, 20), tiers=None
):
    return run_portfolio_risk_workflow(
        repository=repo or seed(tmp_path),
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=ops or journal(tmp_path),
        limits=limits or RiskLimits(),
        leverage_universe=UNIVERSE,
        strategy_config=STRATEGY,
        portfolio_cash=cash,
        portfolio_cash_as_of=as_of,
        now=NOW,
        tiers=tiers,
    )


def test_hand_checked_nov_20_numbers(tmp_path):
    report = run(tmp_path)
    assert report["status"] == "SUCCESS"
    assert report["session"] == "2026-11-20"
    assert report["data_cutoff_utc"] == NOW.isoformat()
    assert report["summary"]["equity"] == pytest.approx(95913, abs=0.5)
    mu = next(r for r in report["underlying_exposure"] if r["underlying"] == "MU")
    assert mu["direction_exposure"] == pytest.approx(80772, abs=0.5)
    assert mu["pct_of_equity"] == pytest.approx(0.8421, abs=1e-4)
    stress = next(s for s in report["stress_tests"] if s["shock"] == -0.10)
    assert stress["loss_by_underlying"]["MU"] == pytest.approx(-8077, abs=0.5)
    assert report["assumed_1x"] == ["APLD"]
    assert report["market_regime"]["symbol"] == "QQQ"
    assert {k["symbol"] for k in report["key_levels"]} >= {"MU", "QQQ", "SOXX"}
    assert "股息复权价" in render_markdown(report)


def test_limits_trigger_only_when_exceeded(tmp_path):
    repo, ops = seed(tmp_path), journal(tmp_path)
    low = RiskLimits(
        max_underlying_exposure_pct=0.5,
        max_leveraged_product_pct=0.05,
        max_single_position_pct=0.5,
        min_cash_pct=0.5,
    )
    rules = {v["rule"] for v in run(tmp_path, repo, ops, low)["violations"]}
    assert rules == {
        "max_underlying_exposure_pct",
        "max_leveraged_product_pct",
        "max_single_position_pct",
        "min_cash_pct",
    }
    high = RiskLimits(
        max_underlying_exposure_pct=0.9,
        max_leveraged_product_pct=0.5,
        max_single_position_pct=0.9,
        min_cash_pct=0.1,
    )
    report = run(tmp_path, repo, ops, high)
    assert report["violations"] == []
    assert report["unconfigured_rules"] == []
    assert len(run(tmp_path, repo, ops)["unconfigured_rules"]) == 4


def test_missing_qqq_blocks(tmp_path):
    report = run(tmp_path, seed(tmp_path, symbols=("SPY", "SOXX", *CLOSES)))
    assert report["status"] == "BLOCKED"
    assert any("QQQ" in r for r in report["blocked_reasons"])
    assert "positions" not in report


def test_missing_position_price_blocks(tmp_path):
    report = run(tmp_path, seed(tmp_path, skip={("APLD", SESSION)}))
    assert report["blocked_reasons"] == [f"position_price_unreliable:APLD:{SESSION}"]


def test_split_basis_mismatch_on_underlying_blocks(tmp_path):
    split_at = len(SESSIONS) - 3
    # 3:1 split bar on the new basis while the older history stays on the old basis.
    mu = [
        bar("MU", session, 300.0 if i < split_at else 100.0, split=3.0 if i == split_at else 1.0)
        for i, session in enumerate(SESSIONS[:-1])
    ] + [bar("MU", SESSION, CLOSES["MU"])]
    repo = seed(tmp_path, symbols=("SPY", "QQQ", "SOXX", "MUU", "APLD"), extra=mu)
    report = run(tmp_path, repo)
    assert report["blocked_reasons"] == [f"split_basis_mismatch:MU:{SESSIONS[split_at]}"]


def test_cash_not_configured_blocks(tmp_path):
    for kwargs in ({"cash": None}, {"as_of": None}):
        report = run(tmp_path, **kwargs)
        assert report["blocked_reasons"] == ["portfolio_cash_not_configured"]


def test_fill_after_as_of_reduces_cash(tmp_path):
    fills = [
        ("MU", 100, 500.0, datetime(2026, 10, 1, 15, tzinfo=UTC)),
        # 2026-11-21 21:00 NY is 2026-11-22 02:00 UTC: NY date is still after as-of.
        ("APLD", 10, 10.0, datetime(2026, 11, 21, 15, tzinfo=UTC)),
        # 2026-11-21 03:00 UTC is 2026-11-20 22:00 NY: on the as-of date, not counted.
        ("MUU", 10, 9.0, datetime(2026, 11, 21, 3, tzinfo=UTC)),
    ]
    ops = journal(tmp_path, fills)
    report = run(tmp_path, ops=ops)
    assert report["summary"]["cash"] == pytest.approx(20000 - 100)
    assert report["summary"]["cash_adjustment_fill_count"] == 1


def test_leverage_overrides_and_unknown_symbols(tmp_path):
    limits = RiskLimits(leverage_overrides={"APLD": {"underlying": "SOXX", "multiplier": 3}})
    report = run(tmp_path, limits=limits)
    assert report["assumed_1x"] == []
    soxx = next(r for r in report["underlying_exposure"] if r["underlying"] == "SOXX")
    assert soxx["direction_exposure"] == pytest.approx(500 * 11.49 * 3)


def test_extreme_shock_loss_capped_at_market_value(tmp_path):
    limits = RiskLimits(stress_shocks=(-0.6,))
    report = run(tmp_path, limits=limits)
    mu_position = next(r for r in report["positions"] if r["symbol"] == "MUU")
    mu_loss = report["stress_tests"][0]["loss_by_underlying"]["MU"]
    assert mu_loss == pytest.approx(-(100 * 595.64 * 0.6 + mu_position["market_value"]))


def test_limits_validation_and_template(tmp_path):
    template = load_risk_limits(Path("configs/portfolio/risk_limits.yaml"))
    assert template.stress_shocks == (-0.05, -0.10, -0.15)
    assert template.max_single_position_pct == 0.15 and template.min_cash_pct == 0.5
    for bad in (
        {"stress_shocks": [0.1]},
        {"stress_shocks": [-1]},
        {"stress_shocks": [-0.1, 0]},
        {"min_cash_pct": 0},
        {"max_single_position_pct": 1.5},
    ):
        with pytest.raises(ValidationError):
            RiskLimits.model_validate(bad)
    assert RiskLimits(min_cash_pct=1).min_cash_pct == 1


def later(symbol, close, **kwargs):
    return bar(symbol, SESSION, close, fetched=datetime(2026, 11, 21, 12, tzinfo=UTC), **kwargs)


def test_non_finite_cash_blocks(tmp_path):
    repo, ops = seed(tmp_path), journal(tmp_path)
    for cash in (float("nan"), float("inf"), float("-inf")):
        report = run(tmp_path, repo, ops, cash=cash)
        assert report["blocked_reasons"] == ["portfolio_cash_not_finite"]


@pytest.mark.parametrize("underlying", ["", "   "])
def test_override_rejects_blank_underlying(underlying):
    with pytest.raises(ValidationError):
        RiskLimits(leverage_overrides={"X": {"underlying": underlying, "multiplier": 2}})


@pytest.mark.parametrize("multiplier", [float("nan"), float("inf"), 0, -2])
def test_override_rejects_bad_multiplier(multiplier):
    with pytest.raises(ValidationError):
        RiskLimits(leverage_overrides={"X": {"underlying": "MU", "multiplier": multiplier}})


def test_override_normalizes_underlying():
    limits = RiskLimits(leverage_overrides={"X": {"underlying": " soxx ", "multiplier": 3}})
    assert limits.leverage_overrides["X"].underlying == "SOXX"


def test_split_check_covers_underlying_of_held_product(tmp_path):
    split_at = len(SESSIONS) - 3
    mu = [
        bar("MU", session, 300.0 if i < split_at else 100.0, split=3.0 if i == split_at else 1.0)
        for i, session in enumerate(SESSIONS[:-1])
    ] + [bar("MU", SESSION, CLOSES["MU"])]
    repo = seed(tmp_path, symbols=("SPY", "QQQ", "SOXX", "MUU"), extra=mu)
    ops = journal(tmp_path, [("MUU", 1100, 8.0, datetime(2026, 10, 1, 15, tzinfo=UTC))])
    report = run(tmp_path, repo, ops)
    assert report["blocked_reasons"] == [f"split_basis_mismatch:MU:{SESSIONS[split_at]}"]


def test_empty_cash_env_is_none(monkeypatch):
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH", "")
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH_AS_OF", "")
    settings = Settings(_env_file=None)
    assert settings.portfolio_cash is None
    assert settings.portfolio_cash_as_of is None


def test_key_levels_stale_and_gapped_windows():
    sessions = SESSIONS[-60:]
    frame = pd.DataFrame(
        {
            "session_date_ny": sessions[:-1],
            "close": 100.0,
            "high": 101.0,
            "low": 99.0,
        }
    )
    full = _key_levels("X", frame, sessions[-2], CLOCK)
    assert full["stale"] is False and full["ma20"] == 100.0 and full["ma50"] == 100.0
    assert _key_levels("X", frame, sessions[-1], CLOCK)["stale"] is True
    gapped = frame.drop(index=[30]).reset_index(drop=True)  # drop one bar inside both windows
    levels = _key_levels("X", gapped, sessions[-2], CLOCK)
    assert levels["ma20"] == 100.0  # recent 20 bars untouched
    assert levels["ma50"] is None and levels["high252"] is None


def test_sell_after_as_of_increases_cash(tmp_path):
    ops = journal(tmp_path, [("APLD", 500, 10.0, datetime(2026, 10, 1, 15, tzinfo=UTC))])
    with OperationsRegistry(ops) as registry:
        registry.record_manual_fill(
            symbol="APLD",
            side="SELL",
            quantity=100,
            price=12.0,
            commission=1.0,
            fill_time_utc=datetime(2026, 11, 21, 15, tzinfo=UTC),
        )
    report = run(tmp_path, ops=ops)
    assert report["summary"]["cash"] == pytest.approx(20000 + 1200 - 1)
    assert report["positions"][0]["quantity"] == 400


def test_bad_quality_bar_and_version_precedence(tmp_path):
    ops = journal(tmp_path)
    # Latest fetched version wins: a bad later version blocks the position.
    bad = run(tmp_path, seed(tmp_path, extra=[later("APLD", 11.49, stale=True)]), ops)
    assert bad["blocked_reasons"] == [f"position_price_unreliable:APLD:{SESSION}"]
    # A good later revision takes effect over the original.
    repo = seed(tmp_path / "rev", extra=[later("APLD", 20.0)])
    good = run(tmp_path / "rev", repo, ops)
    assert next(p for p in good["positions"] if p["symbol"] == "APLD")["close"] == 20.0


def test_bar_after_session_is_ignored(tmp_path):
    next_session = CLOCK.next_session(SESSION)
    future = bar("MU", next_session, 5.0)
    report = run(tmp_path, seed(tmp_path, extra=[future]))
    assert report["session"] == "2026-11-20"
    assert next(p for p in report["positions"] if p["symbol"] == "MU")["close"] == 595.64


def test_blocked_markdown_leads_with_reasons(tmp_path):
    report = run(tmp_path, cash=None)
    lines = [ln for ln in render_markdown(report).splitlines() if ln.startswith("## ")]
    assert lines == ["## 阻断原因与违规项"]
    assert "portfolio_cash_not_configured" in render_markdown(report)


def test_success_markdown_puts_violations_before_summary(tmp_path):
    report = run(tmp_path, limits=RiskLimits(max_single_position_pct=0.1))
    text = render_markdown(report)
    assert text.index("违规项") < text.index("## 汇总")
    assert text.index("未配置的规则") < text.index("## 汇总")
    assert text.index("assumed_1x") < text.index("## 汇总")


def cli_env(tmp_path, monkeypatch, *, cash="20000"):
    from quant_system.decision import portfolio_risk

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr(portfolio_risk, "datetime", FixedDatetime)
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH", cash)
    monkeypatch.setenv("QUANT_PORTFOLIO_CASH_AS_OF", "2026-11-20")
    get_settings.cache_clear()


def test_cli_success_path(tmp_path, monkeypatch):
    seed(tmp_path)
    journal(tmp_path, path=tmp_path / "data" / "db" / "operations.sqlite")
    cli_env(tmp_path, monkeypatch)
    try:
        result = CliRunner().invoke(app, ["portfolio", "risk"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 0, result.output
    json_path = Path(result.stdout.splitlines()[1])
    assert json_path.name == "portfolio_risk.json"
    assert json_path.with_suffix(".md").exists()
    assert "SUCCESS" in result.stdout


def test_cli_invalid_limits_exits_one(tmp_path, monkeypatch):
    config = tmp_path / "root" / "configs" / "portfolio"
    config.mkdir(parents=True)
    (config / "risk_limits.yaml").write_text("min_cash_pct: 5\n")
    monkeypatch.setattr("quant_system.cli.PROJECT_ROOT", tmp_path / "root")
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    get_settings.cache_clear()
    try:
        result = CliRunner().invoke(app, ["portfolio", "risk"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1
    assert "invalid risk_limits.yaml" in result.output
    assert "Traceback" not in result.output


SPLIT = SESSIONS[-5]


def seed_split(tmp_path):
    muu = [
        bar("MUU", s, CLOSES["MUU"], split=20.0 if s == SPLIT else 1.0) for s in SESSIONS
    ]
    return seed(tmp_path, symbols=("SPY", "QQQ", "SOXX"), extra=muu)


def record(path, side, quantity, price, filled, recorded):
    with OperationsRegistry(path) as registry:
        registry.record_manual_fill(
            symbol="MUU",
            side=side,
            quantity=quantity,
            price=price,
            fill_time_utc=filled,
            created_at_utc=recorded,
            stop_price=1.0 if side == "BUY" else None,
            target_price=1000.0 if side == "BUY" else None,
        )


def position_row(tmp_path, repo, ops, as_of=SESSION):
    report, _ = run_position_check_workflow(
        repository=repo,
        database_path=tmp_path / "analytics.duckdb",
        operations_database_path=ops,
        report_root=tmp_path / "reports",
        as_of=as_of,
        config=STRATEGY,
    )
    (row,) = report["positions"]
    return row


BOUGHT = datetime(2026, 10, 1, 15, tzinfo=UTC)


def test_split_after_recording_blocks_until_sell_and_rebuy(tmp_path):
    repo, ops = seed_split(tmp_path), tmp_path / "ops.sqlite"
    record(ops, "BUY", 1100, 8.0, BOUGHT, BOUGHT)

    row = position_row(tmp_path, repo, ops)
    assert row["recommended_action"] == "REVIEW_MISSING_PLAN"
    assert row["primary_reason"] == f"split_since_recorded:{SPLIT}"
    assert row["unrealized_pnl"] is None and row["estimated_exit_price"] is None
    report = run(tmp_path, repo, ops)
    assert report["status"] == "BLOCKED"
    assert report["blocked_reasons"] == [f"split_since_recorded:MUU:{SPLIT}"]
    assert report["warnings"] == []

    # Before the split session nothing is wrong yet.
    assert position_row(tmp_path, repo, ops, SESSIONS[-6])["recommended_action"] != (
        "REVIEW_MISSING_PLAN"
    )

    opened = CLOCK.session_open_utc(SPLIT)
    record(ops, "SELL", 1100, 8.0, opened, NOW)
    record(ops, "BUY", 22000, 0.4, opened, NOW.replace(minute=1))  # SELL recorded first
    row = position_row(tmp_path, repo, ops)
    assert row["quantity"] == 22000
    assert row["recommended_action"] != "REVIEW_MISSING_PLAN"
    assert run(tmp_path, repo, ops)["status"] == "SUCCESS"


def test_fill_recorded_after_split_is_not_blocked(tmp_path):
    repo, ops = seed_split(tmp_path), tmp_path / "ops.sqlite"
    record(ops, "BUY", 1100, 8.0, BOUGHT, NOW)

    # The exit check counts splits from the fill: cost and quantity may predate the split.
    assert position_row(tmp_path, repo, ops)["primary_reason"] == f"split_since_recorded:{SPLIT}"
    report = run(tmp_path, repo, ops)
    assert report["status"] == "SUCCESS"
    assert report["warnings"] == [f"split_since_fill:MUU:{SPLIT}"]
    assert "split_since_fill" not in render_markdown(report)


def test_position_check_completes_when_recorded_after_as_of(tmp_path):
    repo, ops = seed_split(tmp_path), tmp_path / "ops.sqlite"
    record(ops, "BUY", 1100, 8.0, BOUGHT, NOW)

    row = position_row(tmp_path, repo, ops, SESSIONS[-6])
    assert row["recommended_action"] != "REVIEW_MISSING_PLAN"


def test_rejected_split_bar_still_stops_the_position_check(tmp_path):
    muu = [
        bar("MUU", s, CLOSES["MUU"], split=20.0, flags=("quality_blocked",))
        if s == SPLIT
        else bar("MUU", s, CLOSES["MUU"])
        for s in SESSIONS
    ]
    repo = seed(tmp_path, symbols=("SPY", "QQQ", "SOXX"), extra=muu)
    ops = tmp_path / "ops.sqlite"
    record(ops, "BUY", 1100, 8.0, BOUGHT, BOUGHT)

    row = position_row(tmp_path, repo, ops)
    assert row["primary_reason"] == f"split_since_recorded:{SPLIT}"


def test_split_older_than_history_window_still_blocks(tmp_path):
    old_split = date(2025, 6, 2)
    assert (SESSION - old_split).days > HISTORY_CALENDAR_DAYS
    repo = seed(
        tmp_path,
        symbols=("SPY", "QQQ", "SOXX", "MUU"),
        extra=[bar("MUU", old_split, 10.0, split=20.0)],
    )
    ops = tmp_path / "ops.sqlite"
    bought = datetime(2025, 5, 1, 15, tzinfo=UTC)
    record(ops, "BUY", 1100, 8.0, bought, bought)

    report = run(tmp_path, repo, ops)
    assert report["blocked_reasons"] == [f"split_since_recorded:MUU:{old_split}"]


def test_recovery_after_a_recorded_post_split_partial_sale(tmp_path):
    repo, ops = seed_split(tmp_path), tmp_path / "ops.sqlite"
    record(ops, "BUY", 100, 800.0, BOUGHT, BOUGHT)
    sold = CLOCK.session_open_utc(SESSIONS[-3])
    record(ops, "SELL", 40, 40.0, sold, sold)
    assert run(tmp_path, repo, ops)["status"] == "BLOCKED"

    reopened = CLOCK.session_open_utc(SESSIONS[-2])
    record(ops, "SELL", 60, 800.0, reopened, NOW)
    record(ops, "BUY", 1960, 40.0, reopened, NOW.replace(minute=1))

    report = run(tmp_path, repo, ops)
    assert report["status"] == "SUCCESS"
    (position,) = report["positions"]
    assert (position["quantity"], position["cost_basis"]) == (1960, 1960 * 40.0)


def test_configured_3x_products_and_tradable_price_symbols():
    mapping, _ = leverage_map(
        UNIVERSE, load_risk_limits(Path("configs/portfolio/risk_limits.yaml"))
    )
    assert mapping["TQQQ"] == ("QQQ", 3.0)
    assert mapping["SOXL"] == ("SOXX", 3.0)
    wanted = tradable_price_symbols(mapping, ["muu", "MUU", "ZZZZ"], exclude=["qqq", "BIL"])
    assert wanted == tuple(sorted(set(wanted)))
    assert {"SGOV", "TQQQ", "SOXL", "SOXX", "MUU", "MU", "ZZZZ"} <= set(wanted)
    assert not {"QQQ", "BIL"} & set(wanted)


# the confirmed numbers, not the live file: the user edits that one
_TIER = {"max_names": 3, "strict_risk_per_trade": 0.005}
TIERS = RiskTiersConfig.model_validate(
    {
        "tiers": {
            "low": _TIER | {"base": {"SPY": 0.5}, "stock_cap": 0.25},
            "mid": _TIER | {"base": {"SPY": 1.0}, "stock_cap": 0.5, "max_names": 6},
            "high": _TIER
            | {"base": {"QQQ": 1.0}, "stock_cap": 0.3, "max_names": 8,
               "loose_risk_per_trade": 0.0025, "loose_total_cap": 0.1},
        }
    }
)  # fmt: skip
NONE, LOW, MID, HIGH = (
    TIERS.model_copy(update={"active_tier": name}) for name in (None, "low", "mid", "high")
)


def holding(symbol, value, **extra):
    return {"symbol": symbol, "market_value": value, "multiplier": 1.0} | extra


@pytest.mark.parametrize(
    ("name", "base"),
    [  # equity 1000, stocks 200: the base targets split the other 800
        ("low", {"SPY": (400, 100), "cash": (400, 500)}),
        ("mid", {"SPY": (800, 100), "cash": (0, 500)}),
        ("high", {"SPY": (0, 100), "QQQ": (800, 200), "cash": (0, 500)}),
    ],
)
def test_tier_block_base_targets(name, base):
    tier = getattr(TIERS.tiers, name)
    rows = [holding("SPY", 100, core=True), holding("SGOV", 200), holding("AAA", 200)]
    if name == "high":
        rows.append(holding("QQQ", 200, core=True))
    cash = 300 if name != "high" else 100
    summary = {"equity": 1000, "cash": cash, "cash_equivalents": 200}
    if name == "high":
        summary["cash"], summary["cash_equivalents"] = 300, 200
    block = tier_block(name, tier, rows, summary)
    assert {r["symbol"]: (r["target"], r["actual"]) for r in block["base"]} == base
    assert all(r["difference"] == r["actual"] - r["target"] for r in block["base"])
    assert block["stocks"]["used"] == 200 and not block["stocks"]["over"]
    assert block["names"] == {"used": 1, "max": tier.max_names, "over": False}
    assert ("loose" in block) == (name == "high")


def test_tier_block_without_a_base_and_over_each_cap():
    tier = TIERS.tiers.high
    rows = [holding(f"S{i}", 40, loose=i < 3) for i in range(9)]
    rows.append(holding("TQQQ", 10, loose=False) | {"multiplier": 3.0})
    block = tier_block("high", tier, rows, {"equity": 1000, "cash": 630, "cash_equivalents": 0})
    qqq, cash = block["base"]
    assert (qqq["symbol"], qqq["actual"], qqq["target"]) == ("QQQ", 0, 630)
    assert cash["actual"] == 630
    assert block["stocks"]["over"] and block["loose"]["over"]
    assert block["loose"]["used"] == 120
    assert block["names"] == {"used": 9, "max": 8, "over": True}
    text = "\n".join(tier_lines(block))
    assert "只显示，不下单" in text
    lines = [line for line in text.splitlines() if "超过" in line]
    over = {line.split("：")[0]: line.split("｜")[-1] for line in lines}
    assert over == {
        "个股合计": "超过上限：停止新买，不要求卖出",
        "个股只数（不含杠杆产品）": "超过上限：停止新买，不要求卖出",
        "放宽买点": "超过上限：停止新的放宽买入，不要求卖出",
    }
    assert label("stock_cap") == "个股合计上限" and label("loose_total_cap") == "放宽买点合计上限"


def test_report_carries_the_tier_block_only_with_an_active_tier(tmp_path):
    repo, ops = seed(tmp_path), journal(tmp_path)
    plain = run(tmp_path, repo, ops)
    assert "tier" not in plain and "档位" not in render_markdown(plain)
    report = run(tmp_path, repo, ops, tiers=HIGH)
    assert report["tier"]["stocks"]["used"] == pytest.approx(
        sum(r["market_value"] for r in report["positions"])
    )
    assert "## 档位\n\n- 档位：高（只显示，不下单）" in render_markdown(report)
    blocked = run(tmp_path, repo, ops, cash=None, tiers=HIGH)
    assert blocked["status"] == "BLOCKED" and "tier" not in blocked


def test_tier_block_names_at_the_maximum_and_an_untagged_index():
    rows = [holding(f"S{i}", 10) for i in range(7)] + [holding("QQQ", 100, core=False)]
    summary = {"equity": 1000, "cash": 830, "cash_equivalents": 0}
    block = tier_block("high", TIERS.tiers.high, rows, summary)
    assert block["names"] == {"used": 8, "max": 8, "over": False}
    assert block["base"][0]["symbol"] == "QQQ" and block["base"][0]["actual"] == 0
    assert block["stocks"]["used"] == 170


def test_tier_block_never_targets_a_negative_base():
    summary = {"equity": 100, "cash": -50, "cash_equivalents": 0}
    block = tier_block("low", TIERS.tiers.low, [holding("AAA", 150)], summary)
    assert [r["target"] for r in block["base"]] == [0, 0]


def test_a_future_fill_blocks(tmp_path):
    ops = journal(tmp_path)
    with OperationsRegistry(ops) as registry:
        registry.record_manual_fill(
            symbol="MU", side="SELL", quantity=100, price=900.0,
            fill_time_utc=datetime(2026, 11, 23, 15, tzinfo=UTC),
        )  # fmt: skip
    report = run(tmp_path, ops=ops)
    assert report["status"] == "BLOCKED"
    assert report["blocked_reasons"] == ["future_fill:MU:2026-11-23"]
    assert label(report["blocked_reasons"][0]) != report["blocked_reasons"][0]


@pytest.mark.parametrize("age,stale", [(7, False), (8, True)])
def test_old_cash_date_warns_without_blocking(tmp_path, age, stale):
    as_of = NOW.date() - timedelta(days=age)
    report = run(tmp_path, as_of=as_of)
    assert report["status"] == "SUCCESS"
    want = [f"cash_as_of_stale:{as_of}"] if stale else []
    assert report["warnings"] == want
    text = render_markdown(report)
    assert ("现金日期" in text) is stale and "cash_as_of_stale" not in text
