"""Manual trade journal helpers built on SQLite operations storage."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd

CORE_SYMBOLS = ("SPY", "QQQ")


@dataclass(frozen=True)
class OpenPosition:
    """A long-only open position reconstructed from manual fills."""

    symbol: str
    quantity: int
    average_entry_price: float
    cost_basis: float
    entry_time_utc: datetime
    last_fill_time_utc: datetime
    buy_commission: float
    realized_sell_commission: float
    signal_id: str | None = None
    stop_price: float | None = None
    target_price: float | None = None
    first_recorded_at_utc: datetime | None = None
    last_recorded_at_utc: datetime | None = None
    strategy: str | None = None
    stops: tuple[tuple[datetime, float], ...] = ()  # (fill time, stop) of each BUY with one
    signal_ids: tuple[str | None, ...] = ()  # of every BUY of this holding, None included

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        del payload["stops"], payload["signal_ids"]
        payload["entry_time_utc"] = self.entry_time_utc.isoformat()
        payload["last_fill_time_utc"] = self.last_fill_time_utc.isoformat()
        recorded = self.first_recorded_at_utc
        payload["first_recorded_at_utc"] = recorded.isoformat() if recorded else None
        latest = self.last_recorded_at_utc
        payload["last_recorded_at_utc"] = latest.isoformat() if latest else None
        return payload


@dataclass(frozen=True)
class RealizedSale:
    """One SELL fill with its average-cost profit, commissions excluded."""

    symbol: str
    fill_time_utc: datetime
    quantity: int
    core: bool
    pnl: float


def _replay(
    fills: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[RealizedSale]]:
    """Per-symbol holding states after all fills, and every SELL in fill order."""
    states: dict[str, dict[str, Any]] = {}
    sales: list[RealizedSale] = []
    ordered = sorted(fills, key=lambda row: (row["fill_time_utc"], row["created_at_utc"]))
    for row in ordered:
        symbol = str(row["symbol"]).upper()
        side = str(row["side"]).upper()
        quantity = int(row["quantity"])
        price = float(row["price"])
        commission = float(row["commission"])
        fill_time = _parse_utc(str(row["fill_time_utc"]))
        state = states.setdefault(
            symbol,
            {
                "quantity": 0,
                "cost_basis": 0.0,
                "entry_time_utc": fill_time,
                "last_fill_time_utc": fill_time,
                "buy_commission": 0.0,
                "realized_sell_commission": 0.0,
                "signal_id": None,
                "stop_price": None,
                "target_price": None,
                "strategy": None,
                "stops": (),
                "signal_ids": (),
                "first_recorded_at_utc": None,
                "last_recorded_at_utc": None,
            },
        )
        recorded = _parse_utc(str(row["created_at_utc"]))
        if side == "BUY":
            strategy = row.get("strategy") or ("unknown" if row.get("signal_id") else "manual")
            if state["quantity"] == 0:
                state.update(
                    entry_time_utc=fill_time,
                    cost_basis=0.0,
                    buy_commission=0.0,
                    realized_sell_commission=0.0,
                    signal_id=None,
                    stop_price=None,
                    target_price=None,
                    strategy=strategy,
                    stops=(),
                    signal_ids=(),
                    first_recorded_at_utc=None,
                    last_recorded_at_utc=None,
                )
            elif state["strategy"] != strategy:
                state["strategy"] = "mixed"
            state["first_recorded_at_utc"] = min(
                state["first_recorded_at_utc"] or recorded, recorded
            )
            state["quantity"] += quantity
            state["cost_basis"] += quantity * price
            state["buy_commission"] += commission
            state["signal_id"] = state["signal_id"] or row.get("signal_id")
            state["signal_ids"] += (row.get("signal_id"),)
            state["stop_price"] = row.get("stop_price") or state["stop_price"]
            state["target_price"] = row.get("target_price") or state["target_price"]
            if row.get("stop_price"):
                state["stops"] += ((fill_time, float(row["stop_price"])),)
        elif side == "SELL":
            if quantity > state["quantity"]:
                raise ValueError(f"SELL quantity exceeds open position for {symbol}")
            average_cost = state["cost_basis"] / state["quantity"]
            core = state["strategy"] == "core" and symbol in CORE_SYMBOLS
            pnl = (price - average_cost) * quantity
            sales.append(RealizedSale(symbol, fill_time, quantity, core, pnl))
            state["quantity"] -= quantity
            state["cost_basis"] -= average_cost * quantity
            state["realized_sell_commission"] += commission
            if state["quantity"] == 0:
                state["cost_basis"] = 0.0
        else:
            raise ValueError(f"unsupported fill side: {side}")
        state["last_fill_time_utc"] = fill_time
        state["last_recorded_at_utc"] = max(state["last_recorded_at_utc"] or recorded, recorded)
    return states, sales


def realized_sales(fills: list[dict[str, Any]]) -> list[RealizedSale]:
    """Every SELL of the journal with what it made or lost."""
    return _replay(fills)[1]


def reconstruct_open_positions(fills: list[dict[str, Any]]) -> list[OpenPosition]:
    """Reconstruct long-only open positions from manual BUY/SELL fills."""
    states = _replay(fills)[0]
    positions: list[OpenPosition] = []
    for symbol, state in sorted(states.items()):
        if state["quantity"] <= 0:
            continue
        positions.append(
            OpenPosition(
                symbol=symbol,
                quantity=int(state["quantity"]),
                average_entry_price=float(state["cost_basis"] / state["quantity"]),
                cost_basis=float(state["cost_basis"]),
                entry_time_utc=state["entry_time_utc"],
                last_fill_time_utc=state["last_fill_time_utc"],
                buy_commission=float(state["buy_commission"]),
                realized_sell_commission=float(state["realized_sell_commission"]),
                signal_id=state["signal_id"],
                stop_price=state["stop_price"],
                target_price=state["target_price"],
                first_recorded_at_utc=state["first_recorded_at_utc"],
                last_recorded_at_utc=state["last_recorded_at_utc"],
                strategy=state["strategy"],
                stops=state["stops"],
                signal_ids=state["signal_ids"],
            )
        )
    return positions


def is_core(position: OpenPosition) -> bool:
    """An index base holding of the risk tiers; a later buy with another label ends that."""
    return position.strategy == "core" and position.symbol in CORE_SYMBOLS


def recorded_date_ny(position: OpenPosition) -> date:
    """New York date the current holding was first written to the journal."""
    recorded = position.first_recorded_at_utc or position.entry_time_utc
    return recorded.astimezone(ZoneInfo("America/New_York")).date()


def split_since_recorded(
    position: OpenPosition, prices: pd.DataFrame, *, as_of: date
) -> date | None:
    """Earliest split after the holding was recorded: its share count is then out of date."""
    if prices.empty:
        return None
    sessions = pd.to_datetime(prices["session_date_ny"]).dt.date
    hits = sessions[
        (prices["symbol"] == position.symbol)
        & (prices["split_factor"] != 1.0)
        & (sessions > recorded_date_ny(position))
        & (sessions <= as_of)
    ]
    return None if hits.empty else hits.min()


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)

