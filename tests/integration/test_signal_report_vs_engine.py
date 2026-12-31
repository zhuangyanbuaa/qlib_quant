"""buy_the_dip event path (signal_report) must match BacktestEngine trade by trade."""

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.engine import BacktestEngine
from quant_system.backtest.signal_report import buy_the_dip_events
from quant_system.domain.clocks import NyseSessionClock
from quant_system.features.technical import build_technical_features
from quant_system.strategy.buy_the_dip import BuyTheDipStrategy
from quant_system.strategy.config import (
    TrendPullbackConfig,
    load_buy_the_dip_config,
    load_trend_pullback_config,
)

ROOT = Path(__file__).resolve().parents[2]
SYMBOLS = tuple(f"S{i:02d}" for i in range(80))
REASON = {"STOP_LOSS": "stop", "PROFIT_TARGET": "target", "TIME_EXIT": "time"}


def features(n=900):
    cal = NyseSessionClock().calendar
    sessions = cal.sessions_in_range(date(2022, 1, 3), date(2026, 6, 30))[:n]
    rng = np.random.default_rng(7)
    rows = []
    for symbol in (*SYMBOLS, "QQQ"):
        # drifting walk with oscillation, so dips below ma20 above ma200 occur often
        close = 100 * np.exp(np.cumsum(0.0008 + 0.012 * rng.standard_normal(n)))
        open_ = close * (1 + 0.01 * rng.standard_normal(n))
        spread = close * 0.01 * rng.random(n)
        rows.append(pd.DataFrame({
            "symbol": symbol, "session_date_ny": sessions, "open": open_,
            "high": np.maximum(open_, close) + spread, "low": np.minimum(open_, close) - spread,
            "close": close, "volume": 5e6,
        }))  # fmt: skip
    return build_technical_features(pd.concat(rows, ignore_index=True))


def test_buy_the_dip_events_match_engine_trades():
    config = load_buy_the_dip_config(ROOT / "configs/strategy/buy_the_dip.yaml")
    # no portfolio constraint: huge cash, tiny position fraction, no reserve
    config = config.model_copy(update={"portfolio": config.portfolio.model_copy(update={
        "initial_cash": 1e13, "risk_per_trade": 1.0, "reserve_cash_fraction": 0.0,
        "maximum_position_fraction": 0.001, "maximum_gross_exposure": 1.0,
        "maximum_positions": 1000,
    })})  # fmt: skip
    frame = features()
    start, end = date(2022, 1, 3), frame["session_date_ny"].max().date()
    result = BacktestEngine(BuyTheDipStrategy(config.strategy), config).run(
        frame, start=start, end=end
    )
    assert result.trades and result.rejections["reason"].tolist().count("portfolio_constraint") == 0
    cfg: TrendPullbackConfig = load_trend_pullback_config(
        ROOT / "configs/strategy/trend_pullback.yaml"
    )
    events = buy_the_dip_events(frame, cfg, symbols=SYMBOLS, start=start, end=end)
    fills = events[(events["entry_status"] == "entered") & ~events["open"]]
    got = sorted(
        (e.symbol, e.signal_session, e.entry_session, e.exit_session, e.exit_reason,
         round(e.entry_price, 6))
        for e in fills.itertuples()
    )
    want = sorted(
        (t.symbol, t.signal_session, t.entry_session, t.exit_session, REASON[t.exit_reason.value],
         round(t.entry_price, 6))
        for t in result.trades
        if t.symbol in SYMBOLS
    )
    assert len(want) >= 20 and len({w[4] for w in want}) >= 2
    assert got == want
