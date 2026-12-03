"""Traceable observations for market context; never a strategy permission."""

from datetime import UTC, date
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from quant_system.domain.models import IngestionMetadata

VIX_VIEW_VERSION = "vix-context-v1"


class MarketContextSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: Literal["none", "cnn"] = "none"
    calls_per_minute: int = Field(default=2, ge=1, le=10)
    daily_call_budget: int = Field(default=4, ge=1, le=20)
    timeout_seconds: float = Field(default=10, gt=0, le=30)
    failure_backoff_seconds: int = Field(default=900, ge=60, le=86400)
    stale_after_sessions: int = Field(default=0, ge=0, le=5)


def _utc(value):
    if value.utcoffset() is None:
        raise ValueError("market context clock must be timezone-aware")
    return value.astimezone(UTC)


class MarketObservation(IngestionMetadata):
    series_id: Literal["CNN_FEAR_GREED", "VIX"]
    observed_at_utc: AwareDatetime
    observation_date: date
    value: float = Field(allow_inf_nan=False)
    units: Literal["index_points"] = "index_points"
    label: str = ""
    source_url: str
    input_reference: str = ""

    @field_validator("observed_at_utc")
    @classmethod
    def observation_is_utc(cls, value):
        if value.utcoffset().total_seconds() != 0:
            raise ValueError("observation timestamp must use UTC")
        return value

    @field_validator("value", mode="before")
    @classmethod
    def numeric_value(cls, value):
        if type(value) not in {float, int}:
            raise ValueError("indicator value must be a JSON number")
        return value

    @field_validator("source_url")
    @classmethod
    def valid_url(cls, value):
        return str(HttpUrl(value))

    @model_validator(mode="after")
    def valid_observation(self):
        if self.observed_at_utc > self.available_at_utc:
            raise ValueError("observation cannot be available before publication")
        if (
            self.observation_date
            != self.observed_at_utc.astimezone(ZoneInfo("America/New_York")).date()
        ):
            raise ValueError("observation date must match New York observation time")
        if self.series_id == "CNN_FEAR_GREED" and not 0 <= self.value <= 100:
            raise ValueError("CNN score must be within 0-100")
        if self.series_id == "VIX" and self.value <= 0:
            raise ValueError("VIX must be positive")
        return self
