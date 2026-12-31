import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / ".claude" / "skills" / "daily-brief" / "symbols.py"
spec = importlib.util.spec_from_file_location("symbols", SCRIPT)
symbols = importlib.util.module_from_spec(spec)
spec.loader.exec_module(symbols)


def setup(tmp_path, monkeypatch, held, returncode=0, reports=()):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "configs/universe").mkdir(parents=True)
    (tmp_path / "configs/portfolio").mkdir(parents=True)
    (tmp_path / "configs/universe/leverage_overlay_universe.yaml").write_text(
        "pairs:\n"
        "  - {underlying_symbol: MU, leveraged_etf_symbol: MUU}\n"
        "  - {underlying_symbol: NVDA, leveraged_etf_symbol: NVDL}\n"
    )
    (tmp_path / "configs/portfolio/risk_limits.yaml").write_text(
        "leverage_overrides:\n  SNDU: {underlying: SNDK, multiplier: 2}\n"
    )
    for i, (status, mtime, positions) in enumerate(reports):
        d = tmp_path / "data/reports/daily" / f"s{i}" / "r"
        d.mkdir(parents=True)
        f = d / "portfolio_risk.json"
        f.write_text(json.dumps({"status": status, "positions": positions}))
        os.utime(f, (mtime, mtime))
    out = json.dumps({"open_positions": [{"symbol": s} for s in held]})
    monkeypatch.setattr(
        symbols.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, returncode, out, "boom"),
    )


def test_journal_failure_exits(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, [], returncode=1)
    with pytest.raises(SystemExit, match="boom"):
        symbols.build()


def test_leverage_universe_maps_underlying(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, ["MUU"])
    assert symbols.build() == {"SPY", "QQQ", "SOXX", "MUU", "MU"}


def test_leverage_override_maps_underlying(tmp_path, monkeypatch):
    setup(tmp_path, monkeypatch, ["SNDU"])
    assert {"SNDU", "SNDK"} <= symbols.build()


def test_blocked_report_skipped(tmp_path, monkeypatch):
    pos = lambda s: [{"symbol": s, "underlying": s}]  # noqa: E731
    setup(
        tmp_path,
        monkeypatch,
        [],
        reports=[("OK", 100, pos("AAA")), ("BLOCKED", 200, pos("BBB"))],
    )
    got = symbols.build()
    assert "AAA" in got and "BBB" not in got


def test_main_prints_sorted(tmp_path, monkeypatch, capsys):
    setup(tmp_path, monkeypatch, ["MUU", "SNDU"])
    symbols.main()
    assert capsys.readouterr().out == "MU,MUU,QQQ,SNDK,SNDU,SOXX,SPY\n"
