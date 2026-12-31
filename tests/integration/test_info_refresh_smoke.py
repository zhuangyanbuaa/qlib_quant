"""B6 part A smoke: fake transports -> raw Parquet -> DuckDB views -> three board JSONs."""

import json
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parents[1] / "unit"))

from federal_register_helpers import page_payload
from test_daily_pipeline import Service, context
from test_earnings_calendar import TextTransport
from test_industry_smoke import industry_transport
from test_options_adapter import make_adapter
from test_sentiment_board import write_prices

import quant_system.operations.info_sources as info_sources
from quant_system.domain.clocks import NyseSessionClock
from quant_system.domain.models import DailyPrice
from quant_system.ingestion import factory
from quant_system.ingestion.industry import base as industry_base
from quant_system.operations.info_refresh import info_refresh_status, run_info_phase
from quant_system.operations.pipeline import run_daily_pipeline
from quant_system.settings import Settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures"
NOW = datetime(2027, 1, 4, 23, 5, tzinfo=UTC)
SESSION = date(2027, 1, 4)


def fred_transport(url, params, timeout):
    if "release_id" in params:
        return {"release_dates": [{"date": "2027-01-13"}], "count": 1}
    return {"observations": [], "count": 0}


def cot_transport(url, params, timeout):
    rows = json.loads((FIXTURES / "cftc_cot" / "tff_page.json").read_text())
    offset, limit = int(params["$offset"]), int(params["$limit"])
    return rows[offset : offset + limit]


def squeeze_transport(url, timeout):
    body = (FIXTURES / "squeezemetrics" / "dix.csv").read_bytes()
    return body, len(body)


def test_info_refresh_end_to_end(tmp_path, monkeypatch) -> None:
    write_prices(tmp_path)
    settings = Settings(
        _env_file=None, data_dir=tmp_path, fred_api_key="test-key",
        alpha_vantage_api_key="test-key", sec_user_agent="test-client ops@test.invalid",
    )  # fmt: skip
    monkeypatch.setattr(industry_base, "http_get", industry_transport)
    for name, transport in {
        "build_fred_adapter": fred_transport,
        "build_federal_register_adapter": lambda url, params, timeout: page_payload(),
        "build_cftc_cot_adapter": cot_transport,
        "build_squeezemetrics_adapter": squeeze_transport,
        "build_earnings_calendar_adapter": TextTransport(),
    }.items():
        real = getattr(factory, name)
        monkeypatch.setattr(
            info_sources,
            name,
            lambda s, c, real=real, transport=transport: real(s, c, transport=transport),
        )
    monkeypatch.setattr(info_sources, "build_options_adapter", lambda s, c: make_adapter())
    monkeypatch.setattr(info_sources, "_options_symbols", lambda s: ("NVDA",))
    prices = []

    class Prices:
        def run(self, symbols, **kwargs):
            prices.extend(symbols)
            return SimpleNamespace(to_dict=lambda: {"status": "SUCCESS"}), Path("quality.json")

    monkeypatch.setattr(info_sources, "build_price_service", lambda s, c, r: Prices())

    result = run_info_phase(settings, session=SESSION, clock=lambda: NOW)

    assert result["status"] == "SUCCESS", result
    assert {"VOX", "VNQ", "^VIX3M", "HYG", "IEF", "SPHB", "SPLV", "^VVIX", "^SKEW"} <= set(prices)
    repo = ParquetRepository(tmp_path)
    assert repo.read_option_quotes().num_rows and repo.read_upcoming_earnings().num_rows
    assert repo.read_federal_register_documents().num_rows
    assert repo.read_survey_observations().num_rows
    with DuckDBAnalytics(tmp_path / "db" / "check.duckdb", repo.daily_prices_root) as db:
        db.refresh_macro_views()
        assert not db.query_option_quotes(cutoff_utc=NOW).empty
        assert not db.query_earnings_calendar_upcoming(cutoff_utc=NOW).empty
    reports = tmp_path / "reports"
    sentiment = json.loads((reports / "sentiment" / str(SESSION) / "board.json").read_text())
    options = json.loads((reports / "options" / str(SESSION) / "options.json").read_text())
    calendar = json.loads((reports / "events" / str(SESSION) / "calendar.json").read_text())
    indicators = {r["name"]: r for r in sentiment["indicators"]}
    assert len(indicators) == 10
    assert indicators["gex"]["value"] == -2500000000.0
    assert indicators["gex"]["as_of_date"] == str(SESSION) and indicators["dix"]["value"] == 0.44
    assert [r["symbol"] for r in options["rows"]] == ["NVDA"]
    assert options["rows"][0]["atm_iv"] is not None
    assert calendar["windows"]["1_month"]["rows"]
    industry = json.loads((reports / "industry" / str(SESSION) / "industry.json").read_text())
    assert "tsmc_monthly_revenue" not in industry["missing"]
    macro = json.loads((reports / "macro" / str(SESSION) / "macro.json").read_text())
    assert len(macro["missing"]) == 7  # the fake FRED transport returns no observations
    assert info_refresh_status(tmp_path) == {
        "session": str(SESSION),
        "status": "SUCCESS",
        "failed_steps": [],
    }


def _scrub(report: dict, root: Path) -> str:
    text = json.dumps(report, sort_keys=True).replace(str(root), "ROOT")
    text = re.sub(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", "ID", text)
    # content hashes cover the run IDs above, so they differ between any two seeded stores
    text = re.sub(r"[0-9a-f]{64}", "HASH", text)
    return re.sub(r"\d{4}-\d\d-\d\d[T ][0-9:.]+(\+\d\d:\d\d|Z)?", "TIME", text)


# symbols the board needs that the daily pipeline does not update itself (plan Facts)
EXTRA_ONLY = ("VOX", "VNQ", "^VIX3M", "HYG", "IEF", "SPHB", "SPLV", "^VVIX", "^SKEW")


def _seed(settings, symbols) -> None:
    repo = ParquetRepository(settings.resolved_data_dir)
    sessions = NyseSessionClock().calendar.sessions_in_range("2026-05-01", "2026-06-30")
    for symbol in symbols:
        run_id = uuid4()
        records = []
        for offset, label in enumerate(sessions, 1):
            day = label.date()
            bar = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
            records.append(
                DailyPrice(
                    symbol=symbol, timestamp_utc=bar.replace(hour=20), session_date_ny=day,
                    open=50.0 + offset, high=51.0 + offset, low=49.0 + offset,
                    close=50.0 + offset, volume=1000, adjusted=True, source="fixture",
                    source_version="info-1", fetched_at_utc=bar.replace(hour=22),
                    available_at_utc=bar.replace(hour=21), ingestion_run_id=run_id,
                )
            )
        repo.write_daily_prices(records, run_id=run_id)


def test_board_price_symbols_do_not_change_the_daily_report(tmp_path) -> None:
    """D-I4: extra board prices in the canonical layer leave the daily report unchanged."""
    maintained = set(info_sources.board_price_symbols()) - {"SPY", "QQQ", "AAPL", *EXTRA_ONLY}
    reports = []
    for extra in (False, True):
        root = tmp_path / str(extra)
        root.mkdir()
        settings, kwargs = context(root)
        _seed(settings, sorted(maintained))
        if extra:
            _seed(settings, EXTRA_ONLY)
        result = run_daily_pipeline(
            settings, price_service=Service(), news_service=Service("DEGRADED"), **kwargs
        )
        report = json.loads(Path(result["report_path"]).read_text())
        reports.append(_scrub(report, root))
    assert reports[0] == reports[1]
