"""Keep ingestion, features, strategy, and decision dependencies directional.

Limitation: only direct imports are checked; transitive dependencies are not.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "src"
BANNED_BY_LAYER = {
    "strategy": ("quant_system.ingestion", "quant_system.decision"),
    "features": ("quant_system.ingestion", "quant_system.decision"),
    "backtest": ("quant_system.ingestion",),
    "models": ("quant_system.ingestion",),
    "decision": ("quant_system.ingestion",),
    "domain": ("quant_system.ingestion",),
    "storage": ("quant_system.ingestion",),
    "quality": ("quant_system.ingestion",),
    "ingestion": ("quant_system.strategy", "quant_system.decision"),
}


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
