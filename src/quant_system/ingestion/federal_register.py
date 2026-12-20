"""Federal Register adapter: BIS and semiconductor-related documents as raw records.

Response text (titles, abstracts, URLs) is untrusted: it is stored as data and never
followed, except ``next_page_url``, which must point at the documents endpoint itself.
Publication timestamps are inferred (daily issue, 06:00 America/New_York).
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from uuid import UUID
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from quant_system.domain.models import FederalRegisterDocument
from quant_system.ingestion.base import (
    ProviderError,
    ProviderUnavailableError,
    TransientProviderError,
)
from quant_system.ingestion.config import RetrySettings
from quant_system.ingestion.reliability import ProviderGuard

FR_SOURCE = "federal_register"
FR_SOURCE_VERSION = "federal-register-v1"
FR_HOST = "www.federalregister.gov"
FR_PATH = "/api/v1/documents.json"
FR_URL = f"https://{FR_HOST}{FR_PATH}"
FR_FIELDS = (
    "document_number",
    "title",
    "type",
    "abstract",
    "html_url",
    "pdf_url",
    "publication_date",
    "agencies",
)
ISSUE_TIME = time(6, 0)
ISSUE_TIMEZONE = "America/New_York"

# (url, query parameters, timeout seconds) -> decoded JSON object
Transport = Callable[[str, dict[str, object], float], dict[str, object]]


@dataclass(frozen=True)
class FederalRegisterQuery:
    name: str
    agencies: tuple[str, ...] = ()
    term: str | None = None
    types: tuple[str, ...] = ()


# Verified valid 2026-12-20; the API answers 200 with count 0 for any other code.
ALLOWED_DOCUMENT_TYPES = frozenset({"RULE", "PRORULE", "NOTICE", "PRESDOCU"})


class _QueryGroup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    agencies: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    types: tuple[str, ...] = ()

    @field_validator("types")
    @classmethod
    def _known_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        bad = sorted(set(value) - ALLOWED_DOCUMENT_TYPES)
        if bad:
            raise ValueError(
                f"unknown document type(s) {bad}; allowed: {sorted(ALLOWED_DOCUMENT_TYPES)}"
            )
        return value


class FederalRegisterSettings(BaseModel):
    """Provider limits and queries loaded from federal_register.yaml."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str = "federal_register"
    calls_per_minute: int = Field(default=10, ge=1)
    daily_call_budget: int = Field(default=30, ge=1)
    timeout_seconds: float = Field(default=30, gt=0)
    per_page: int = Field(default=1000, ge=1, le=1000)
    first_run_lookback_days: int = Field(default=365, ge=1)
    overlap_days: int = Field(default=7, ge=0)
    stale_after_days: int = Field(default=7, ge=1)
    retry: RetrySettings = RetrySettings()
    verified_at: date
    source_urls: tuple[str, ...] = ()
    queries: tuple[_QueryGroup, ...]

    def expanded_queries(self) -> tuple[FederalRegisterQuery, ...]:
        expanded: list[FederalRegisterQuery] = []
        for group in self.queries:
            if group.terms:
                expanded += [
                    FederalRegisterQuery(f"{group.name}:{term}", group.agencies, term, group.types)
                    for term in group.terms
                ]
            else:
                expanded.append(FederalRegisterQuery(group.name, group.agencies, None, group.types))
        names = [query.name for query in expanded]
        if len(set(names)) != len(names):
            raise ValueError("federal register config has duplicate query names")
        return tuple(expanded)


def load_federal_register_settings(path: Path) -> FederalRegisterSettings:
    with path.open(encoding="utf-8") as handle:
        payload = yaml.safe_load(handle)
    if not isinstance(payload, dict):
        raise ValueError(f"federal register config must be a mapping: {path}")
    settings = FederalRegisterSettings.model_validate(payload)
    settings.expanded_queries()  # rejects duplicate names
    return settings


def inferred_available_at(publication_date: date) -> datetime:
    """The daily issue is treated as public at 06:00 New York time."""
    local = datetime.combine(publication_date, ISSUE_TIME, tzinfo=ZoneInfo(ISSUE_TIMEZONE))
    return local.astimezone(UTC)


def resume_since(
    stored_max: date | None, *, today: date, lookback_days: int, overlap_days: int
) -> date:
    """First run: today - lookback; later runs: stored max publication date - overlap."""
    if stored_max is None:
        return today - timedelta(days=lookback_days)
    return stored_max - timedelta(days=overlap_days)


@dataclass(frozen=True)
class FederalRegisterPage:
    page: int
    documents: tuple[FederalRegisterDocument, ...]
    skipped_future: int
    count: int | None


class FederalRegisterAdapter:
    """Page through documents.json oldest first; each page is yielded as soon as it arrives."""

    name = FR_SOURCE
    version = FR_SOURCE_VERSION

    def __init__(
        self,
        *,
        per_page: int = 1000,
        timeout_seconds: float = 30,
        guard: ProviderGuard | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.per_page = per_page
        self.timeout_seconds = timeout_seconds
        self.guard = guard
        self._transport = transport or _json_get

    def iter_pages(
        self,
        query: FederalRegisterQuery,
        *,
        since: date,
        fetched_at_utc: datetime,
        run_id: UUID,
    ) -> Iterator[FederalRegisterPage]:
        """Yield parsed pages; raises on the first failure (earlier pages stay valid)."""
        if fetched_at_utc.utcoffset() is None:
            raise ValueError("fetched_at_utc must be timezone-aware")
        fetched_at_utc = fetched_at_utc.astimezone(UTC)
        url = FR_URL
        params: dict[str, object] | None = self._first_params(query, since)
        seen: set[str] = set()
        page_number = 0
        while True:
            payload = self._request(url, params or {})
            page_number += 1
            results = payload.get("results")
            if results is None and payload.get("count") == 0:
                results = []  # the API omits "results" on an empty result set
            if not isinstance(results, list):
                raise ProviderError("Federal Register response lacks results")
            documents: list[FederalRegisterDocument] = []
            skipped = 0
            for row in results:
                document = _parse_document(row, query.name, fetched_at_utc, run_id)
                if document is None:
                    skipped += 1
                else:
                    documents.append(document)
            count = payload.get("count")
            yield FederalRegisterPage(
                page_number, tuple(documents), skipped, count if isinstance(count, int) else None
            )
            next_url = payload.get("next_page_url")
            if not next_url:
                return
            url = _validated_next_url(next_url)
            if url in seen:
                raise ProviderError("Federal Register pagination repeated a page")
            seen.add(url)
            params = None

    def _first_params(self, query: FederalRegisterQuery, since: date) -> dict[str, object]:
        params: dict[str, object] = {
            "conditions[publication_date][gte]": since.isoformat(),
            "per_page": str(self.per_page),
            "order": "oldest",
            "fields[]": list(FR_FIELDS),
        }
        if query.agencies:
            params["conditions[agencies][]"] = list(query.agencies)
        if query.term:
            params["conditions[term]"] = query.term
        if query.types:
            params["conditions[type][]"] = list(query.types)
        return params

    def _request(self, url: str, params: dict[str, object]) -> dict[str, object]:
        def call() -> dict[str, object]:
            return self._transport(url, params, self.timeout_seconds)

        return self.guard.call(call) if self.guard else call()


def _validated_next_url(value: object) -> str:
    """Only the documents endpoint on the official host may be followed."""
    if not isinstance(value, str):
        raise ProviderError("Federal Register next_page_url is not a string")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or parts.hostname != FR_HOST
        or parts.port is not None
        or parts.username is not None
        or parts.path != FR_PATH
    ):
        raise ProviderError("Federal Register next_page_url rejected (unexpected host or path)")
    return value


def _parse_document(
    row: object, query_name: str, fetched_at_utc: datetime, run_id: UUID
) -> FederalRegisterDocument | None:
    """None when the document's inferred publication time is still in the future."""
    if not isinstance(row, dict):
        raise ProviderError("unexpected Federal Register result row")
    try:
        published = date.fromisoformat(str(row["publication_date"]))
        available = inferred_available_at(published)
        if available > fetched_at_utc:
            return None
        agencies = row.get("agencies") or []
        slugs: list[str] = []
        for agency in agencies if isinstance(agencies, list) else []:
            slug = agency.get("slug") or agency.get("name") if isinstance(agency, dict) else agency
            if slug:
                slugs.append(str(slug))
        abstract = row.get("abstract")
        pdf_url = row.get("pdf_url")
        return FederalRegisterDocument(
            source=FR_SOURCE,
            source_version=FR_SOURCE_VERSION,
            fetched_at_utc=fetched_at_utc,
            available_at_utc=available,
            ingestion_run_id=run_id,
            is_stale=False,
            quality_flags=("inferred",),
            document_number=str(row["document_number"]),
            publication_date=published,
            title=str(row["title"]),
            type=str(row["type"]),
            abstract=str(abstract) if abstract else None,
            html_url=str(row["html_url"]),
            pdf_url=str(pdf_url) if pdf_url else None,
            agency_slugs=tuple(slugs),
            matched_query=query_name,
        )
    except (KeyError, ValueError, TypeError) as error:
        raise ProviderError(f"unexpected Federal Register document: {error}") from None


def _json_get(url: str, params: dict[str, object], timeout: float) -> dict[str, object]:
    query = urlencode(params, doseq=True)
    target = f"{url}?{query}" if query else url
    request = Request(target, headers={"User-Agent": "qlib_quant/0.1"})
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except HTTPError as error:
        if error.code == 429 or error.code >= 500:
            raise TransientProviderError(f"Federal Register HTTP {error.code}") from None
        raise ProviderUnavailableError(f"Federal Register HTTP {error.code}") from None
    except (URLError, TimeoutError, OSError):
        raise TransientProviderError("Federal Register request failed") from None
    except ValueError:
        raise ProviderError("Federal Register returned invalid JSON") from None
    if not isinstance(payload, dict):
        raise ProviderError("Federal Register returned a non-object payload")
    return payload
