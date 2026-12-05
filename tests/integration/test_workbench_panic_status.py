import json
from pathlib import Path

import pytest
from test_daily_pipeline import Service, context

from quant_system.decision import panic_scan
from quant_system.decision.digest import DailyDigest
from quant_system.operations.digest_notifications import render_digest_notifications
from quant_system.operations.pipeline import run_daily_pipeline


def run(tmp_path, monkeypatch, scan):
    settings, kwargs = context(tmp_path)

    def fake(**args):
        if isinstance(scan, Exception):
            raise scan
        return scan(args["as_of"])

    monkeypatch.setattr("quant_system.decision.workbench.run_panic_scan", fake)
    result = run_daily_pipeline(
        settings, price_service=Service(), news_service=Service(), **kwargs
    )
    return json.loads(Path(result["report_path"]).read_text())


def test_panic_failure_does_not_change_status_but_is_visible(tmp_path, monkeypatch):
    blocked = lambda day: panic_scan._blocked(day, day, ["recent_gap:^VIX:2026-06-01"])  # noqa: E731
    ok = run(tmp_path / "a", monkeypatch, blocked)
    bad = run(tmp_path / "b", monkeypatch, RuntimeError("duckdb is locked"))
    assert ok["status"] == bad["status"]  # the panic section never enters the DEGRADED decision
    assert ok["digest"]["status"] == bad["digest"]["status"]
    assert ok["digest"]["panic_reentry"]["status"] == "BLOCKED"
    assert bad["digest"]["panic_reentry"]["status"] == "UNAVAILABLE"
    assert ok["digest"]["data_health"]["panic_reentry"] == {
        "status": "BLOCKED", "reasons": ["recent_gap:^VIX:2026-06-01"],
    }  # fmt: skip
    health = bad["digest"]["data_health"]["panic_reentry"]
    assert health["status"] == "UNAVAILABLE" and "duckdb is locked" in health["reasons"][0]
    assert Path(bad["artifacts"]["digest_json"]).exists()  # publish_digest went through
    pages = "\n".join(render_digest_notifications(DailyDigest.model_validate(bad["digest"])))
    assert "恐慌小节" in pages and "UNAVAILABLE" in pages


@pytest.mark.parametrize("which", ["ok", "bad"])
def test_digest_markdown_carries_the_panic_section(tmp_path, monkeypatch, which):
    scan = (
        RuntimeError("boom")
        if which == "bad"
        else (lambda day: panic_scan._blocked(day, day, ["x"]))
    )
    daily = run(tmp_path, monkeypatch, scan)
    text = Path(daily["artifacts"]["digest_markdown"]).read_text()
    assert "## 恐慌再入场" in text
