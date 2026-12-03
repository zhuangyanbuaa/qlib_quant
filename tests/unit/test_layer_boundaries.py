"""Layers must not import the download layer.

Limitation: only direct imports are checked; transitive dependencies are not.
"""

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2] / "src"
LAYERS = ("strategy", "features", "backtest", "models", "decision", "domain", "storage", "quality")
BANNED = "quant_system.ingestion"


def _banned(name):
    return name == BANNED or name.startswith(BANNED + ".")


def violations(source, path):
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
        found += [(node.lineno, n) for n in names if _banned(n)]
    return found


def test_layers_do_not_import_ingestion():
    bad = []
    for layer in LAYERS:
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
