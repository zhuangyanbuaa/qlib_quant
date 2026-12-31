"""Strict configuration for the rules-only Buy-the-Dip baseline."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quant_system.settings import PROJECT_ROOT
from quant_system.storage.events import LEAD


class RulesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    benchmark_symbol: str = "QQQ"
    min_average_dollar_volume: float = Field(gt=0)
    minimum_ma50_slope: float
    minimum_relative_return_60: float
    minimum_drawdown: float = Field(ge=0, le=1)
    maximum_drawdown: float = Field(ge=0, le=1)
    minimum_rsi: float = Field(ge=0, le=100)
    maximum_rsi: float = Field(ge=0, le=100)
    minimum_atr_drawdown: float = Field(gt=0)
    maximum_atr_drawdown: float = Field(gt=0)
    yellow_maximum_ma50_decline: float = Field(ge=0)


class ExecutionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    holding_sessions: int = Field(ge=1)
    stop_atr_multiple: float = Field(gt=0)
    target_atr_multiple: float = Field(gt=0)
    maximum_gap_up: float = Field(ge=0)
    maximum_gap_down: float = Field(ge=0)
    slippage_bps: float = Field(ge=0)
    commission_bps: float = Field(ge=0)


class PortfolioConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    initial_cash: float = Field(gt=0)
    risk_per_trade: float = Field(gt=0, le=1)
    reserve_cash_fraction: float = Field(ge=0, lt=1)
    maximum_position_fraction: float = Field(gt=0, le=1)
    maximum_gross_exposure: float = Field(gt=0, le=1)
    maximum_positions: int = Field(ge=1)
    yellow_risk_multiplier: float = Field(gt=0, le=1)


class BacktestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    universe_type: str


class BuyTheDipConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    strategy: RulesConfig
    execution: ExecutionConfig
    portfolio: PortfolioConfig
    backtest: BacktestConfig


def load_buy_the_dip_config(path: Path) -> BuyTheDipConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"strategy config must be a mapping: {path}")
    config = BuyTheDipConfig.model_validate(payload)
    if config.strategy.minimum_drawdown > config.strategy.maximum_drawdown:
        raise ValueError("minimum_drawdown must not exceed maximum_drawdown")
    if config.strategy.minimum_rsi > config.strategy.maximum_rsi:
        raise ValueError("minimum_rsi must not exceed maximum_rsi")
    if config.strategy.minimum_atr_drawdown > config.strategy.maximum_atr_drawdown:
        raise ValueError("minimum_atr_drawdown must not exceed maximum_atr_drawdown")
    return config


class TrendPullbackConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    benchmark_symbol: str = "QQQ"
    yellow_maximum_ma50_decline: float = Field(ge=0)
    min_average_dollar_volume: float = Field(gt=0)
    minimum_ma50_slope: float
    minimum_relative_return_60: float
    extra_etf_symbols: tuple[str, ...] = ()
    pivot_l: int = Field(ge=1)
    top_lookback: int = Field(ge=1)
    pb_min: float = Field(ge=0, le=1)
    pb_max: float = Field(ge=0, le=1)
    setup_window: int = Field(ge=1)
    hl_window: int = Field(ge=1)
    breakout_volume_mult: float = Field(gt=0)
    stop_atr_buffer: float = Field(ge=0)
    max_entry_atr: float = Field(gt=0)
    max_gap_up: float = Field(ge=0)
    slippage_bps: float = Field(ge=0)
    commission_bps: float = Field(ge=0)
    trail_atr: float = Field(gt=0)
    max_hold: int = Field(ge=1)
    trail_ratchet: bool = False  # the trailing stop only moves up
    allow_red: bool = False  # lifts only the red/unknown market-regime block


def load_trend_pullback_config(path: Path) -> TrendPullbackConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"strategy config must be a mapping: {path}")
    config = TrendPullbackConfig.model_validate(payload)
    if config.pb_min > config.pb_max:
        raise ValueError("pb_min must not exceed pb_max")
    return config


def load_ratchet_trend_pullback_config() -> TrendPullbackConfig:
    """The entry/exit assistant's rules: shared by scan, position checks and their backtest."""
    config = load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback.yaml")
    return config.model_copy(update={"trail_ratchet": True})


def load_loose_trend_pullback_config() -> TrendPullbackConfig:
    """The high tier's extra entries; same exits as the assistant's rules."""
    config = load_trend_pullback_config(PROJECT_ROOT / "configs/strategy/trend_pullback_loose.yaml")
    return config.model_copy(update={"trail_ratchet": True})


class TierBase(BaseModel):
    """Index weights held when there is no entry; the rest is cash."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    SPY: float = Field(default=0, ge=0, le=1)
    QQQ: float = Field(default=0, ge=0, le=1)

    @model_validator(mode="after")
    def within_account(self) -> TierBase:
        if self.SPY + self.QQQ > 1:
            raise ValueError("base weights must not sum above 1")
        return self


class RiskTier(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base: TierBase
    stock_cap: float = Field(gt=0, le=1)
    max_names: int = Field(ge=1)
    strict_risk_per_trade: float = Field(gt=0, le=0.02)  # a share: 0.005 is 0.5%
    loose_risk_per_trade: float | None = Field(default=None, gt=0, le=0.02)
    loose_total_cap: float | None = Field(default=None, gt=0, le=1)

    @model_validator(mode="after")
    def loose_pair(self) -> RiskTier:
        if (self.loose_risk_per_trade is None) != (self.loose_total_cap is None):
            raise ValueError("loose_risk_per_trade and loose_total_cap go together")
        if self.loose_total_cap is not None and self.loose_total_cap > self.stock_cap:
            raise ValueError("loose_total_cap must not exceed stock_cap")
        return self


class TierSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    low: RiskTier
    mid: RiskTier
    high: RiskTier

    @model_validator(mode="after")
    def loose_only_in_high(self) -> TierSet:
        if self.low.loose_total_cap is not None or self.mid.loose_total_cap is not None:
            raise ValueError("loose entries are allowed in the high tier only")
        return self


class RiskTiersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    active_tier: Literal["low", "mid", "high"] | None = None  # None: tiers disabled
    tiers: TierSet


def load_risk_tiers(path: Path = PROJECT_ROOT / "configs/portfolio/risk_tiers.yaml"):
    return RiskTiersConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


class PanicReentryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    # panic and rebound
    vix_th: float = Field(gt=0)
    dd_th: float = Field(gt=0, le=1)
    vol_mult: float = Field(gt=0)
    rebound_atr: float = Field(gt=0)
    zone_k: float = Field(ge=0)
    require_low_vol_pullback: bool
    h0_lookback: int = Field(ge=1)
    pivot_l: int = Field(ge=1)
    # sessions after an episode ends before panic alone may open a new ALERT; None = needs calm day
    rearm_cooldown: int | None = Field(ge=1)
    # batches
    batch_pcts: tuple[float, float, float]
    stage1_after_breakout_pct: float = Field(ge=0, le=1)
    # exits
    trail_atr: float = Field(gt=0)
    tp_r: float = Field(gt=0)
    alert_timeout: int = Field(ge=1)
    entry_window: int = Field(ge=1)
    stall_timeout: int = Field(ge=1)
    max_hold_sessions: int = Field(ge=1)
    max_entry_atr: float = Field(gt=0)
    hl_window: int = Field(ge=1)
    # events and fills
    earn_pre: int = Field(ge=0)
    slippage_bps: float = Field(ge=0)
    commission_bps: float = Field(ge=0)


def load_panic_reentry_config(path: Path) -> PanicReentryConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"strategy config must be a mapping: {path}")
    config = PanicReentryConfig.model_validate(payload)
    if any(p < 0 for p in config.batch_pcts) or abs(sum(config.batch_pcts) - 1.0) > 1e-9:
        raise ValueError("batch_pcts must be non-negative and sum to 1")
    if config.entry_window < config.alert_timeout:
        raise ValueError("entry_window must not be shorter than alert_timeout")
    if config.earn_pre != LEAD:
        raise ValueError(f"earn_pre must equal the shared blackout lead ({LEAD})")
    return config
