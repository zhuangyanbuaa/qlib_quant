from datetime import date

from quant_system.decision.digest import resolve_digest_universe
from quant_system.universe.config import load_daily_digest_config


def fetched_symbols() -> set[str]:
    """Context symbols the daily job fetches; prices.yaml default_symbols is not used by it."""
    scope = resolve_digest_universe(load_daily_digest_config(), as_of=date(2026, 12, 24))
    return set(scope.context_symbols)
