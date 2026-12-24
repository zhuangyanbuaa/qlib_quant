"""Strict universe and benchmark configuration loaders."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from quant_system.settings import PROJECT_ROOT


class DigestProxyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    symbol: str
    name: str
    group: Literal["market", "sector", "theme"]
    source_url: str


class DailyDigestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: str
    score_version: str
    universe_paths: tuple[Path, ...] = Field(min_length=1)
    review_paths: tuple[Path, ...] = ()
    proxies: tuple[DigestProxyConfig, ...]
    telegram_page_units: int = Field(default=3800, ge=512, le=4096)

    @model_validator(mode="after")
    def unique_inputs(self):
        if len(set(self.universe_paths)) != len(self.universe_paths):
            raise ValueError("duplicate digest universe path")
        symbols = [proxy.symbol for proxy in self.proxies]
        if len(set(symbols)) != len(symbols):
            raise ValueError("duplicate digest proxy")
        if set(self.universe_paths) & set(self.review_paths):
            raise ValueError("review-only paths cannot be production inputs")
        return self


def load_daily_digest_config(path: Path | None = None) -> DailyDigestConfig:
    path = path or PROJECT_ROOT / "configs/reports/daily_digest.yaml"
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    config = DailyDigestConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    return config.model_copy(
        update={
            name: tuple(p if p.is_absolute() else PROJECT_ROOT / p for p in getattr(config, name))
            for name in ("universe_paths", "review_paths")
        }
    )


class BenchmarkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    role: str
    reason: str

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper()


class BenchmarkUniverseConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    benchmarks: tuple[BenchmarkConfig, ...]

    @model_validator(mode="after")
    def symbols_are_unique(self) -> BenchmarkUniverseConfig:
        symbols = [benchmark.symbol for benchmark in self.benchmarks]
        if len(symbols) != len(set(symbols)):
            raise ValueError("benchmark symbols must be unique")
        return self


class WatchlistMemberConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    company_name: str
    sector: str
    theme: str
    subtheme: str
    start_date: date
    end_date: date | None = None
    retired_reason: str | None = None
    reason: str
    liquidity_tier: Literal["mega", "high", "medium"]
    benchmark_etf: str

    @field_validator("symbol", "benchmark_etf")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper()

    @model_validator(mode="after")
    def date_range_is_valid(self) -> WatchlistMemberConfig:
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError(f"{self.symbol} end_date must not be before start_date")
        if self.retired_reason is not None and self.end_date is None:
            raise ValueError(f"{self.symbol} retired_reason requires end_date")
        return self


class WatchlistSelectionPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    start_date_rule: str
    minimum_size: int = Field(ge=1)
    maximum_size: int = Field(ge=1)
    benchmark_symbols: tuple[str, ...]
    source_basis: tuple[str, ...]

    @field_validator("benchmark_symbols")
    @classmethod
    def normalize_benchmarks(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(symbol.upper() for symbol in value)


class WatchlistConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    universe_type: Literal[
        "CURRENT_SNAPSHOT_FORWARD_ONLY",
        "AI_SATELLITE",
        "INTERNET_PLATFORM_SATELLITE",
        "SPACE_SATELLITE",
        "CRYPTO_COMPUTE_SATELLITE",
        "POWER_ENERGY_SATELLITE",
        "RAW_REVIEW",
        "HEDGE_OVERLAY",
    ]
    description: str
    selection_policy: WatchlistSelectionPolicy
    symbols: tuple[WatchlistMemberConfig, ...]

    @model_validator(mode="after")
    def validate_membership(self) -> WatchlistConfig:
        members = [member.symbol for member in self.symbols]
        if len(members) != len(set(members)):
            raise ValueError("watchlist symbols must be unique")
        count = len(members)
        if count < self.selection_policy.minimum_size:
            raise ValueError("watchlist is smaller than selection_policy.minimum_size")
        if count > self.selection_policy.maximum_size:
            raise ValueError("watchlist is larger than selection_policy.maximum_size")
        allowed_benchmarks = set(self.selection_policy.benchmark_symbols)
        invalid = sorted({member.benchmark_etf for member in self.symbols} - allowed_benchmarks)
        if invalid:
            raise ValueError(f"watchlist members use undeclared benchmarks: {invalid}")
        return self

    @property
    def member_symbols(self) -> tuple[str, ...]:
        return tuple(member.symbol for member in self.symbols)

    def active_members(self, as_of: date) -> tuple[WatchlistMemberConfig, ...]:
        """Membership dates are inclusive; the complete inventory is unchanged."""
        return tuple(
            member
            for member in self.symbols
            if member.start_date <= as_of and (member.end_date is None or as_of <= member.end_date)
        )

    @property
    def benchmark_symbols(self) -> tuple[str, ...]:
        return self.selection_policy.benchmark_symbols


class RawCandidateConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    company_name: str
    source_files: tuple[str, ...] = ()
    futu_industries: tuple[str, ...] = ()
    watchlist_role: Literal[
        "core_ai_hardware",
        "infra_enabler",
        "ai_platform_software",
        "hedge_overlay",
        "satellite",
        "watch_only",
    ]
    candidate_bucket: Literal[
        "ai_hardware",
        "ai_infrastructure",
        "ai_software",
        "defensive_healthcare",
        "defensive_staples",
        "defensive_utilities",
        "defensive_financials",
        "speculative_satellite",
        "exclude_or_review",
    ]
    ai_exposure: Literal["direct", "indirect", "hedge", "none"]
    suggested_action: Literal[
        "promote_to_ai_watchlist",
        "keep_as_satellite",
        "use_as_hedge_overlay",
        "watch_only",
        "exclude_or_manual_review",
    ]
    reason: str
    added_by: Literal["futu", "codex"]
    source_urls: tuple[str, ...] = ()

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper().replace(".", "-")


class RawCandidatePoolConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    universe_type: Literal["RAW_RESEARCH_CANDIDATES"]
    description: str
    source_directory: str
    symbols: tuple[RawCandidateConfig, ...]

    @model_validator(mode="after")
    def symbols_are_unique(self) -> RawCandidatePoolConfig:
        symbols = [member.symbol for member in self.symbols]
        if len(symbols) != len(set(symbols)):
            raise ValueError("raw candidate symbols must be unique")
        return self

    @property
    def member_symbols(self) -> tuple[str, ...]:
        return tuple(member.symbol for member in self.symbols)


def load_benchmark_config(path: Path) -> BenchmarkUniverseConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"benchmark config must be a mapping: {path}")
    return BenchmarkUniverseConfig.model_validate(payload)


def load_watchlist_config(path: Path) -> WatchlistConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"watchlist config must be a mapping: {path}")
    return WatchlistConfig.model_validate(payload)


def load_raw_candidate_pool_config(path: Path) -> RawCandidatePoolConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"raw candidate pool config must be a mapping: {path}")
    return RawCandidatePoolConfig.model_validate(payload)


class SectorSignalMapConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    default: str
    sector_signal_etf: dict[str, str]
    theme_sector: dict[str, str] = {}
    symbol_sector: dict[str, str] = {}

    @model_validator(mode="after")
    def themes_use_known_sectors(self) -> SectorSignalMapConfig:
        for name in ("theme_sector", "symbol_sector"):
            unknown = sorted(set(getattr(self, name).values()) - set(self.sector_signal_etf))
            if unknown:
                raise ValueError(f"{name} uses sectors without a signal ETF: {unknown}")
        return self

    def signal_etf(self, sector: str | None) -> str:
        return self.sector_signal_etf.get(sector or "", self.default)

    def sector_for_theme(self, theme: str | None) -> str | None:
        return self.theme_sector.get(theme or "")


class CorporateActionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    date: date
    type: Literal["spinoff", "merger_spinoff"]
    verified: bool
    note: str


class BacktestCoreMemberConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    sector: str
    basket: Literal["A", "B"]
    selection_note: str
    corporate_actions: tuple[CorporateActionConfig, ...] = ()

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper()

    @model_validator(mode="after")
    def actions_sorted_by_date(self) -> BacktestCoreMemberConfig:
        dates = [a.date for a in self.corporate_actions]
        if dates != sorted(dates):
            raise ValueError(f"{self.symbol} corporate_actions must be sorted by date")
        return self


class BacktestCoreConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    universe_type: Literal["RESEARCH_BACKTEST_BASKET"]
    description: str
    symbols: tuple[BacktestCoreMemberConfig, ...]

    @model_validator(mode="after")
    def symbols_are_unique(self) -> BacktestCoreConfig:
        names = [member.symbol for member in self.symbols]
        if len(names) != len(set(names)):
            raise ValueError("backtest core symbols must be unique")
        return self

    def validate_sectors(self, sector_map: SectorSignalMapConfig) -> None:
        unknown = sorted({m.sector for m in self.symbols} - set(sector_map.sector_signal_etf))
        if unknown:
            raise ValueError(f"backtest core sectors missing from sector_signal_map: {unknown}")


DEFAULT_SECTOR_SIGNAL_MAP_PATH = PROJECT_ROOT / "configs/strategy/sector_signal_map.yaml"
DEFAULT_BACKTEST_CORE_PATH = PROJECT_ROOT / "configs/universe/backtest_core.yaml"


def _load_mapping(path: Path, label: str) -> dict:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a mapping: {path}")
    return payload


def load_sector_signal_map(path: Path = DEFAULT_SECTOR_SIGNAL_MAP_PATH) -> SectorSignalMapConfig:
    return SectorSignalMapConfig.model_validate(_load_mapping(path, "sector signal map"))


def load_backtest_core_config(
    path: Path = DEFAULT_BACKTEST_CORE_PATH,
    sector_map: SectorSignalMapConfig | None = None,
) -> BacktestCoreConfig:
    config = BacktestCoreConfig.model_validate(_load_mapping(path, "backtest core config"))
    config.validate_sectors(sector_map or load_sector_signal_map())
    return config


def signal_backfill_symbols(sector_map: SectorSignalMapConfig) -> tuple[str, ...]:
    etfs = (*sector_map.sector_signal_etf.values(), sector_map.default)
    return tuple(dict.fromkeys((*etfs, "^VIX", "SPY", "QQQ")))


SIGNAL_BACKFILL_SYMBOLS = signal_backfill_symbols(load_sector_signal_map())


def resolve_signal_route(
    symbol: str,
    theme: str | None,
    *,
    sector_map: SectorSignalMapConfig | None = None,
    core: BacktestCoreConfig | None = None,
) -> tuple[str, bool]:
    """(signal ETF, fell_back_to_default): core member sector > symbol_sector > theme > default."""
    sector_map = sector_map or load_sector_signal_map()
    core = core or load_backtest_core_config(sector_map=sector_map)
    symbol = symbol.upper()
    sector = next((m.sector for m in core.symbols if m.symbol == symbol), None)
    sector = sector or sector_map.symbol_sector.get(symbol) or sector_map.sector_for_theme(theme)
    return sector_map.signal_etf(sector), sector not in sector_map.sector_signal_etf


def resolve_signal_etf(
    symbol: str,
    theme: str | None,
    *,
    sector_map: SectorSignalMapConfig | None = None,
    core: BacktestCoreConfig | None = None,
) -> str:
    """Signal ETF by priority: core member sector > symbol_sector > theme_sector > default."""
    return resolve_signal_route(symbol, theme, sector_map=sector_map, core=core)[0]


def backtest_core_backfill_symbols(config: BacktestCoreConfig) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*SIGNAL_BACKFILL_SYMBOLS, *(m.symbol for m in config.symbols))))


FutuKind = Literal["equity", "etf", "index", "yield", "futu_only", "leveraged"]
DAILY_GROUP_KEY = "daily"


class FutuMemberConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    futu_code: str
    yahoo_symbol: str | None  # stored verbatim: "0700.HK", "^RUT", "BRK-B"
    name: str
    kind: FutuKind

    @model_validator(mode="after")
    def futu_only_has_no_yahoo_symbol(self) -> FutuMemberConfig:
        if self.kind == "futu_only" and self.yahoo_symbol is not None:
            raise ValueError(f"{self.futu_code} is futu_only and must not map to Yahoo")
        return self


class FutuGroupConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    name: str
    note: str = ""
    members: tuple[FutuMemberConfig, ...]


class FutuWatchlistConfig(BaseModel):
    """Display-only mirror of the user's Futu watchlist; never feeds a rule or backtest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    source_file: str
    source_sha256: str
    exported_on: date
    groups: tuple[FutuGroupConfig, ...]

    @model_validator(mode="after")
    def groups_are_consistent(self) -> FutuWatchlistConfig:
        keys = [group.key for group in self.groups]
        if len(keys) != len(set(keys)):
            raise ValueError("futu group keys must be unique")
        seen: set[str] = set()
        for group in self.groups:
            codes = [member.futu_code for member in group.members]
            if len(codes) != len(set(codes)):
                raise ValueError(f"repeated member inside group {group.key}")
            if group.key == DAILY_GROUP_KEY:
                continue
            repeated = seen & set(codes)
            if repeated:
                raise ValueError(f"only the daily group may repeat members: {sorted(repeated)}")
            seen |= set(codes)
        return self

    def members_by_code(self) -> dict[str, FutuMemberConfig]:
        return {m.futu_code: m for group in self.groups for m in group.members}


def load_futu_watchlist_config(
    path: Path = PROJECT_ROOT / "configs/universe/futu_watchlist.yaml",
) -> FutuWatchlistConfig:
    return FutuWatchlistConfig.model_validate(_load_mapping(path, "futu watchlist"))


def watchlist_price_symbols(
    config: FutuWatchlistConfig, *, exclude: tuple[str, ...] = ()
) -> tuple[str, ...]:
    """Yahoo symbols to fetch: non-null mappings, verbatim, minus those already requested."""
    skip = {symbol.upper() for symbol in exclude}
    wanted = {m.yahoo_symbol.upper() for m in config.members_by_code().values() if m.yahoo_symbol}
    return tuple(sorted(wanted - skip))


LEADER_REVIEW_STALE_DAYS = 120


class RotationLeaderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    symbol: str
    review_date: date

    @field_validator("symbol")
    @classmethod
    def normalize_symbol(cls, value: str) -> str:
        return value.upper()


class RotationLeadersConfig(BaseModel):
    """Per-sector leaders for the R4 scan and a display badge; backtests never read it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str
    leaders: dict[str, tuple[RotationLeaderConfig, ...]]

    @model_validator(mode="after")
    def sizes_are_fixed(self) -> RotationLeadersConfig:
        for sector, entries in self.leaders.items():
            expected = 8 if sector == "semiconductors" else 3
            if len(entries) != expected:
                raise ValueError(f"{sector} needs exactly {expected} leaders, got {len(entries)}")
            if len({e.symbol for e in entries}) != len(entries):
                raise ValueError(f"{sector} repeats a leader")
        listed = [e.symbol for entries in self.leaders.values() for e in entries]
        repeated = sorted({s for s in listed if listed.count(s) > 1})
        if repeated:
            raise ValueError(f"leader listed in two sectors: {repeated}")
        return self

    def symbols_for(self, sector: str) -> tuple[str, ...]:
        return tuple(e.symbol for e in self.leaders.get(sector, ()))

    def stale_reviews(self, as_of: date) -> tuple[str, ...]:
        return tuple(
            f"{sector} {e.symbol}: review_date {e.review_date} is "
            f"{(as_of - e.review_date).days} days old"
            for sector, entries in self.leaders.items()
            for e in entries
            if (as_of - e.review_date).days >= LEADER_REVIEW_STALE_DAYS
        )

    def validate_against(
        self, sector_map: SectorSignalMapConfig, futu: FutuWatchlistConfig
    ) -> None:
        unknown = sorted(set(self.leaders) - set(sector_map.sector_signal_etf))
        if unknown:
            raise ValueError(f"rotation leader sectors not in sector_signal_map: {unknown}")
        members = futu.members_by_code()
        for sector, entries in self.leaders.items():
            for entry in entries:
                member = members.get(entry.symbol)
                if member is None or member.yahoo_symbol is None:
                    raise ValueError(
                        f"{sector} leader {entry.symbol} has no Yahoo-mapped Futu row"
                    )

    @property
    def symbols(self) -> frozenset[str]:
        return frozenset(e.symbol for entries in self.leaders.values() for e in entries)


def load_rotation_leaders_config(
    path: Path = PROJECT_ROOT / "configs/universe/rotation_leaders.yaml",
    *,
    sector_map: SectorSignalMapConfig | None = None,
    futu: FutuWatchlistConfig | None = None,
) -> RotationLeadersConfig:
    config = RotationLeadersConfig.model_validate(_load_mapping(path, "rotation leaders"))
    config.validate_against(
        sector_map or load_sector_signal_map(), futu or load_futu_watchlist_config()
    )
    return config


class E1Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cooldown_sessions: int = Field(default=5, ge=0)


class ExitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    max_hold_sessions: int = Field(default=252, gt=0)
    chandelier_ks: tuple[int, ...] = (3, 4)
    hold_sessions: tuple[int, ...] = (5, 252)


class RotationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = Field(min_length=1)
    benchmark: str
    sector_etfs: tuple[str, ...]
    breadth_members: tuple[str, ...]
    return_windows: tuple[int, int]
    rank_change_lookback: int = Field(gt=0)
    breadth_ma_window: int = Field(gt=0)
    credit_ma_window: int = Field(gt=0)
    e1: E1Config = E1Config()
    exits: ExitsConfig = ExitsConfig()

    @model_validator(mode="after")
    def validate_members(self):
        if len(self.sector_etfs) != 12 or len(set(self.sector_etfs)) != 12:
            raise ValueError("sector_etfs must be 12 distinct symbols")
        if len(self.breadth_members) != 11 or len(set(self.breadth_members)) != 11:
            raise ValueError("breadth_members must be 11 distinct symbols")
        if not set(self.breadth_members) <= set(self.sector_etfs):
            raise ValueError("breadth_members must be a subset of sector_etfs")
        if self.benchmark in self.sector_etfs:
            raise ValueError("benchmark must not be a sector ETF")
        return self


def load_rotation_config(path: Path | None = None) -> RotationConfig:
    path = path or PROJECT_ROOT / "configs/strategy/rotation.yaml"
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return RotationConfig.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
