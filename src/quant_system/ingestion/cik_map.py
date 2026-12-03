"""One-shot SEC ticker-to-CIK reference snapshot (raw/reference_cik)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
from uuid import UUID, uuid4

from quant_system.domain.models import ReferenceCik
from quant_system.ingestion.base import ProviderError
from quant_system.ingestion.reliability import ProviderGuard
from quant_system.ingestion.sec import Transport, _json_get

COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
CIK_MAP_VERSION = "sec-company-tickers-v1"


def fetch_cik_map(
    *,
    guard: ProviderGuard,
    user_agent: str,
    timeout_seconds: float,
    repository,
    transport: Transport | None = None,
    run_id: UUID | None = None,
) -> int:
    """Download company_tickers.json through the SEC guard and append it; return row count."""
    if not user_agent or "example.com" in user_agent:
        raise ValueError("SEC CIK download requires a real contact User-Agent")
    run_id = run_id or uuid4()
    get = transport or _json_get
    headers = {"User-Agent": user_agent}
    payload = guard.call(lambda: get(COMPANY_TICKERS_URL, headers, timeout_seconds))
    fetched_at = datetime.now(UTC)
    rows = []
    for entry in payload.values():
        if not isinstance(entry, dict):
            raise ProviderError("unexpected company_tickers.json row")
        rows.append(
            ReferenceCik(
                symbol=str(entry["ticker"]).replace(".", "-"),
                cik=str(int(entry["cik_str"])).zfill(10),
                company_name=str(entry.get("title", "")),
                source="sec_company_tickers",
                source_version=CIK_MAP_VERSION,
                fetched_at_utc=fetched_at,
                available_at_utc=fetched_at,
                ingestion_run_id=run_id,
                is_stale=False,
                # The file is today's ticker list, not point-in-time: historical tickers may differ.
                quality_flags=("current_snapshot",),
            )
        )
    counts = Counter(row.symbol for row in rows)
    duplicates = sorted(symbol for symbol, n in counts.items() if n > 1)
    if duplicates:
        raise ProviderError(f"duplicate tickers in company_tickers.json: {duplicates}")
    repository.write_reference_cik(rows, run_id=run_id)
    return len(rows)
