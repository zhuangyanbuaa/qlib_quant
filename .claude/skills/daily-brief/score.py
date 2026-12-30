"""Score the expired predictions in predictions.jsonl against local prices. Read-only."""

# ruff: noqa: RUF001
import json
import operator
import sys
from collections import Counter
from datetime import UTC, date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
from assemble import BRIEFS, validate_check

from quant_system.decision.watchlist import PRICE_BREAK_RATIO
from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import price_quality_mask
from quant_system.settings import get_settings
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository

OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
HIT, MISS, UNKNOWN, PENDING = "命中", "未命中", "无法核对", "未到期"


def _window(start: str, end: str, mode: str, *conditions: list) -> dict:
    return {"start": start, "end": end, "mode": mode, "conditions": list(conditions)}


# Predictions logged before `check` existed, transcribed by hand from their claims.
LEGACY_CHECKS = {
    ("2026-11-20", 0): ("MU", _window("2026-11-23", "2026-12-04", "all", ["<=", 786.65])),
    ("2026-11-20", 1): ("QQQ", _window("2026-11-27", "2026-11-27", "all", ["<", 710.88])),
    ("2026-11-20", 2): ("MUU", _window("2026-11-23", "2026-12-04", "any", ["<", 9.28])),
    ("2026-12-29", 0): ("QQQ", _window("2026-12-30", "2027-01-06", "all", ["<", 688.98])),
    ("2026-12-29", 1): (
        "SOXX",
        _window("2026-12-30", "2027-01-06", "all", [">=", 128.34], ["<=", 149.05]),
    ),
    ("2026-12-29", 2): (
        "SOXX",
        {"end": "2027-01-08", "mode": "relative", "versus": "QQQ", "op": "<"},
    ),
}


def _series(
    prices: pd.DataFrame, symbol: str, days: list[date], cutoff: datetime
) -> tuple[pd.Series, float] | str:
    """Latest closes from the base session to the end, and the close the prediction saw."""
    rows = prices.loc[prices["symbol"] == symbol]
    if not rows.empty:
        rows = rows.loc[price_quality_mask(rows)]
    rows = rows.assign(
        day=pd.to_datetime(rows["session_date_ny"]).dt.date,
        fetched=pd.to_datetime(rows["fetched_at_utc"], utc=True),
    ).sort_values("fetched", kind="stable")
    latest = rows.drop_duplicates("day", keep="last").set_index("day")
    if missing := [day for day in days if day not in latest.index]:
        return (
            f"缺 {symbol} {len(missing)} 个交易日的价格（首个 {missing[0]}），"
            f"补数据：uv run quant data update-prices --symbols {symbol}"
        )
    base = days[0]
    seen = rows.loc[(rows["day"] == base) & (rows["fetched"] <= cutoff)]
    if seen.empty:
        return f"缺 {symbol} 在预测时可见的 {base} 收盘价"
    then = float(seen["close"].iloc[-1])
    window = latest.loc[days]
    close = window["close"].astype(float)
    step = close / close.shift()
    if ((step >= PRICE_BREAK_RATIO) | (1 / step >= PRICE_BREAK_RATIO)).any():
        return f"{symbol} 价格断层"
    revised = window["quality_flags"].map(lambda flags: "provider_revision" in list(flags))
    # shortcut: a dividend under 0.5% left unrefetched goes unseen; read the closes near a threshold
    action = (window["split_factor"] != 1) | (window["dividend"] / close > 0.005)
    action.iloc[0] = close.iloc[0] != then
    trigger = revised | action
    if trigger.any() and (window["fetched"] < window.loc[trigger, "fetched"].max()).any():
        return f"{symbol} 价格口径不一致"
    return close, then


def judge(pred: dict, prices: pd.DataFrame, now: datetime) -> tuple[str, str]:
    check, session, symbol = pred.get("check"), pred["session"], pred["symbol"]
    try:
        validate_check(check, session=session, symbol=symbol)
    except ValueError as error:
        return UNKNOWN, f"没有可用的 check：{error}"
    clock = NyseSessionClock()
    end = date.fromisoformat(check["end"])
    if end > clock.latest_completed_session(now):
        return PENDING, f"到期日 {end}"
    days = [day.date() for day in clock.calendar.sessions_in_range(session, check["end"])]
    relative = check["mode"] == "relative"
    cutoff = datetime.fromisoformat(pred["data_cutoff_utc"])
    found = []
    for name in (symbol, check["versus"]) if relative else (symbol,):
        result = _series(prices, name, days, cutoff)
        if isinstance(result, str):
            return UNKNOWN, result
        found.append(result)
    first = clock.calendar.next_session(session) if relative else check["start"]
    if datetime.fromisoformat(pred["created_at"]) >= clock.calendar.session_open(first):
        return UNKNOWN, "预测写于窗口开盘之后，结果可能已知"
    if relative:
        own, other = (close.iloc[-1] / close.iloc[0] - 1 for close, _ in found)
        held = OPS[check["op"]](own, other)
        detail = f"涨跌幅 {symbol} {own:+.2%}，{check['versus']} {other:+.2%}"
    else:
        close, then = found[0]
        start = date.fromisoformat(check["start"])
        # Restate in the price basis the threshold was taken from.
        factor = then / close.iloc[0]
        # Closes are stored as float32: round so a close on the threshold compares as equal.
        window = (close[close.index >= start] * factor).round(3)
        passed = [
            all(OPS[op](value, limit) for op, limit in check["conditions"]) for value in window
        ]
        held = all(passed) if check["mode"] == "all" else any(passed)
        detail = f"换算后收盘最低 {window.min():.4f}，最高 {window.max():.4f}"
        if round(factor, 4) != 1:
            detail += f"，复权系数 {factor:.4f}"
    return (HIT if held else MISS), detail


def load(log: Path) -> list[dict]:
    if not log.is_file():
        return []
    preds, seen = [], Counter()
    for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
        try:
            pred = json.loads(line)
            date.fromisoformat(pred["session"])
            for key in ("data_cutoff_utc", "created_at"):
                if datetime.fromisoformat(pred[key]).tzinfo is None:
                    raise ValueError(key)
            if not isinstance(pred["symbol"], str) or not isinstance(pred["claim"], str):
                raise TypeError("symbol and claim must be strings")
        except (ValueError, KeyError, TypeError):
            print(f"predictions.jsonl 第 {number} 行损坏", file=sys.stderr)
            raise SystemExit(2) from None
        index = seen[pred["session"]]
        seen[pred["session"]] += 1
        legacy = LEGACY_CHECKS.get((pred["session"], index))
        if "check" not in pred and legacy and legacy[0] == pred["symbol"]:
            pred["check"] = legacy[1]
        preds.append(pred)
    return preds


def load_prices(preds: list[dict], data_root: Path, now: datetime) -> pd.DataFrame:
    symbols = {pred["symbol"] for pred in preds}
    for pred in preds:
        check = pred.get("check")
        if isinstance(check, dict) and isinstance(check.get("versus"), str):
            symbols.add(check["versus"])
    # Private database so a running job cannot lock us out.
    with (
        TemporaryDirectory() as scratch,
        DuckDBAnalytics(
            Path(scratch) / "prices.duckdb", ParquetRepository(data_root).daily_prices_root
        ) as analytics,
    ):
        analytics.refresh_views()
        return analytics.query_price_versions(
            tuple(sorted(symbols)),
            start_date=min(date.fromisoformat(pred["session"]) for pred in preds),
            end_date=now.date(),
            cutoff_utc=now,
        )


def main() -> None:
    preds = load(BRIEFS / "predictions.jsonl")
    if not preds:
        print("没有预测")
        return
    now = datetime.now(UTC)
    prices = load_prices(preds, get_settings().resolved_data_dir, now)
    count = Counter()
    for pred in preds:
        result, detail = judge(pred, prices, now)
        count[result] += 1
        print(f"{pred['session']} {pred['symbol']} {pred['claim']} → {result}（{detail}）")
    judged = count[HIT] + count[MISS]
    summary = (
        f"到期 {judged + count[UNKNOWN]} 条，命中 {count[HIT]}，未命中 {count[MISS]}，"
        f"无法核对 {count[UNKNOWN]}；未到期 {count[PENDING]} 条"
    )
    if judged < 30:
        summary += "。样本不足，不能说明预测准不准"
    print(summary)


if __name__ == "__main__":
    main()
