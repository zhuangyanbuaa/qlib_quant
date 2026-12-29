import json

from federal_register_helpers import page_payload
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.ingestion.factory import build_federal_register_adapter as real_build
from quant_system.settings import get_settings
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()


def test_federal_register_cli_writes_each_query_and_resumes(tmp_path, monkeypatch) -> None:
    calls = []

    def transport(url, params, timeout):
        calls.append(dict(params))
        return page_payload()

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_federal_register_adapter",
        lambda settings, config: real_build(settings, config, transport=transport),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "federal-register"])
        assert result.exit_code == 0, result.output
        summary = json.loads(result.output)["queries"]
        assert [q["query"] for q in summary] == [
            "bis_all",
            "semiconductor_terms:semiconductor",
            "semiconductor_terms:export controls",
            "semiconductor_terms:tariff semiconductor",
        ]
        assert all(q["pages"] == 1 and q["documents"] == 1 for q in summary)
        assert len(calls) == 4
        table = ParquetRepository(tmp_path / "data").read_federal_register_documents()
        assert table.num_rows == 4
        assert set(table.column("matched_query").to_pylist()) == {q["query"] for q in summary}
        # a later run resumes from the stored maximum publication date minus 7 days
        again = runner.invoke(app, ["data", "federal-register"])
        assert again.exit_code == 0, again.output
        assert calls[4]["conditions[publication_date][gte]"] == "2026-12-10"
    finally:
        get_settings.cache_clear()


def test_federal_register_cli_stops_on_first_failure(tmp_path, monkeypatch) -> None:
    from quant_system.ingestion.base import ProviderUnavailableError

    calls = []

    def failing(url, params, timeout):
        calls.append(1)
        raise ProviderUnavailableError("HTTP 403")

    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(
        "quant_system.operations.info_sources.build_federal_register_adapter",
        lambda settings, config: real_build(settings, config, transport=failing),
    )
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["data", "federal-register"])
    finally:
        get_settings.cache_clear()
    assert result.exit_code == 1 and len(calls) == 1
    assert "HTTP 403" in result.output
