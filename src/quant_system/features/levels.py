"""Stateless support/resistance level table.

The table at session t is a pure function of the last `lookback` sessions up to t
(plus indicators computed beforehand on the full history). Scan and backtest share it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from quant_system.domain.clocks import NyseSessionClock

OUTPUT_COLUMNS = [
    "symbol", "asof", "lower", "center", "upper", "role", "strength", "grade", "sources",
    "n_points", "touches", "flip_count", "dist_atr", "first_seen", "last_tested",
    "gaps_in_window",
]  # fmt: skip
_GRADE_RANK = {"C": 0, "B": 1, "A": 2}
_MA_COLUMNS = ("ma20", "ma50", "ma200")
_REQUIRED = [
    "symbol", "session_date_ny", "high", "low", "close", "volume", "atr14", "vol_ma20",
    "critical_prices_available", *_MA_COLUMNS,
    *(f"pivot_{s}_{f}" for s in ("low", "high") for f in ("confirmed", "value", "date")),
]  # fmt: skip


class MaWeights(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ma20: float = Field(default=2.0, ge=0)
    ma50: float = Field(default=2.0, ge=0)
    ma200: float = Field(default=3.0, ge=0)


class LevelsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: str = "2026-12-04"
    min_swing_atr: float = Field(default=1.5, ge=0)
    lookback: int = Field(default=120, ge=1)
    merge_atr: float = Field(default=0.5, ge=0)
    zone_k: float = Field(default=0.25, ge=0)
    max_zone_atr: float = Field(default=1.5, gt=0)
    w_touch: float = Field(default=1.0, ge=0)
    touch_cap: int = Field(default=4, ge=0)
    w_vol: float = Field(default=1.0, ge=0)
    half_life: float = Field(default=60.0, gt=0)
    break_buf_atr: float = Field(default=0.25, ge=0)
    confirm_days: int = Field(default=1, ge=1)
    break_vol_mult: float = Field(default=1.5, gt=0)
    max_flips: int = Field(default=3, ge=1)
    pivot_weight: float = Field(default=3.0, gt=0)
    flip_weight: float = Field(default=3.0, gt=0)
    ma_weights: MaWeights = MaWeights()
    grade_a: float = Field(default=8.0, gt=0)
    grade_b: float = Field(default=5.0, gt=0)

    @model_validator(mode="after")
    def grades_ordered(self) -> LevelsConfig:
        if self.grade_b > self.grade_a:
            raise ValueError("grade_b must not exceed grade_a")
        return self


def load_levels_config(path: Path) -> LevelsConfig:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"levels config must be a mapping: {path}")
    return LevelsConfig.model_validate(payload)


@dataclass(frozen=True)
class LevelArrays:
    symbol: str
    dates: np.ndarray  # datetime64[ns]
    ordinal: np.ndarray  # NYSE session ordinal per row
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    atr: np.ndarray
    vol_ma: np.ndarray
    ma: np.ndarray  # shape (3, n): ma20, ma50, ma200
    critical: np.ndarray
    # Confirmed pivots flattened and sorted by (confirm row, low before high).
    pv_conf: np.ndarray
    pv_high: np.ndarray  # 1 for swing high, 0 for swing low
    pv_price: np.ndarray
    pv_row: np.ndarray  # row of the pivot day itself (-1 if not in data)


@dataclass(frozen=True)
class Zone:
    lower: float
    center: float
    upper: float
    role: str
    strength: float
    grade: str
    sources: tuple[str, ...]
    n_points: int
    touches: int
    flip_count: int
    dist_atr: float
    first_seen: int  # row index
    last_tested: int  # row index, -1 if never


@dataclass
class _Point:
    price: float
    weight: float
    flips: int
    vol_ratio: float
    conf: int
    pivot_row: int
    touch_rows: np.ndarray


def prepare_level_arrays(features: pd.DataFrame, symbol: str) -> LevelArrays:
    """Extract one symbol's numpy arrays from features that already carry indicators and pivots."""
    missing = [c for c in _REQUIRED if c not in features.columns]
    if missing:
        raise ValueError(f"prepare_level_arrays missing columns: {missing}")
    frame = features[features["symbol"].astype(str).str.upper() == symbol.upper()]
    frame = frame.sort_values("session_date_ny")
    dates = pd.DatetimeIndex(pd.to_datetime(frame["session_date_ny"]))
    if not dates.is_unique:
        raise ValueError(f"duplicate sessions for {symbol}")
    sessions = NyseSessionClock().calendar.sessions
    ordinal = sessions.get_indexer(dates)
    if len(ordinal) and (ordinal < 0).any():
        raise ValueError(f"{symbol}: dates outside the exchange calendar")

    def col(name):
        return frame[name].to_numpy(float)

    conf, kind, price, prow = [], [], [], []
    for k, side in enumerate(("low", "high")):
        rows = np.flatnonzero(frame[f"pivot_{side}_confirmed"].to_numpy(bool))
        pord = sessions.get_indexer(pd.DatetimeIndex(frame[f"pivot_{side}_date"].iloc[rows]))
        at = np.searchsorted(ordinal, pord)
        found = (at < len(ordinal)) & (ordinal[np.minimum(at, max(len(ordinal) - 1, 0))] == pord)
        conf.append(rows)
        kind.append(np.full(len(rows), k))
        price.append(frame[f"pivot_{side}_value"].to_numpy(float)[rows])
        prow.append(np.where(found, at, -1))
    conf, kind, price, prow = (np.concatenate(x) for x in (conf, kind, price, prow))
    order = np.lexsort((kind, conf))
    return LevelArrays(
        symbol=symbol.upper(),
        dates=dates.to_numpy(),
        ordinal=ordinal.astype(np.int64),
        high=col("high"), low=col("low"), close=col("close"), volume=col("volume"),
        atr=col("atr14"), vol_ma=col("vol_ma20"),
        ma=np.vstack([col(c) for c in _MA_COLUMNS]) if len(frame) else np.empty((3, 0)),
        critical=frame["critical_prices_available"].fillna(False).to_numpy(bool),
        pv_conf=conf[order], pv_high=kind[order], pv_price=price[order], pv_row=prow[order],
    )  # fmt: skip


def _window_start(arrays: LevelArrays, t: int, config: LevelsConfig) -> int:
    return int(np.searchsorted(arrays.ordinal, arrays.ordinal[t] - config.lookback + 1))


def _gaps(arrays: LevelArrays, t: int, config: LevelsConfig) -> int:
    lo = _window_start(arrays, t, config)
    first = max(arrays.ordinal[t] - config.lookback + 1, arrays.ordinal[0])
    return int(arrays.ordinal[t] - first + 1 - (t - lo + 1))


def _significant(arrays: LevelArrays, a: int, b: int, config: LevelsConfig) -> list[int]:
    """Indices into pv_* (window a:b) passing the swing filter, in confirmation order."""
    last = {0: None, 1: None}  # most recent passed price per kind
    kept: list[int] = []
    i = a
    while i < b:
        j = i
        while j < b and arrays.pv_conf[j] == arrays.pv_conf[i]:
            j += 1
        atr = arrays.atr[arrays.pv_conf[i]]
        passed = []
        for p in range(i, j):  # same-day points are not compared with each other
            opp = last[1 - int(arrays.pv_high[p])]
            if opp is None or abs(arrays.pv_price[p] - opp) >= config.min_swing_atr * atr:
                passed.append(p)
        for p in passed:
            last[int(arrays.pv_high[p])] = arrays.pv_price[p]
        kept += passed
        i = j
    return kept


def _all_run(cond: np.ndarray, k: int, ordinal: np.ndarray) -> np.ndarray:
    """True where the last k rows all satisfy cond and are consecutive sessions."""
    if k == 1:
        return cond
    cs = np.concatenate([[0], np.cumsum(cond)])
    idx = np.arange(len(cond)) + 1
    lag = np.maximum(idx - k, 0)
    adjacent = ordinal - ordinal[np.maximum(idx - k, 0)] == k - 1
    return cond & (idx >= k) & (cs[idx] - cs[lag] == k) & adjacent


def _build_point(arrays: LevelArrays, p: int, t: int, config: LevelsConfig) -> _Point | None:
    price, c, is_high = arrays.pv_price[p], int(arrays.pv_conf[p]), bool(arrays.pv_high[p])
    sl = slice(c + 1, t + 1)
    atr, close = arrays.atr[sl], arrays.close[sl]
    buf = config.break_buf_atr * atr
    spike = arrays.volume[sl] >= config.break_vol_mult * arrays.vol_ma[sl]
    up, dn = close > price + buf, close < price - buf
    ok = {
        True: _all_run(up, config.confirm_days, arrays.ordinal[sl]) | (up & spike),
        False: _all_run(dn, config.confirm_days, arrays.ordinal[sl]) | (dn & spike),
    }
    flips, pos, want_up, flip_days = 0, 0, is_high, []
    while True:
        hit = np.flatnonzero(ok[want_up][pos:])
        if not len(hit):
            break
        pos += int(hit[0])
        flip_days.append(pos)
        flips += 1
        want_up = not want_up
        pos += 1
    if flips >= config.max_flips:
        return None
    half = config.zone_k * atr
    touch = (arrays.low[sl] <= price + half) & (arrays.high[sl] >= price - half)
    touch[flip_days] = False
    pr = int(arrays.pv_row[p])
    vm = arrays.vol_ma[pr] if pr >= 0 else np.nan
    ratio = arrays.volume[pr] / vm if pr >= 0 and vm > 0 else 0.0
    return _Point(
        price=float(price),
        weight=config.flip_weight if flips else config.pivot_weight,
        flips=flips,
        vol_ratio=float(min(ratio, 3.0)) if np.isfinite(ratio) else 0.0,
        conf=c,
        pivot_row=pr,
        touch_rows=c + 1 + np.flatnonzero(touch),
    )


def _bounds(group: list[_Point], atr: float, config: LevelsConfig) -> tuple[float, float, float]:
    weights = np.array([p.weight for p in group])
    prices = np.array([p.price for p in group])
    center = float((weights * prices).sum() / weights.sum())
    half = config.zone_k * atr
    return min(prices.min(), center - half), center, max(prices.max(), center + half)


def _cluster(points: list[_Point], atr: float, config: LevelsConfig) -> list[list[_Point]]:
    """Single-link clusters of price-sorted points, each capped at max_zone_atr * atr wide."""
    groups: list[list[_Point]] = [[points[0]]]
    for p in points[1:]:
        if p.price - groups[-1][-1].price <= config.merge_atr * atr:
            groups[-1].append(p)
        else:
            groups.append([p])
    out: list[list[_Point]] = []
    for g in groups:
        cap = config.max_zone_atr * atr
        lower, _, upper = _bounds(g, atr, config)
        if upper - lower <= cap:
            out.append(g)
            continue
        seed = max(range(len(g)), key=lambda i: (g[i].weight, g[i].conf, -g[i].price))
        lft = r = seed
        while lft > 0 or r < len(g) - 1:
            left = g[lft].price - g[lft - 1].price if lft > 0 else np.inf
            right = g[r + 1].price - g[r].price if r < len(g) - 1 else np.inf
            take_left = left < right or (left == right and g[lft - 1].weight >= g[r + 1].weight)
            cand = g[lft - 1 : r + 1] if take_left else g[lft : r + 2]
            lo_, _, up_ = _bounds(cand, atr, config)
            if up_ - lo_ > cap:
                break
            lft, r = (lft - 1, r) if take_left else (lft, r + 1)
        out.append(g[lft : r + 1])
        rest = g[:lft] + g[r + 1 :]
        if rest:
            out.extend(_cluster(rest, atr, config))
    return sorted(out, key=lambda grp: grp[0].price)


def _grade(strength: float, config: LevelsConfig) -> str:
    return "A" if strength >= config.grade_a else "B" if strength >= config.grade_b else "C"


def levels_at(arrays: LevelArrays, t_index: int, config: LevelsConfig) -> list[Zone]:
    """Zones at row t_index, reading only rows in the last `lookback` sessions up to t.

    Does not check `critical[t]`; validation code must go through `compute_levels_series`.
    """
    t = t_index
    atr_t, close_t = arrays.atr[t], arrays.close[t]
    if not (np.isfinite(atr_t) and atr_t > 0 and np.isfinite(close_t)):
        return []
    lo = _window_start(arrays, t, config)
    a = int(np.searchsorted(arrays.pv_conf, lo, "left"))
    b = int(np.searchsorted(arrays.pv_conf, t, "right"))
    points = [
        pt
        for p in _significant(arrays, a, b, config)
        if (pt := _build_point(arrays, p, t, config)) is not None
    ]
    points.sort(key=lambda pt: (pt.price, pt.conf))
    groups = _cluster(points, atr_t, config) if points else []
    bounds = [_bounds(g, atr_t, config) for g in groups]
    ma_inside: list[list[float]] = [[] for _ in groups]
    zones: list[Zone] = []
    ma_zones: list[tuple[float, float]] = []
    for name, value in zip(_MA_COLUMNS, arrays.ma[:, t], strict=True):
        if not np.isfinite(value):
            continue
        weight = getattr(config.ma_weights, name)
        inside = [i for i, (lw, _, up) in enumerate(bounds) if lw <= value <= up]
        if inside:
            nearest = min(inside, key=lambda i: abs(bounds[i][1] - value))
            ma_inside[nearest].append(weight)
        else:
            ma_zones.append((float(value), weight))

    def role(lower: float, upper: float) -> str:
        return "resistance" if close_t < lower else "support" if close_t > upper else "inside"

    for g, (lower, center, upper), mas in zip(groups, bounds, ma_inside, strict=True):
        touch_rows = np.unique(np.concatenate([p.touch_rows for p in g]).astype(int))
        touches = (
            0
            if not len(touch_rows)
            else 1 + int((np.diff(arrays.ordinal[touch_rows]) > 1).sum())
        )
        recent = [arrays.ordinal[p.pivot_row if p.pivot_row >= 0 else p.conf] for p in g]
        if len(touch_rows):
            recent.append(arrays.ordinal[touch_rows[-1]])
        age = arrays.ordinal[t] - max(recent)
        static = (
            sum(p.weight for p in g)
            + config.w_touch * min(touches, config.touch_cap)
            + config.w_vol * max(p.vol_ratio for p in g)
        )
        strength = static * 0.5 ** (age / config.half_life) + sum(mas)
        sources = {"flip" if p.flips else "pivot" for p in g} | ({"ma"} if mas else set())
        zones.append(Zone(
            lower=float(lower), center=center, upper=float(upper), role=role(lower, upper),
            strength=float(strength), grade=_grade(strength, config),
            sources=tuple(sorted(sources)), n_points=len(g), touches=touches,
            flip_count=max(p.flips for p in g), dist_atr=float((center - close_t) / atr_t),
            first_seen=min(p.conf for p in g),
            last_tested=int(touch_rows[-1]) if len(touch_rows) else -1,
        ))  # fmt: skip
    for value, weight in ma_zones:
        lower, upper = value - config.zone_k * atr_t, value + config.zone_k * atr_t
        zones.append(Zone(
            lower=lower, center=value, upper=upper, role=role(lower, upper),
            strength=float(weight), grade="C",  # MA-only zones are capped at C
            sources=("ma",), n_points=0, touches=0, flip_count=0,
            dist_atr=float((value - close_t) / atr_t), first_seen=-1, last_tested=-1,  # -1 -> NaT
        ))  # fmt: skip
    return sorted(zones, key=lambda z: z.center)


def _empty(reason: str) -> pd.DataFrame:
    frame = pd.DataFrame(columns=OUTPUT_COLUMNS)
    frame.attrs["empty_reason"] = reason
    return frame


def _rows(arrays: LevelArrays, t: int, config: LevelsConfig) -> list[dict]:
    asof = pd.Timestamp(arrays.dates[t])
    gaps = _gaps(arrays, t, config)

    def day(row: int):
        return pd.Timestamp(arrays.dates[row]) if row >= 0 else pd.NaT

    return [
        {
            "symbol": arrays.symbol, "asof": asof, "lower": z.lower, "center": z.center,
            "upper": z.upper, "role": z.role, "strength": z.strength, "grade": z.grade,
            "sources": list(z.sources), "n_points": z.n_points, "touches": z.touches,
            "flip_count": z.flip_count, "dist_atr": z.dist_atr, "first_seen": day(z.first_seen),
            "last_tested": day(z.last_tested), "gaps_in_window": gaps,
        }
        for z in levels_at(arrays, t, config)
    ]  # fmt: skip


def _index(arrays: LevelArrays, asof) -> int:
    key = np.datetime64(pd.Timestamp(asof).normalize())
    i = int(np.searchsorted(arrays.dates, key))
    return i if i < len(arrays.dates) and arrays.dates[i] == key else -1


def _skip_reason(arrays: LevelArrays, t: int) -> str | None:
    if t < 0:
        return "missing_bar"
    if not arrays.critical[t]:
        return "critical_prices_unavailable"
    return None


def compute_levels(
    features: pd.DataFrame, symbol: str, asof, config: LevelsConfig | None = None
) -> pd.DataFrame:
    """Level table at `asof`; empty (attrs["empty_reason"]) if the bar is missing or blocked."""
    config = config or LevelsConfig()
    arrays = prepare_level_arrays(features, symbol)
    t = _index(arrays, asof)
    reason = _skip_reason(arrays, t)
    if reason:
        return _empty(reason)
    return pd.DataFrame(_rows(arrays, t, config), columns=OUTPUT_COLUMNS)


def compute_levels_series(
    features: pd.DataFrame,
    symbol: str,
    sessions: Iterable[date | pd.Timestamp],
    config: LevelsConfig | None = None,
) -> pd.DataFrame:
    """Stacked level tables for many sessions; skipped sessions land in attrs["skipped"]."""
    config = config or LevelsConfig()
    arrays = prepare_level_arrays(features, symbol)
    rows: list[dict] = []
    skipped: dict[str, str] = {}
    for session in sessions:
        t = _index(arrays, session)
        reason = _skip_reason(arrays, t)
        if reason:
            skipped[pd.Timestamp(session).date().isoformat()] = reason
            continue
        rows += _rows(arrays, t, config)
    frame = pd.DataFrame(rows, columns=OUTPUT_COLUMNS)
    frame.attrs["skipped"] = skipped
    return frame


def nearest(levels: pd.DataFrame, side: str, min_grade: str = "B") -> pd.Series | None:
    """Closest zone above (resistance) or below (support) the close with grade >= min_grade."""
    if side not in ("above", "below"):
        raise ValueError("side must be 'above' or 'below'")
    role = "resistance" if side == "above" else "support"
    pick = levels[
        (levels["role"] == role)
        & (levels["grade"].map(_GRADE_RANK) >= _GRADE_RANK[min_grade])
    ]
    if pick.empty:
        return None
    return pick.loc[pick["dist_atr"].abs().idxmin()]


def reward_risk(levels: pd.DataFrame, price: float, stop: float) -> float:
    """Distance to the nearest B+ resistance above price (its lower edge) / (price - stop)."""
    if price <= stop:
        return float("nan")
    big = levels["grade"].map(_GRADE_RANK) >= _GRADE_RANK["B"]
    ceiling = levels[big & (levels["lower"] > price)]
    if ceiling.empty:
        return float("inf")
    return float((ceiling["lower"].min() - price) / (price - stop))
