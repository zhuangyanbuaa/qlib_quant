"""Rotation leaders list: loader and validation (consumed only by the R4 scan)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import yaml

from quant_system.settings import PROJECT_ROOT

DEFAULT_LEADERS_PATH = PROJECT_ROOT / "configs/universe/rotation_leaders.yaml"
DEFAULT_SECTOR_MAP_PATH = PROJECT_ROOT / "configs/strategy/sector_signal_map.yaml"
SEMICONDUCTORS = "semiconductors"
MAX_SEMICONDUCTORS = 8
MAX_OTHER_SECTOR = 3
STALE_REVIEW_DAYS = 120


class RotationLeadersError(ValueError):
    pass


@dataclass(frozen=True)
class LeaderEntry:
    symbol: str
    sector: str
    review_date: date


@dataclass(frozen=True)
class RotationLeaders:
    version: str
    entries: tuple[LeaderEntry, ...]
    warnings: tuple[str, ...]

    def symbols_for(self, sector: str) -> tuple[str, ...]:
        return tuple(e.symbol for e in self.entries if e.sector == sector)


def sector_limit(sector: str) -> int:
    return MAX_SEMICONDUCTORS if sector == SEMICONDUCTORS else MAX_OTHER_SECTOR


def _load_yaml(path: Path) -> dict:
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RotationLeadersError(f"{path}: expected a mapping")
    return payload


def _as_date(value: object, where: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise RotationLeadersError(f"{where}: invalid review_date {value!r}")


def load_rotation_leaders(
    as_of: date,
    path: Path | None = None,
    sector_map_path: Path | None = None,
) -> RotationLeaders:
    path = path or DEFAULT_LEADERS_PATH
    known = tuple(_load_yaml(sector_map_path or DEFAULT_SECTOR_MAP_PATH)["sector_signal_etf"])
    payload = _load_yaml(path)
    version = payload.get("version")
    if not version:
        raise RotationLeadersError(f"{path}: missing version")
    sectors = payload.get("sectors") or {}
    if not isinstance(sectors, dict):
        raise RotationLeadersError(f"{path}: sectors must be a mapping")

    unknown = sorted(set(sectors) - set(known))
    if unknown:
        raise RotationLeadersError(f"unknown sector(s): {', '.join(unknown)}")

    warnings: list[str] = []
    entries: list[LeaderEntry] = []
    seen: dict[str, str] = {}
    for sector in known:
        block = sectors.get(sector)
        if block is None:
            warnings.append(f"{sector}: sector missing from file (0/{sector_limit(sector)})")
            continue
        items = block.get("symbols") if isinstance(block, dict) else None
        if not isinstance(items, list):
            raise RotationLeadersError(f"{sector}: symbols must be a list")
        for item in items:
            if not isinstance(item, dict) or not item.get("symbol"):
                raise RotationLeadersError(f"{sector}: entry needs symbol, sector, review_date")
            symbol = str(item["symbol"]).strip().upper()
            if item.get("sector") != sector:
                raise RotationLeadersError(
                    f"{symbol}: entry sector {item.get('sector')!r} != enclosing sector {sector!r}"
                )
            if symbol in seen:
                raise RotationLeadersError(f"duplicate symbol {symbol} ({seen[symbol]}, {sector})")
            seen[symbol] = sector
            review = _as_date(item.get("review_date"), symbol)
            age = (as_of - review).days
            if age >= STALE_REVIEW_DAYS:
                warnings.append(f"{symbol}: review_date {review} is {age} days old")
            entries.append(LeaderEntry(symbol, sector, review))
        count = len(items)
        limit = sector_limit(sector)
        if count > limit:
            raise RotationLeadersError(f"{sector}: {count} symbols exceeds limit {limit}")
        if count < limit:
            warnings.append(f"{sector}: {count}/{limit} symbols filled")
    return RotationLeaders(str(version), tuple(entries), tuple(warnings))
