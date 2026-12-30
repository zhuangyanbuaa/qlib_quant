# ruff: noqa: RUF001
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / ".claude" / "skills" / "daily-brief"))

import score
from assemble import validate_check

NOW = datetime(2026, 12, 27, tzinfo=UTC)
DAYS = ("2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25")
EARLY = "2026-11-25T23:00:00+00:00"
LATE = "2026-12-26T00:00:00+00:00"


def bars(closes, symbol="AAA", days=DAYS, fetched=EARLY, **extra):
    row = {"split_factor": 1.0, "dividend": 0.0, "quality_flags": [], **extra}
    return pd.DataFrame(
        [
            {
                "symbol": symbol,
                "session_date_ny": pd.Timestamp(day),
                "close": close,
                "fetched_at_utc": pd.Timestamp(fetched),
                **row,
            }
            for day, close in zip(days, closes, strict=False)
        ]
    )


def window(mode="all", *conditions):
    return {
        "start": "2026-11-23",
        "end": "2026-11-25",
        "mode": mode,
        "conditions": [list(c) for c in conditions] or [["<", 105]],
    }


def pred(check, **extra):
    return {
        "session": "2026-11-20",
        "symbol": "AAA",
        "claim": "c",
        "data_cutoff_utc": "2026-11-26T00:00:00+00:00",
        "created_at": "2026-11-23T06:00:00+00:00",
        "check": check,
        **extra,
    }


def result(check, prices, **extra):
    return score.judge(pred(check, **extra), prices, NOW)[0]


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        (window("all", ["<", 105]), "命中"),
        (window("all", ["<", 103]), "未命中"),
        (window("any", [">", 103]), "命中"),
        (window("any", [">", 104]), "未命中"),
        (window("all", [">=", 101], ["<=", 104]), "命中"),
        (window("all", [">=", 102], ["<=", 104]), "未命中"),
        (window("any", [">", 102], ["<", 104]), "命中"),
        (window("any", [">", 104], ["<", 100]), "未命中"),
    ],
)
def test_window_checks(check, expected):
    assert result(check, bars([100, 101, 104, 103])) == expected


@pytest.mark.parametrize(("op", "expected"), [("<", "命中"), (">", "未命中")])
def test_relative(op, expected):
    check = {"end": "2026-11-25", "mode": "relative", "versus": "BBB", "op": op}
    prices = pd.concat([bars([100, 101, 102, 101]), bars([50, 51, 52, 53], "BBB")])
    assert result(check, prices) == expected


def test_later_readjustment_is_converted_back():
    old = bars([9.64], days=DAYS[:1], fetched="2026-11-23T05:00:00+00:00")
    new = bars([9.286628, 9.4, 9.2, 9.0843], fetched=LATE, quality_flags=["provider_revision"])
    outcome, detail = score.judge(
        pred(window("any", ["<", 9.28])),
        pd.concat([old, new]),
        NOW,
    )
    # Unconverted, 9.0843 would pass the threshold.
    assert outcome == "未命中" and "最低 9.4300" in detail and "复权系数 1.0381" in detail


@pytest.mark.parametrize(
    "refetched",
    [
        bars([90], days=DAYS[:1], fetched=LATE),
        bars([101], days=DAYS[1:2], fetched=LATE, quality_flags=["provider_revision"]),
    ],
)
def test_partial_refetch_is_inconsistent(refetched):
    prices = pd.concat([bars([100, 101, 102, 103]), refetched])
    outcome, detail = score.judge(pred(window()), prices, NOW)
    assert outcome == "无法核对" and "口径不一致" in detail and "update-prices" not in detail


@pytest.mark.parametrize("action", [{"dividend": 2.0}, {"split_factor": 1.5}])
def test_corporate_action_without_base_refetch(action):
    prices = pd.concat(
        [bars([100, 101, 102, 103]), bars([102], days=DAYS[2:3], fetched=LATE, **action)]
    )
    assert result(window(), prices) == "无法核对"
    # Refetched together, the whole series shares one basis.
    together = pd.concat(
        [bars([100, 101], fetched=LATE), bars([102, 103], days=DAYS[2:], fetched=LATE, **action)]
    )
    assert result(window(), pd.concat([bars([100], days=DAYS[:1]), together])) == "命中"


def test_missing_versus_and_missing_session_name_the_fix():
    check = {"end": "2026-11-25", "mode": "relative", "versus": "BBB", "op": "<"}
    for outcome, detail, symbol in (
        (*score.judge(pred(check), bars([100, 101, 102, 103]), NOW), "BBB"),
        (*score.judge(pred(window()), bars([100, 101], days=DAYS[::3]), NOW), "AAA"),
    ):
        assert outcome == "无法核对"
        assert f"uv run quant data update-prices --symbols {symbol}" in detail


def test_bad_bar_counts_as_missing():
    prices = bars([100, 101, 102, 103], is_stale=True)
    assert result(window(), prices) == "无法核对"


def test_written_after_the_window_opened():
    prices = bars([100, 101, 102, 103])
    late = "2026-11-23T14:30:00+00:00"
    assert result(window(), prices, created_at=late) == "无法核对"
    check = {"end": "2026-11-25", "mode": "relative", "versus": "BBB", "op": "<"}
    both = pd.concat([prices, bars([50, 51, 52, 53], "BBB")])
    assert result(check, both, created_at=late) == "无法核对"


@pytest.mark.parametrize(("op", "expected"), [(">=", "命中"), ("<", "未命中")])
def test_float32_close_on_the_threshold(op, expected):
    prices = bars([128.34] * 4).astype({"close": "float32"})
    outcome, detail = score.judge(pred(window("all", [op, 128.34])), prices, NOW)
    assert outcome == expected and "复权系数" not in detail


def test_local_timezone_fetch_times_compare_as_instants():
    # 08:30+09:00 is 2026-11-25T23:30Z, before the 2026-11-26T00:00Z cutoff.
    prices = bars([100, 101, 102, 103], fetched="2026-11-26T08:30:00+09:00")
    assert result(window(), prices) == "命中"


def test_price_break():
    assert result(window(), bars([100, 101, 40, 41])) == "无法核对"


def test_not_due_and_no_check():
    prices = bars([100, 101, 102, 103])
    early = datetime(2026, 11, 25, 12, tzinfo=UTC)
    assert score.judge(pred(window()), prices, early)[0] == "未到期"
    assert result(None, prices) == "无法核对"


@pytest.mark.parametrize("end", ["2026-1-5", "20261125", 20261125, None])
def test_non_canonical_dates(end):
    with pytest.raises(ValueError):
        validate_check({**window(), "end": end}, session="2026-11-20", symbol="AAA")


def write_log(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_legacy_checks(tmp_path):
    for (session, _), (symbol, check) in score.LEGACY_CHECKS.items():
        validate_check(check, session=session, symbol=symbol)
    assert len(score.LEGACY_CHECKS) == 6
    log = tmp_path / "predictions.jsonl"
    rows = [pred(None, symbol=symbol) for symbol in ("MU", "SPY")]
    for row in rows:
        del row["check"]
    write_log(log, rows)
    matched, mismatched = score.load(log)
    assert matched["check"] == score.LEGACY_CHECKS[("2026-11-20", 0)][1]
    assert "check" not in mismatched
    assert score.judge(mismatched, bars([]), NOW)[0] == "无法核对"


@pytest.mark.parametrize("bad", ["not json", "[]", '{"session": "2026-11-20"}'])
def test_corrupt_log_reports_the_line(tmp_path, capsys, bad):
    log = tmp_path / "predictions.jsonl"
    write_log(log, [pred(window())])
    log.write_text(log.read_text() + bad + "\n")
    with pytest.raises(SystemExit) as exit_info:
        score.load(log)
    assert exit_info.value.code == 2
    assert "第 2 行" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, ""])
def test_no_predictions(tmp_path, monkeypatch, capsys, content):
    if content is not None:
        (tmp_path / "predictions.jsonl").write_text(content)
    monkeypatch.setattr(score, "BRIEFS", tmp_path)
    score.main()
    assert capsys.readouterr().out == "没有预测\n"


def test_non_session_row_does_not_stop_the_others(tmp_path, monkeypatch, capsys):
    write_log(
        tmp_path / "predictions.jsonl", [pred(window(), session="2026-11-21"), pred(window())]
    )
    monkeypatch.setattr(score, "BRIEFS", tmp_path)
    monkeypatch.setattr(score, "load_prices", lambda *_: bars([100, 101, 102, 103]))
    score.main()
    first, second, summary = capsys.readouterr().out.splitlines()
    assert "无法核对" in first and "not an NYSE session" in first
    assert "→ 命中" in second and "命中 1，未命中 0，无法核对 1" in summary


def test_main_reads_versus_prices_from_parquet(tmp_path, monkeypatch, capsys):
    prices = pd.concat([bars([100, 101, 102, 101]), bars([50, 51, 52, 53], "BBB")])
    prices["available_at_utc"] = prices["fetched_at_utc"]
    root = tmp_path / "raw" / "prices"
    root.mkdir(parents=True)
    prices.to_parquet(root / "bars.parquet", index=False)
    check = {"end": "2026-11-25", "mode": "relative", "versus": "BBB", "op": "<"}
    write_log(tmp_path / "predictions.jsonl", [pred(check)])
    monkeypatch.setattr(score, "BRIEFS", tmp_path)
    monkeypatch.setattr(score, "get_settings", lambda: SimpleNamespace(resolved_data_dir=tmp_path))
    score.main()
    assert capsys.readouterr().out.splitlines() == [
        "2026-11-20 AAA c → 命中（涨跌幅 AAA +1.00%，BBB +6.00%）",
        "到期 1 条，命中 1，未命中 0，无法核对 0；未到期 0 条。样本不足，不能说明预测准不准",
    ]
