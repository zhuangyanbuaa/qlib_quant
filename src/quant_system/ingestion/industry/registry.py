"""Industry series registry (configs/sources/industry.yaml); unknown series are rejected."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quant_system.ingestion.config import RetrySettings

ApiSource = Literal["twse", "census", "epoch", "sec_xbrl"]


class ProviderLimits(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    calls_per_minute: int = Field(ge=1)
    daily_call_budget: int = Field(ge=1)
    min_interval_seconds: float = Field(default=0, ge=0)
    timeout_seconds: float = Field(gt=0)
    max_response_bytes: int = Field(ge=1)
    retry: RetrySettings


class Bounds(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    min: float
    max: float

    @model_validator(mode="after")
    def ordered(self) -> Bounds:
        if self.min >= self.max:
            raise ValueError("bounds min must be below max")
        return self


class SeriesConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    series_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1)  # Chinese display name
    group: Literal["demand", "supply", "data_center", "power"]
    period_end_day: int | None = Field(default=None, ge=1, le=28)  # month series; else month end
    allow_future: bool = False  # guidance for a period that has not ended
    entry_method: Literal["api", "agent"]
    source: ApiSource | None = None
    units: str = Field(min_length=1)
    period_type: Literal["month", "quarter", "year", "instant"]
    bounds: Bounds
    max_change_pct: float = Field(gt=0)
    stale_after_days: int = Field(ge=1)
    allowed_hosts: tuple[str, ...] = Field(min_length=1)
    revisable: bool
    cik: int | None = Field(default=None, ge=1)
    tags: tuple[str, ...] = ()
    note: str = ""
    attribution: str = ""

    @model_validator(mode="after")
    def consistent(self) -> SeriesConfig:
        if (self.entry_method == "api") != (self.source is not None):
            raise ValueError(f"{self.series_id}: exactly the api series name a source")
        if (self.source == "sec_xbrl") != bool(self.cik and self.tags):
            raise ValueError(f"{self.series_id}: cik and tags belong to sec_xbrl series")
        return self


class IndustryRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    providers: dict[ApiSource, ProviderLimits]
    series: tuple[SeriesConfig, ...]

    @model_validator(mode="after")
    def consistent(self) -> IndustryRegistry:
        ids = [item.series_id for item in self.series]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate industry series_id")
        missing = {item.source for item in self.series if item.source} - set(self.providers)
        if missing:
            raise ValueError(f"series sources without provider limits: {sorted(missing)}")
        return self

    def get(self, series_id: str) -> SeriesConfig:
        for item in self.series:
            if item.series_id == series_id:
                return item
        raise ValueError(f"unknown industry series: {series_id}")

    def for_source(self, source: str) -> tuple[SeriesConfig, ...]:
        selected = tuple(item for item in self.series if item.source == source)
        if not selected:
            raise ValueError(f"unknown industry source: {source}")
        return selected


def load_industry_registry(path: Path) -> IndustryRegistry:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"industry config must be a mapping: {path}")
    return IndustryRegistry.model_validate(payload)
