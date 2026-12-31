"""Bounded HTTP access and the value type shared by the industry adapters."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from quant_system.ingestion.base import ProviderError, TransientProviderError
from quant_system.ingestion.industry.registry import ProviderLimits
from quant_system.ingestion.reliability import ProviderGuard

GENERIC_USER_AGENT = "research-client/0.1"

# (url, headers, timeout seconds, maximum bytes) -> response body
Transport = Callable[[str, dict[str, str], float, int], bytes]


@dataclass(frozen=True)
class Point:
    """One parsed value before it is compared with the stored one."""

    series_id: str
    period_end: date
    value: float
    source_url: str
    source_locator: str
    period_start: date | None = None
    published_date: date | None = None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class FetchResult:
    points: tuple[Point, ...]
    rows_seen: int


def http_get(url: str, headers: dict[str, str], timeout_seconds: float, max_bytes: int) -> bytes:
    request = Request(url, headers=headers)
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            final = urlsplit(response.geturl())
            if final.scheme != "https" or final.hostname != urlsplit(url).hostname:
                raise ProviderError("redirected to another host")
            return response.read(max_bytes + 1)
    except HTTPError as error:
        if 500 <= error.code < 600 or error.code == 429:
            raise TransientProviderError(f"HTTP {error.code}") from error
        raise ProviderError(f"HTTP {error.code}") from error
    except (URLError, TimeoutError, ConnectionError, HTTPException) as error:
        raise TransientProviderError(type(error).__name__) from error


class Fetcher:
    """Apply host allowlist, call guard, minimum spacing, and size limit to each request."""

    def __init__(
        self,
        limits: ProviderLimits,
        *,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.limits = limits
        self.guard = guard
        self._transport = transport or http_get
        self._clock = clock
        self._sleeper = sleeper
        self._last_call: float | None = None

    def get(
        self, url: str, *, allowed_hosts: tuple[str, ...], user_agent: str = GENERIC_USER_AGENT
    ) -> bytes:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in allowed_hosts:
            raise ProviderError(f"host not allowed: {parts.hostname}")

        def call() -> bytes:
            if self._last_call is not None:
                wait = self.limits.min_interval_seconds - (self._clock() - self._last_call)
                if wait > 0:
                    self._sleeper(wait)
            self._last_call = self._clock()
            payload = self._transport(
                url,
                {"User-Agent": user_agent},
                self.limits.timeout_seconds,
                self.limits.max_response_bytes,
            )
            if len(payload) > self.limits.max_response_bytes:
                raise ProviderError("response exceeds the configured maximum size")
            return payload

        return self.guard.call(call) if self.guard else call()


def decode_json(payload: bytes) -> object:
    try:
        return json.loads(payload.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ProviderError("response is not valid JSON") from error
