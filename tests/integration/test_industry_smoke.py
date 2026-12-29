# ruff: noqa: RUF001
"""B6 industry smoke: fake transports -> raw Parquet -> DuckDB -> industry.json -> board rows."""

import json
from datetime import UTC, datetime
from pathlib import Path

from apps.decision_dashboard import industry_to_rows

from quant_system.operations import info_sources
from quant_system.settings import Settings
from quant_system.storage.parquet import ParquetRepository

FIXTURES = Path(__file__).parents[1] / "fixtures" / "industry"
NOW = datetime(2027, 1, 4, 23, 5, tzinfo=UTC)


def industry_transport(url, headers, timeout, max_bytes):
    if "twse" in url:
        name = "twse_t187ap05.json"
    elif "census" in url:
        name = "census_privsatime.xlsx"
    elif "epoch" in url:
        name = "epoch_data_centers.csv"
    elif "RemainingPerformance" in url:
        name = "sec_msft_rpo.json"
    elif "CIK0001018724" in url:
        name = "sec_amzn_capex.json"
    else:
        name = "sec_msft_capex.json"
    return (FIXTURES / name).read_bytes()


def test_industry_end_to_end(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path, sec_user_agent="test-client ops@test.invalid"
    )
    for source in ("twse", "census", "epoch", "sec_xbrl"):
        result = info_sources.industry_fetch(
            settings, source, now_utc=NOW, transport=industry_transport
        )
        assert result["status"] == "SUCCESS", result
    assert ParquetRepository(tmp_path).read_industry_observations().num_rows

    written = info_sources.industry_board(settings, now_utc=NOW)
    assert written["session"] == "2027-01-04"
    board = json.loads(Path(written["json"]).read_text())
    rows = {row["指标"]: row for row in industry_to_rows(board["series"])}
    revenue = rows["台积电月营收"]
    assert revenue["单位"] == "十亿新台币" and revenue["最新值"] != "缺失"
    assert revenue["同比"].endswith("%") and revenue["录入方式"] == "接口"
    assert rows["AI 数据中心当前用电功率"]["说明"].startswith("Epoch AI")
    assert "口径比其他公司宽" in rows["亚马逊资本开支（单季）"]["说明"]
    missing = rows["台湾外销订单"]
    assert (missing["最新值"], missing["前值"], missing["同比"]) == ("缺失", "", "")
