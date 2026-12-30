"""Per-layer import bans (R0.1) and the rotation_leaders reader rule.

Limitation: only direct imports are checked; transitive dependencies are not.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "src"
DISPLAY_ONLY = ("quant_system.board", "quant_system.events")  # B3 D-S8: never Track A inputs
BANNED_BY_LAYER = {
    "strategy": ("quant_system.ingestion", "quant_system.decision", *DISPLAY_ONLY),
    "features": ("quant_system.ingestion", "quant_system.decision", *DISPLAY_ONLY),
    "backtest": ("quant_system.ingestion", *DISPLAY_ONLY),
    "models": ("quant_system.ingestion",),
    "decision": ("quant_system.ingestion", *DISPLAY_ONLY),
    "domain": ("quant_system.ingestion",),
    "storage": ("quant_system.ingestion",),
    "quality": ("quant_system.ingestion",),
    "ingestion": ("quant_system.strategy", "quant_system.decision"),
}
# Display / scan-only lists that backtests and models must never read.
NO_READ = {"backtest": ("rotation_leaders",), "models": ("rotation_leaders",)}


def violations(source, path):
    parts = list(Path(path).with_suffix("").parts)
    package = parts[parts.index("quant_system") : -1]
    banned = BANNED_BY_LAYER[package[1]]
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package[: len(package) - (node.level - 1)]
                module = ".".join(base + ([node.module] if node.module else []))
            else:
                module = node.module or ""
            names = [module] + [f"{module}.{alias.name}" for alias in node.names]
        else:
            continue
        found += [
            (node.lineno, name)
            for name in names
            if any(name == prefix or name.startswith(prefix + ".") for prefix in banned)
        ]
    return found


def test_layers_respect_import_boundaries():
    bad = []
    for layer in BANNED_BY_LAYER:
        files = list((ROOT / "quant_system" / layer).rglob("*.py"))
        assert files, f"no files scanned for layer {layer}"  # guard against silent pass on renames
        for file in files:
            bad += [(str(file), *v) for v in violations(file.read_text(), file)]
    assert not bad


def test_backtest_and_models_do_not_read_rotation_leaders():
    bad = []
    for layer, needles in NO_READ.items():
        for file in (ROOT / "quant_system" / layer).rglob("*.py"):
            text = file.read_text()
            bad += [(str(file), n) for n in needles if n in text]
    assert not bad


def test_ban_map_catches_new_rules():
    strategy = "src/quant_system/strategy/x.py"
    assert violations("from quant_system.decision import x", strategy)
    ingestion = "src/quant_system/ingestion/x.py"
    assert violations("import quant_system.strategy.y", ingestion)
    assert not violations("import quant_system.domain.y", ingestion)


def test_scanner_catches_violations():
    path = "src/quant_system/strategy/x.py"
    for code in (
        "import quant_system.ingestion.x",
        "from quant_system.ingestion.x import y",
        "from quant_system import ingestion",
        "from ..ingestion import x",
        "def f():\n    from quant_system.ingestion.x import y",
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import quant_system.ingestion.x",
    ):
        assert violations(code, path), code
    assert not violations("from quant_system.domain import x\nfrom . import y", path)


def test_scanner_bans_display_only_packages_in_track_a_layers():
    for layer in ("strategy", "features", "backtest", "decision"):
        path = f"src/quant_system/{layer}/x.py"
        for code in (
            "from quant_system.board import sentiment",
            "import quant_system.events.calendar",
            "import quant_system.board",
            "from quant_system import events",
            "from quant_system.events import calendar",
            "from ..board import sentiment",
        ):
            assert violations(code, path), (layer, code)


def test_scanner_applies_layer_specific_boundaries():
    for layer, statement in (
        ("strategy", "from quant_system import decision"),
        ("features", "from ..decision import positions"),
        ("ingestion", "import quant_system.strategy.sector_rotation"),
        ("ingestion", "from .. import decision"),
    ):
        assert violations(statement, f"src/quant_system/{layer}/x.py"), statement

    assert not violations("from ..strategy import exits", "src/quant_system/decision/x.py")
    assert not violations("from .prices import PriceBar", "src/quant_system/ingestion/x.py")


MACRO_NAMES = (
    "query_macro_observations",
    "query_macro_release_dates",
    "query_manual_events",
    "refresh_macro_views",
    "macro_observations",
    "macro_release_dates",
    "macro_release_fetches",
    "manual_events",
    "write_macro_observations",
    "read_macro_observations",
    "quant_system.ingestion.fred",
    # B1.3 (D-C5)
    "federal_register_documents",
    "earnings_calendar_fetches",
    "earnings_calendar_upcoming",
    "query_federal_register_documents",
    "query_earnings_calendar_upcoming",
    "write_federal_register_documents",
    "read_federal_register_documents",
    "write_upcoming_earnings",
    "read_upcoming_earnings",
    "write_earnings_calendar_fetches",
    "read_earnings_calendar_fetches",
    "quant_system.ingestion.federal_register",
    "quant_system.ingestion.earnings_calendar",
    "quant_system.events",
    "events.calendar",
    "events.ics",
    "board.sentiment",
    "board.options",
    # B3 (D-S8): survey table, reader, series prefixes
    "survey_observations",
    "query_survey_observations",
    "write_survey_observations",
    "read_survey_observations",
    "COT_",
    "NAAIM_",
    "AAII_",
    # B5 (D-O7): option snapshots
    "option_quotes",
    "option_fetch_runs",
    "query_option_quotes",
    "write_option_quotes",
    "read_option_quotes",
    "write_option_fetch_runs",
    "read_option_fetch_runs",
    "quant_system.ingestion.options",
    # B6 (D-I19): industry data and the shared fetch bodies
    "industry_observations",
    "industry_fetch_runs",
    "refresh_industry_views",
    "query_industry_observations",
    "write_industry_observations",
    "read_industry_observations",
    "write_industry_fetch_runs",
    "read_industry_fetch_runs",
    "ingestion.industry",
    "board.industry",
    "board.macro",
    "info_sources",
    # GEX / DIX, display only
    "SQZME_",
    "ingestion.squeezemetrics",
)


def test_track_a_layers_never_reference_macro_data():
    """B1 is display only: no rule, gate, backtest, or Track A module may read it (D-B13)."""
    hits = []
    for layer in ("strategy", "features", "backtest", "decision"):
        files = list((ROOT / "quant_system" / layer).rglob("*.py"))
        assert files, f"no files scanned for layer {layer}"
        for file in files:
            text = file.read_text()
            hits += [(str(file), name) for name in MACRO_NAMES if name in text]
    assert not hits


UPCOMING_EARNINGS_NAMES = (
    "earnings_calendar_upcoming",
    "earnings_calendar_fetches",
    "query_earnings_calendar_upcoming",
    "read_upcoming_earnings",
    "write_upcoming_earnings",
    "quant_system.ingestion.earnings_calendar",
)


def test_blackout_module_never_reads_upcoming_earnings():
    """storage/events.py hosts earnings_blackout; the display-only table must not reach it."""
    text = (ROOT / "quant_system" / "storage" / "events.py").read_text()
    assert [name for name in UPCOMING_EARNINGS_NAMES if name in text] == []
