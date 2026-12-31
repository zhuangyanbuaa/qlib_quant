"""Shared production ingestion construction for CLI and daily orchestration."""

from datetime import UTC, datetime

from quant_system.ingestion.alpha_vantage import AlphaVantageNewsAdapter
from quant_system.ingestion.budgets import SQLiteDailyCallBudget
from quant_system.ingestion.cftc_cot import CftcCotAdapter
from quant_system.ingestion.earnings_calendar import AllOfBudget, EarningsCalendarAdapter
from quant_system.ingestion.federal_register import FederalRegisterAdapter
from quant_system.ingestion.fred import FredAdapter
from quant_system.ingestion.news import NewsUpdateConfig, NewsUpdateService
from quant_system.ingestion.options import OptionsAdapter
from quant_system.ingestion.prices import PriceUpdateService
from quant_system.ingestion.reliability import (
    ProviderGuard,
    RequestBudgetExceeded,
    SlidingWindowRateLimiter,
)
from quant_system.ingestion.sec import SecCompanyEventAdapter
from quant_system.ingestion.source_health import effective_companies
from quant_system.ingestion.squeezemetrics import SqueezeMetricsAdapter
from quant_system.ingestion.yahoo import YahooFinancePriceAdapter
from quant_system.sentiment.classifier import FinbertSentimentScorer, RuleBasedSentimentScorer
from quant_system.sentiment.mapping import AliasResolver


def build_guard(settings, provider, config):
    return ProviderGuard(
        budget=SQLiteDailyCallBudget(
            config.daily_call_budget,
            database_path=settings.resolved_data_dir / "db" / "operations.sqlite",
            provider=provider.name,
        ),
        limiter=SlidingWindowRateLimiter(config.calls_per_minute),
        retry=config.retry.to_policy(),
    )


def build_news_service(settings, config, repository):
    companies = effective_companies(config, repository, cutoff_utc=datetime.now(UTC))
    resolver = AliasResolver(companies)
    news = (
        AlphaVantageNewsAdapter(
            api_key=settings.alpha_vantage_api_key,
            timeout_seconds=config.alpha_vantage.timeout_seconds,
            limit_per_call=config.alpha_vantage.limit_per_call,
            topics=config.alpha_vantage.topics,
        )
        if config.alpha_vantage.enabled and settings.alpha_vantage_key_configured
        else None
    )
    sec = (
        SecCompanyEventAdapter(
            cik_by_symbol=resolver.cik_by_symbol,
            user_agent=settings.sec_user_agent,
            timeout_seconds=config.sec.timeout_seconds,
            forms=config.sec.forms,
        )
        if config.sec.enabled and settings.sec_contact_configured
        else None
    )
    scorer = RuleBasedSentimentScorer()
    key = "rule_based:v1"
    if config.sentiment.scorer == "finbert":
        scorer = FinbertSentimentScorer(
            model_name=config.sentiment.finbert.model_name,
            model_revision=config.sentiment.finbert.model_revision,
            device=config.sentiment.finbert.device,
        )
        key = (f"finbert:{config.sentiment.finbert.model_name}:"
               f"{config.sentiment.finbert.model_revision}")
    return NewsUpdateService(
        repository=repository,
        report_directory=settings.resolved_data_dir / "reports" / "quality",
        resolver=resolver,
        scorer=scorer,
        config=NewsUpdateConfig(
            alpha_vantage_batch_size=config.alpha_vantage.batch_size,
            high_severity_veto=config.risk.high_severity_veto,
            sentiment_cache_directory=settings.resolved_data_dir / "cache" / "sentiment",
            sentiment_cache_enabled=config.sentiment.finbert.cache_enabled,
            sentiment_timeout_seconds=config.sentiment.finbert.inference_timeout_seconds,
            sentiment_model_key=key,
        ),
        news_provider=news,
        news_guard=build_guard(settings, news, config.alpha_vantage) if news else None,
        event_provider=sec,
        event_guard=build_guard(settings, sec, config.sec) if sec else None,
    )


class _CappedBudget:
    """Refuse calls once the shared daily budget reaches ``cap`` (reserve for the daily flow)."""

    def __init__(self, inner, cap: int) -> None:
        self.inner, self.cap = inner, cap

    @property
    def used(self) -> int:
        return self.inner.used

    def consume(self) -> None:
        if self.inner.used >= self.cap:
            raise RequestBudgetExceeded(f"backfill call cap reached ({self.cap})")
        self.inner.consume()


def build_sec_backfill_service(settings, config, repository, cik_by_symbol, call_cap=None):
    """News service restricted to a guarded 8-K-only SEC adapter built from a CIK map."""
    service = build_news_service(settings, config, repository)
    sec = SecCompanyEventAdapter(
        cik_by_symbol=cik_by_symbol,
        user_agent=settings.sec_user_agent,
        timeout_seconds=config.sec.timeout_seconds,
        forms=("8-K",),
    )
    service.news_provider = service.news_guard = None
    service.event_provider = sec
    service.event_guard = build_guard(settings, sec, config.sec)
    if call_cap is not None:
        service.event_guard.budget = _CappedBudget(service.event_guard.budget, call_cap)
    return service


def build_price_service(settings, config, repository):
    provider = YahooFinancePriceAdapter(timeout_seconds=config.timeout_seconds)
    return PriceUpdateService(
        provider=provider,
        guard=build_guard(settings, provider, config),
        repository=repository,
        database_path=settings.resolved_data_dir / "db" / "analytics.duckdb",
        report_directory=settings.resolved_data_dir / "reports" / "quality",
        config=config.to_update_config(),
    )


def build_fred_adapter(settings, config, transport=None):
    """Guarded FRED adapter; the caller must have verified that a key is configured."""
    provider = FredAdapter(
        api_key=settings.fred_api_key.get_secret_value() if settings.fred_api_key else "",
        timeout_seconds=config.timeout_seconds,
        page_limit=config.page_limit,
        transport=transport,
    )
    provider.guard = build_guard(settings, provider, config)
    return provider


def build_federal_register_adapter(settings, config, transport=None):
    """Guarded Federal Register adapter (no key needed)."""
    provider = FederalRegisterAdapter(
        per_page=config.per_page, timeout_seconds=config.timeout_seconds, transport=transport
    )
    provider.guard = build_guard(settings, provider, config)
    return provider


def build_cftc_cot_adapter(settings, config, transport=None):
    """Guarded CFTC COT adapter (no key needed)."""
    provider = CftcCotAdapter(
        page_limit=config.page_limit, timeout_seconds=config.timeout_seconds, transport=transport
    )
    provider.guard = build_guard(settings, provider, config)
    return provider


def build_squeezemetrics_adapter(settings, config, transport=None):
    """Guarded SqueezeMetrics CSV adapter (no key needed)."""
    provider = SqueezeMetricsAdapter(
        timeout_seconds=config.timeout_seconds, transport=transport
    )
    provider.guard = build_guard(settings, provider, config)
    return provider


def build_earnings_calendar_adapter(settings, config, transport=None):
    """Adapter whose every call is charged to its own and the shared news budget (D-C2)."""
    database_path = settings.resolved_data_dir / "db" / "operations.sqlite"
    provider = EarningsCalendarAdapter(
        api_key=settings.alpha_vantage_api_key or "",
        horizon=config.horizon,
        timeout_seconds=config.timeout_seconds,
        transport=transport,
    )
    provider.guard = ProviderGuard(
        budget=AllOfBudget(
            SQLiteDailyCallBudget(
                config.daily_call_budget, database_path=database_path, provider=provider.name
            ),
            SQLiteDailyCallBudget(
                config.shared_daily_call_budget,
                database_path=database_path,
                provider=config.shared_budget_provider,
            ),
        ),
        limiter=SlidingWindowRateLimiter(config.calls_per_minute),
        retry=config.retry.to_policy(),
    )
    return provider


def build_options_adapter(settings, config, ticker_factory=None, session_factory=None):
    """Guarded option-snapshot adapter; units are charged per real HTTP request."""
    kwargs = {}
    if ticker_factory is not None:
        kwargs["ticker_factory"] = ticker_factory
    if session_factory is not None:
        kwargs["session_factory"] = session_factory
    provider = OptionsAdapter(settings=config, **kwargs)
    provider.guard = build_guard(settings, provider, config)
    return provider
