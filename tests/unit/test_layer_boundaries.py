"""Per-layer import bans (R0.1) and the rotation_leaders reader rule.

Limitation: only direct imports are checked; transitive dependencies are not.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "src"
LAYERS = ("strategy", "features", "backtest", "models", "decision", "domain", "storage", "quality")
INGESTION = "quant_system.ingestion"
BAN_MAP = {
    **dict.fromkeys(LAYERS, (INGESTION,)),
    "strategy": (INGESTION, "quant_system.decision"),
    "features": (INGESTION, "quant_system.decision"),
    "ingestion": ("quant_system.strategy", "quant_system.decision"),
}
# Display / scan-only lists that backtests and models must never read.
NO_READ = {"backtest": ("rotation_leaders",), "models": ("rotation_leaders",)}


def _banned(name, banned=(INGESTION,)):
    return any(name == ban or name.startswith(ban + ".") for ban in banned)


def violations(source, path, banned=(INGESTION,)):
    parts = list(Path(path).with_suffix("").parts)
    package = parts[parts.index("quant_system") : -1]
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
        found += [(node.lineno, n) for n in names if _banned(n, banned)]
    return found


def test_layers_respect_the_ban_map():
    bad = []
    for layer, banned in BAN_MAP.items():
        files = list((ROOT / "quant_system" / layer).rglob("*.py"))
        assert files, f"no files scanned for layer {layer}"  # guard against silent pass on renames
        for file in files:
            bad += [(str(file), *v) for v in violations(file.read_text(), file, banned)]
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
    assert violations("from quant_system.decision import x", strategy, BAN_MAP["strategy"])
    ingestion = "src/quant_system/ingestion/x.py"
    assert violations("import quant_system.strategy.y", ingestion, BAN_MAP["ingestion"])
    assert not violations("import quant_system.domain.y", ingestion, BAN_MAP["ingestion"])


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
