"""Yahoo option-chain snapshots near the money (display only; never a rule input).

yfinance exposes no option quote time, so the quote session is derived from the fetch time
and every row carries ``quote_time_unverified``. A symbol's rows only become visible through
its ``ok`` run marker; failures and empty chains leave a marker without rows.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field

from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import OptionFetchRun, OptionQuote
from quant_system.ingestion.config import RetrySettings
from quant_system.ingestion.reliability import ProviderGuard, RequestBudgetExceeded

OPTIONS_SOURCE = "yahoo_options"
NY = ZoneInfo("America/New_York")
PURPOSE_ATM = "atm_30d"
PURPOSE_POST_EARNINGS = "post_earnings"


class OptionsSettings(BaseModel):
    """Provider limits and selection rules loaded from options.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = OPTIONS_SOURCE
    calls_per_minute: int = Field(default=30, ge=1)
    daily_call_budget: int = Field(default=300, ge=1)
    request_cost: int = Field(default=6, ge=1)
    max_symbols: int = Field(default=25, ge=1)
    target_days: int = Field(default=30, ge=1)
    min_days: int = Field(default=7, ge=0)
    earnings_horizon_days: int = Field(default=60, ge=1)
    strike_band: float = Field(default=0.10, gt=0, lt=1)
    retry: RetrySettings = RetrySettings(attempts=1)
    verified_at: date


def load_options_settings(path: Path) -> OptionsSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"options config must be a mapping: {path}")
    return OptionsSettings.model_validate(payload)


def make_counting_session() -> Any:
    """yfinance's own session with an HTTP request counter (``request_count``).

    Both supported backends (curl_cffi, requests) route get / post through ``request``.
    """
    from yfinance._http import new_session

    session = new_session()
    session.request_count = 0
    inner = session.request

    def request(*args, **kwargs):
        session.request_count += 1
        return inner(*args, **kwargs)

    session.request = request
    return session


def _default_ticker_factory(symbol: str, session: Any) -> Any:
    import yfinance as yf

    return yf.Ticker(symbol, session=session)


def select_expiries(
    expiries: Sequence[str],
    *,
    today: date,
    earnings_date: date | None,
    target_days: int = 30,
    min_days: int = 7,
    earnings_horizon_days: int = 60,
) -> dict[date, list[str]]:
    """Map each wanted expiry to its purposes (a shared expiry keeps both purposes)."""
    parsed = sorted({date.fromisoformat(item) for item in expiries})
    chosen: dict[date, list[str]] = {}
    eligible = [d for d in parsed if (d - today).days >= min_days]
    if eligible:
        best = min(eligible, key=lambda d: (abs((d - today).days - target_days), d))
        chosen.setdefault(best, []).append(PURPOSE_ATM)
    if earnings_date is not None and 0 <= (earnings_date - today).days <= earnings_horizon_days:
        after = [d for d in parsed if d > earnings_date]
        if after:
            chosen.setdefault(after[0], []).append(PURPOSE_POST_EARNINGS)
    return chosen


@dataclass(frozen=True)
class OptionsSnapshot:
    quotes: tuple[OptionQuote, ...]
    runs: tuple[OptionFetchRun, ...]
    errors: Mapping[str, str] = field(default_factory=dict)
    stopped: str | None = None
    symbols_skipped: tuple[str, ...] = ()
    units_charged: int = 0


class _BudgetStop(Exception):
    pass


class OptionsAdapter:
    name = OPTIONS_SOURCE

    def __init__(
        self,
        *,
        settings: OptionsSettings | None = None,
        guard: ProviderGuard | None = None,
        ticker_factory: Callable[[str, Any], Any] = _default_ticker_factory,
        session_factory: Callable[[], Any] = make_counting_session,
        clock: NyseSessionClock | None = None,
    ) -> None:
        self.settings = settings or OptionsSettings(verified_at=date(2026, 12, 20))
        self.guard = guard
        self._ticker_factory = ticker_factory
        self._session_factory = session_factory
        self._clock = clock or NyseSessionClock(availability_delay=timedelta(0))
        self.units_charged = 0

    @property
    def version(self) -> str:
        return f"yfinance-{version('yfinance')}/options-2"

    def quote_session(self, fetched_at_utc: datetime) -> tuple[date, bool]:
        """(latest session closed at fetch time, whether the fetch is inside a session)."""
        session = self._clock.latest_completed_session(fetched_at_utc)
        ny_date = fetched_at_utc.astimezone(NY).date()
        intraday = False
        if self._clock.calendar.is_session(pd.Timestamp(ny_date)):
            intraday = (
                self._clock.session_open_utc(ny_date)
                <= fetched_at_utc
                < self._clock.session_close_utc(ny_date)
            )
        return session, intraday

    def fetch_snapshot(
        self,
        symbols: Sequence[str],
        *,
        started_at_utc: datetime,
        clock: Callable[[], datetime],
        run_id: UUID,
        earnings_dates: Mapping[str, date] | None = None,
    ) -> OptionsSnapshot:
        """Symbols are in priority order (holdings first); the cap keeps the first N.

        ``started_at_utc`` decides the quote session and expiries; ``clock`` gives the
        arrival time stamped on each symbol's rows and marker.
        """
        if started_at_utc.utcoffset() is None:
            raise ValueError("started_at_utc must be timezone-aware")
        started_at_utc = started_at_utc.astimezone(UTC)
        ordered = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip()))
        capped = ordered[: self.settings.max_symbols]
        skipped = list(ordered[self.settings.max_symbols :])
        earnings_dates = earnings_dates or {}
        session, intraday = self.quote_session(started_at_utc)
        today = started_at_utc.astimezone(NY).date()
        http = self._session_factory()
        quotes: list[OptionQuote] = []
        runs: list[OptionFetchRun] = []
        errors: dict[str, str] = {}
        stopped: str | None = None
        self.units_charged = 0
        for index, symbol in enumerate(capped):
            try:
                rows, flags = self._fetch_symbol(
                    symbol, http, today, session, intraday, earnings_dates.get(symbol),
                    started_at_utc, run_id,
                )  # fmt: skip
                status = "ok" if rows else "empty"
                arrived = clock().astimezone(UTC)  # after the symbol's last chain
                stamp = {"fetched_at_utc": arrived, "available_at_utc": arrived}
                quotes.extend(row.model_copy(update=stamp) for row in rows)
                runs.append(
                    self._marker(symbol, session, intraday, len(rows), status, flags,
                                 arrived, run_id)
                )  # fmt: skip
            except _BudgetStop as stop:
                stopped = "budget_exhausted"
                if stop.args and stop.args[0] == "midway":
                    runs.append(
                        self._marker(symbol, session, intraday, 0, "failed",
                                     ("budget_exhausted",), clock().astimezone(UTC),
                                     run_id)
                    )  # fmt: skip
                    skipped = capped[index + 1 :] + skipped
                else:
                    skipped = capped[index:] + skipped
                break
            except Exception as error:  # one symbol must not stop the others
                errors[symbol] = f"{type(error).__name__}: {error}"
                runs.append(
                    self._marker(symbol, session, intraday, 0, "failed", ("provider_error",),
                                 clock().astimezone(UTC), run_id)
                )  # fmt: skip
        return OptionsSnapshot(
            tuple(quotes), tuple(runs), errors, stopped, tuple(skipped), self.units_charged
        )

    # -- budget -----------------------------------------------------------------------

    def _remaining(self) -> int | None:
        if self.guard is None:
            return None
        budget = self.guard.budget
        return int(budget.maximum_calls) - int(budget.used)

    def _guarded(self, http: Any, operation: Callable[[], Any], *, midway: bool) -> Any:
        """Require request_cost units before the call; charge the real HTTP count after."""
        remaining = self._remaining()
        if remaining is not None and remaining < self.settings.request_cost:
            raise _BudgetStop("midway" if midway else "before")
        if self.guard is not None:
            self.guard.limiter.acquire()
        before = getattr(http, "request_count", None)
        try:
            return operation()
        finally:
            after = getattr(http, "request_count", None)
            units = (
                max(after - before, 1) if before is not None and after is not None
                else self.settings.request_cost
            )  # fmt: skip
            self._charge(units)

    def _charge(self, units: int) -> None:
        if self.guard is None:
            self.units_charged += units
            return
        for _ in range(units):
            try:
                self.guard.budget.consume()
            except RequestBudgetExceeded:
                break
            self.units_charged += 1

    # -- per symbol -------------------------------------------------------------------

    def _fetch_symbol(
        self, symbol, http, today, session, intraday, earnings_date, fetched_at_utc, run_id
    ) -> tuple[list[OptionQuote], tuple[str, ...]]:
        ticker = self._ticker_factory(symbol, http)
        expiries = self._guarded(http, lambda: tuple(ticker.options), midway=False)
        wanted = select_expiries(
            expiries,
            today=today,
            earnings_date=earnings_date,
            target_days=self.settings.target_days,
            min_days=self.settings.min_days,
            earnings_horizon_days=self.settings.earnings_horizon_days,
        )
        rows: list[OptionQuote] = []
        flags: set[str] = set()
        for expiry, purposes in sorted(wanted.items()):
            chain = self._guarded(
                http, lambda e=expiry: ticker.option_chain(e.isoformat()), midway=True
            )
            chain_rows, chain_flags = self._chain_rows(
                symbol, expiry, purposes, chain, session, intraday, earnings_date,
                fetched_at_utc, run_id,
            )  # fmt: skip
            rows.extend(chain_rows)
            flags |= chain_flags
        return rows, tuple(sorted(flags))

    def _chain_rows(
        self, symbol, expiry, purposes, chain, session, intraday, earnings_date,
        fetched_at_utc, run_id,
    ) -> tuple[list[OptionQuote], set[str]]:  # fmt: skip
        underlying = getattr(chain, "underlying", None) or {}
        price = _number(underlying.get("regularMarketPrice"))
        if price is None or price <= 0:
            raise ValueError(f"{symbol}: underlying price unavailable")
        underlying_time = _epoch(underlying.get("regularMarketTime"))
        calls = _frame(getattr(chain, "calls", None))
        puts = _frame(getattr(chain, "puts", None))
        band = self.settings.strike_band
        flags = {"quote_time_unverified"}
        quote_session: date | None = None
        stale = False
        if intraday:
            flags.add("intraday")
        else:
            quote_session = session
            stale = _is_stale(underlying_time, session, calls, puts, price)
            if stale:
                flags.add("stale_quote")
        rows: list[OptionQuote] = []
        for right, frame in (("C", calls), ("P", puts)):
            for record in frame.to_dict("records"):
                strike = _number(record.get("strike"))
                contract = str(record.get("contractSymbol") or "").strip()
                if strike is None or strike <= 0 or not contract:
                    continue
                if abs(strike - price) / price > band:
                    continue
                for purpose in purposes:
                    rows.append(
                        OptionQuote(
                            source=OPTIONS_SOURCE,
                            source_version=self.version,
                            fetched_at_utc=fetched_at_utc,
                            available_at_utc=fetched_at_utc,
                            ingestion_run_id=run_id,
                            is_stale=stale,
                            quality_flags=tuple(sorted(flags)),
                            contract_symbol=contract,
                            symbol=symbol,
                            expiry=expiry,
                            right=right,
                            strike=strike,
                            bid=_number(record.get("bid")),
                            ask=_number(record.get("ask")),
                            last_price=_number(record.get("lastPrice")),
                            last_trade_utc=_epoch(record.get("lastTradeDate")),
                            volume=_count(record.get("volume")),
                            open_interest=_count(record.get("openInterest")),
                            implied_volatility=_number(record.get("impliedVolatility")),
                            underlying_price=price,
                            underlying_time_utc=underlying_time,
                            quote_session=quote_session,
                            purpose=purpose,
                            earnings_date=(
                                earnings_date if purpose == PURPOSE_POST_EARNINGS else None
                            ),
                        )
                    )
        return rows, flags if rows else set()

    def _marker(
        self, symbol, session, intraday, count, status, flags, fetched_at_utc, run_id
    ) -> OptionFetchRun:
        marker_flags = set(flags)
        if intraday:
            marker_flags.add("intraday")
        return OptionFetchRun(
            source=OPTIONS_SOURCE,
            source_version=self.version,
            fetched_at_utc=fetched_at_utc,
            available_at_utc=fetched_at_utc,
            ingestion_run_id=run_id,
            is_stale="stale_quote" in marker_flags,
            quality_flags=tuple(sorted(marker_flags)),
            symbol=symbol,
            quote_session=None if intraday else session,
            row_count=count,
            status=status,
        )


def _number(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _count(value: object) -> int | None:
    number = _number(value)
    return None if number is None or number < 0 else int(number)


def _epoch(value: object) -> datetime | None:
    """Epoch seconds, datetime or Timestamp (naive means UTC) to an aware UTC datetime."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), UTC)
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return stamp.tz_convert("UTC").to_pydatetime()


def _frame(value: object) -> pd.DataFrame:
    return value if isinstance(value, pd.DataFrame) else pd.DataFrame()


def _is_stale(
    underlying_time: datetime | None,
    session: date,
    calls: pd.DataFrame,
    puts: pd.DataFrame,
    price: float,
) -> bool:
    """Stale when the underlying is not from the session or no ATM contract traded then."""
    if underlying_time is None or underlying_time.astimezone(NY).date() != session:
        return True
    strikes = pd.concat(
        [f["strike"] for f in (calls, puts) if "strike" in f.columns], ignore_index=True
    )
    strikes = pd.to_numeric(strikes, errors="coerce").dropna()
    if strikes.empty:
        return True
    atm = float(strikes.iloc[(strikes - price).abs().argmin()])
    for frame in (calls, puts):
        if "strike" not in frame.columns or "lastTradeDate" not in frame.columns:
            continue
        for record in frame[frame["strike"] == atm].to_dict("records"):
            traded = _epoch(record.get("lastTradeDate"))
            if traded is not None and traded.astimezone(NY).date() == session:
                return False
    return True
