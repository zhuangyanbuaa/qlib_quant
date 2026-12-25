"""Checkpoint R0 data gate: data table, split check, availability and raw-vs-snapshot seam.

Reads raw Parquet and one research snapshot only. No strategy returns are computed.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from quant_system.backtest.exit_study import DEV_ENTRY_END, DEV_ENTRY_START, _calendar, to_json
from quant_system.features.relative_strength import build_relative_strength_features
from quant_system.features.risk_appetite import build_risk_appetite_features
from quant_system.features.session_bars import mask_gap_features, prepare_session_bars
from quant_system.features.technical import build_technical_features
from quant_system.quality.prices import price_quality_mask
from quant_system.storage.duckdb import DuckDBAnalytics
from quant_system.storage.parquet import ParquetRepository
from quant_system.storage.snapshots import read_price_snapshot, snapshot_directory
from quant_system.strategy.trend_gate import VARIANTS, raw_market_gate, raw_semis_gate
from quant_system.universe.config import RotationConfig

SEMIS_SYMBOL = "SOXX"
RISK_SYMBOLS_REQUIRED = ("^VIX", "^VIX3M", "HYG", "IEF")
# Direxion announcements (2019 / 2020: search summaries only) and existing raw data.
KNOWN_SPLITS = {
    "SOXL": (date(2015, 5, 20), date(2021, 3, 2)),
    "SOXS": (
        date(2015, 5, 20),
        date(2017, 5, 1),
        date(2019, 6, 28),
        date(2020, 8, 28),
        date(2022, 3, 28),
        date(2024, 4, 15),
        date(2026, 3, 5),
        date(2026, 7, 15),
    ),
}
MAX_SPLIT_DAY_MOVE = 0.5
G2_LATEST_START = date(2010, 3, 1)
RATIO_STEP = 1e-6
SYMBOL_FEATURES = ("ma200_slope20", "high_close_252", "high_close_50_prior")
CROSS_FEATURES = (
    "return63",
    "return126",
    "rank63",
    "rank126",
    "composite_score",
    "composite_rank",
    "composite_rank_change20",
    "absolute_filter",
)
RISK_FEATURES = ("vix_term", "credit_ratio", "credit_ratio_ma50")
SEAM_NOTE = (
    "A zero difference only describes today: most raw bars were fetched recently in one go, so"
    " seams that build up from later ex-dividend refreshes cannot be seen here."
)


def run_data_gate(
    repository: ParquetRepository,
    database_path: Path,
    snapshot_run_id: str,
    rotation: RotationConfig,
) -> dict:
    directory = snapshot_directory(repository.data_root, snapshot_run_id)
    if not (directory / "manifest.json").is_file():
        raise FileNotFoundError(f"price snapshot not found: {snapshot_run_id}")
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    symbols = tuple(manifest["symbols"])
    required = {*rotation.sector_etfs, rotation.benchmark, *RISK_SYMBOLS_REQUIRED}
    if missing := sorted(required - set(symbols)):
        raise ValueError(f"snapshot lacks required symbols: {', '.join(missing)}")
    if "first_session_by_symbol" not in manifest:
        raise ValueError("snapshot manifest lacks first_session_by_symbol")
    start, end = date.fromisoformat(manifest["start"]), date.fromisoformat(manifest["end"])
    fetched_at = datetime.fromisoformat(manifest["fetched_at"])
    sessions = _calendar(start, end)

    snapshot = read_price_snapshot(
        repository.data_root,
        snapshot_run_id,
        symbols,
        start_date=start,
        end_date=end,
        cutoff_utc=fetched_at,
    )
    raw = _read_raw(repository, database_path, symbols, start, end, fetched_at)
    if raw.empty:
        raise ValueError("no raw rows visible at the snapshot fetch time")

    snap_side = _side(snapshot, sessions, symbols, rotation)
    raw_side = _side(raw, sessions, symbols, rotation)

    vix3m = manifest["first_session_by_symbol"].get("^VIX3M")
    keep_g2 = _keep_g2(vix3m)
    return {
        "meta": {
            "snapshot_run_id": snapshot_run_id,
            "start": manifest["start"],
            "end": manifest["end"],
            "fetched_at": manifest["fetched_at"],
            "rotation_version": rotation.version,
        },
        "symbols": _symbol_table(snapshot, manifest),
        "split_check": _split_check(snapshot, sessions),
        "g2": {"vix3m_first_session": vix3m, "kept": keep_g2},
        **_availability(snap_side),
        "seam": _seam(snap_side, raw_side, snapshot, raw, sessions, keep_g2),
    }


def _keep_g2(vix3m_first: str | None) -> bool:
    return vix3m_first is not None and date.fromisoformat(vix3m_first) <= G2_LATEST_START


def _read_raw(repository, database_path, symbols, start, end, fetched_at) -> pd.DataFrame:
    """Latest raw version per bar, as of the snapshot fetch, so reruns give the same answer."""
    with DuckDBAnalytics(database_path, repository.daily_prices_root) as analytics:
        analytics.refresh_views()
        versions = analytics.query_price_versions(
            symbols, start_date=start, end_date=end, cutoff_utc=fetched_at
        )
    visible = versions[pd.to_datetime(versions["fetched_at_utc"], utc=True) <= fetched_at]
    # query_price_versions orders by fetched_at_utc, filename: the last row is the newest.
    return visible.drop_duplicates(["symbol", "session_date_ny"], keep="last")


def _side(prices, sessions, symbols, rotation) -> dict:
    """Features, availability and rule inputs from one price source."""
    bars = prepare_session_bars(prices, sessions, symbols=symbols)
    technical = build_technical_features(bars, benchmark_symbol=rotation.benchmark)
    technical = pd.concat(
        [mask_gap_features(part) for _, part in technical.groupby("symbol", sort=False)]
    ).set_index(["session_date_ny", "symbol"])
    columns = {
        name: technical[name].unstack("symbol").reindex(index=sessions, columns=list(symbols))
        for name in ("close", "ma50", "ma200", *SYMBOL_FEATURES)
    }

    strength = build_relative_strength_features(
        prices,
        sector_symbols=rotation.sector_etfs,
        sessions=sessions,
        breadth_symbols=rotation.breadth_members,
        rank_change_lookback=rotation.rank_change_lookback,
    )
    strength["absolute_filter"] = strength["absolute_filter"].astype("Float64")
    etfs = list(rotation.sector_etfs)
    cross = {
        name: strength.pivot(index="session_date_ny", columns="symbol", values=name)
        .reindex(index=sessions, columns=etfs)
        .astype(float)
        for name in CROSS_FEATURES
    }
    breadth = strength.groupby("session_date_ny")["breadth"].first().reindex(sessions)
    risk = build_risk_appetite_features(prices, sessions=sessions)

    features = {name: columns[name] for name in SYMBOL_FEATURES} | cross
    features["breadth"] = breadth.to_frame("all")
    for name in RISK_FEATURES:
        features[name] = risk.set_index("session_date_ny")[[name]].set_axis(["all"], axis=1)

    def rows(symbol: str) -> pd.DataFrame:
        own = {
            name: columns[name].get(symbol, np.nan)
            for name in ("close", "ma50", "ma200", "ma200_slope20")
        }
        return pd.DataFrame(own, index=sessions).rename_axis("session_date_ny").reset_index()

    spy, soxx = rows(rotation.benchmark), rows(SEMIS_SYMBOL)
    gates = {}
    for variant in VARIANTS:
        gates[f"market_{variant}"] = raw_market_gate(spy, breadth, variant=variant, risk=risk)
        gates[f"semis_{variant}"] = raw_semis_gate(soxx, variant=variant, risk=risk)
    gates = {name: frame.set_index("session_date_ny") for name, frame in gates.items()}

    def flag(value: pd.DataFrame, *sources: pd.DataFrame) -> pd.DataFrame:
        """1 / 0 where every source value exists, else NaN (missing is not False)."""
        known = sources[0].notna()
        for source in sources[1:]:
            known &= source.notna()
        return value.astype(float).where(known)

    rank, change = cross["composite_rank"], cross["composite_rank_change20"]
    close, ma50 = columns["close"][etfs], columns["ma50"][etfs]
    inputs = {
        "composite_rank_le3": flag(rank <= 3, rank),
        "composite_rank_gt6": flag(rank > 6, rank),
        "composite_rank_change20_sign": np.sign(change),
        "absolute_filter": cross["absolute_filter"],
        "close_gt_ma50": flag(close > ma50, close, ma50),
        "breadth_ge50": flag(features["breadth"] >= 0.5, features["breadth"]),
    }
    for gate, frame in gates.items():
        for term in frame.columns.drop("inputs_available"):
            values = frame[[term]].set_axis(["all"], axis=1).astype(object)
            inputs[f"{gate}.{term}"] = values.where(values.notna(), np.nan)

    available = {
        "composite_rank": rank.notna().all(axis=1),
        "composite_rank_change20": change.notna().all(axis=1),
        "breadth": breadth.notna(),
        **{name: frame["inputs_available"] for name, frame in gates.items()},
    }
    return {"features": features, "inputs": inputs, "available": available, "gates": gates}


def _symbol_table(snapshot: pd.DataFrame, manifest: dict) -> dict:
    passed = price_quality_mask(snapshot)
    day = pd.to_datetime(snapshot["session_date_ny"])
    table = {}
    for symbol in manifest["symbols"]:
        own = snapshot["symbol"] == symbol
        if not own.any():
            continue
        first, last = day[own].min().date(), day[own].max().date()
        missing = manifest["missing_sessions_by_symbol"].get(symbol, [])
        rows, failed = int(own.sum()), int((~passed[own]).sum())
        table[symbol] = {
            "first_session": first.isoformat(),
            "last_session": last.isoformat(),
            "rows": rows,
            "missing_count": len(missing),
            "missing_sessions": missing,
            "mask_fail_share": failed / rows,
            "bad_bar_share": (len(missing) + failed) / len(_calendar(first, last)),
        }
    return table


def _split_check(snapshot: pd.DataFrame, sessions: pd.DatetimeIndex) -> dict:
    result = {}
    for symbol, known in KNOWN_SPLITS.items():
        own = snapshot[snapshot["symbol"] == symbol]
        if own.empty:
            result[symbol] = {"passed": False, "error": "not_in_snapshot", "splits": [],
                              "unlisted_splits": [], "other_large_moves": []}  # fmt: skip
            continue
        own = own.set_index(pd.to_datetime(own["session_date_ny"]))
        close = own["close"].where(price_quality_mask(own)).reindex(sessions)
        move = close / close.shift(1) - 1
        recorded = own.index[own["split_factor"] != 1]
        listed = pd.DatetimeIndex(
            [d for d in known if sessions[0] <= pd.Timestamp(d) <= sessions[-1]]
        )
        splits = []
        for day in recorded.union(listed):
            value = move.get(day, np.nan)
            if pd.isna(close.get(day, np.nan)):
                problem = "missing_bar"
            elif day not in recorded:
                problem = "missing_split_record"
            elif pd.isna(value):
                problem = "missing_previous_bar"
            elif abs(value) >= MAX_SPLIT_DAY_MOVE:
                problem = "large_move"
            else:
                problem = None
            splits.append({"session": day.date().isoformat(), "move": value, "problem": problem})
        large = move[move.abs() >= MAX_SPLIT_DAY_MOVE].drop(
            recorded.union(listed), errors="ignore"
        )
        result[symbol] = {
            "passed": all(s["problem"] is None for s in splits),
            "splits": splits,
            "unlisted_splits": [d.date().isoformat() for d in recorded.difference(listed)],
            "other_large_moves": [
                {"session": d.date().isoformat(), "move": v} for d, v in large.items()
            ],
        }
    return result


def _dev_mask(index: pd.DatetimeIndex) -> np.ndarray:
    return (index >= pd.Timestamp(DEV_ENTRY_START)) & (index <= pd.Timestamp(DEV_ENTRY_END))


def _availability(side: dict) -> dict:
    """Shares over every dev session: a session the snapshot does not cover is unavailable."""
    dev = _calendar(DEV_ENTRY_START, DEV_ENTRY_END)
    frame = pd.DataFrame(side["available"]).reindex(dev, fill_value=False).astype(bool)
    return {
        "availability": [
            {"year": int(year), "sessions": len(part), **part.mean().to_dict()}
            for year, part in frame.groupby(frame.index.year)
        ],
        "unavailable_dates": {
            name: [d.date().isoformat() for d in dev[~frame[name].to_numpy()]] for name in frame
        },
    }


def _seam(snap_side, raw_side, snapshot, raw, sessions, keep_g2) -> dict:
    features = {}
    for name, mine in snap_side["features"].items():
        gap = (raw_side["features"][name] - mine).abs().stack().dropna()
        if gap.empty:
            features[name] = {"max_abs_diff": None, "session": None, "symbol": None}
            continue
        day, symbol = gap.idxmax()
        features[name] = {
            "max_abs_diff": float(gap.max()),
            "session": day.date().isoformat(),
            "symbol": None if symbol == "all" else symbol,
        }

    inputs = {}
    any_diff = np.zeros(len(sessions), dtype=bool)
    value_diff = np.zeros(len(sessions), dtype=bool)
    for name, mine in snap_side["inputs"].items():
        if not keep_g2 and "_G2." in name:
            continue
        other = raw_side["inputs"][name]
        both = mine.notna() & other.notna()
        differs = (both & (mine != other)).any(axis=1).to_numpy()
        one_sided = (mine.notna() ^ other.notna()).any(axis=1).to_numpy()
        both = both.any(axis=1).to_numpy()
        if not (both & _dev_mask(sessions)).any():
            raise ValueError(f"no dev session has rule input {name} on both sides")
        either = differs | one_sided
        any_diff |= either
        value_diff |= differs
        inputs[name] = {
            "both_available_sessions": int(both.sum()),
            "value_differs_sessions": int(differs.sum()),
            "one_sided_sessions": int(one_sided.sum()),
            "differing_sessions": int(either.sum()),
            "first_dates": [d.date().isoformat() for d in sessions[either][:20]],
        }
    return {
        "note": SEAM_NOTE,
        "features": features,
        "inputs": inputs,
        "closes": _close_ratios(snapshot, raw),
        "differing_sessions": int(any_diff.sum()),
        "value_differing_sessions": int(value_diff.sum()),
        "live_input_path": "blocked_until_amendment" if any_diff.any() else "raw",
    }


def _close_ratios(snapshot: pd.DataFrame, raw: pd.DataFrame) -> dict:
    def closes(frame):
        usable = frame[price_quality_mask(frame)]
        return usable.set_index(["symbol", pd.to_datetime(usable["session_date_ny"])])["close"]

    ratio = (closes(raw) / closes(snapshot)).dropna().sort_index()
    runs = raw.groupby("symbol")["ingestion_run_id"].nunique()
    return {
        symbol: {
            "common_sessions": len(part),
            "max_abs_deviation": float((part - 1).abs().max()),
            "steps": int((part.diff().abs() > RATIO_STEP).sum()),
            "raw_fetch_runs": int(runs[symbol]),
        }
        for symbol, part in ratio.groupby(level=0)
    }


def _table(header: list[str], rows: list[list]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for row in rows:
        cells = (
            "n/a" if v is None else f"{v:.6g}" if isinstance(v, float) else str(v) for v in row
        )
        lines.append("| " + " | ".join(cells) + " |")
    return lines


def render_markdown(report: dict) -> str:
    meta, seam = report["meta"], report["seam"]
    lines = [
        "# R0 data gate",
        "",
        f"- snapshot_run_id: {meta['snapshot_run_id']}",
        f"- sessions {meta['start']}..{meta['end']}; fetched {meta['fetched_at']}",
        f"- G2 kept: {report['g2']['kept']} (^VIX3M from {report['g2']['vix3m_first_session']})",
        f"- live_input_path: {seam['live_input_path']}; differing sessions"
        f" {seam['differing_sessions']} (value differs {seam['value_differing_sessions']})",
        f"- {seam['note']}",
        "",
        "## Data",
        "",
    ]
    columns = ["first_session", "last_session", "rows", "missing_count"]
    columns += ["mask_fail_share", "bad_bar_share"]
    lines += _table(
        ["symbol", *columns],
        [[s, *(row[c] for c in columns)] for s, row in report["symbols"].items()],
    )
    lines += ["", "## Split check", ""]
    for symbol, check in report["split_check"].items():
        lines.append(f"- {symbol}: {'passed' if check['passed'] else 'FAILED'}")
        if "error" in check:
            lines.append(f"  - {check['error']}")
        lines += [f"  - split {s['session']}: {s['problem'] or 'ok'}" for s in check["splits"]]
        lines += [f"  - split not on the known list: {d}" for d in check["unlisted_splits"]]
        lines += [
            f"  - large non-split move {m['session']}: {m['move']:.1%}"
            for m in check["other_large_moves"]
        ]
    lines += ["", "## Dev availability", ""]
    header = list(report["availability"][0])
    lines += _table(header, [[row[c] for c in header] for row in report["availability"]])
    lines += ["", "Unavailable dev sessions (full list in data_gate.json):", ""]
    lines += [
        f"- {name}: {len(days)}" + (f" (first: {', '.join(days[:20])})" if days else "")
        for name, days in report["unavailable_dates"].items()
    ]
    lines += ["", "## Seam: features", ""]
    lines += _table(
        ["feature", "max abs diff", "session", "symbol"],
        [[n, f["max_abs_diff"], f["session"], f["symbol"]] for n, f in seam["features"].items()],
    )
    lines += ["", "## Seam: rule inputs", ""]
    columns = ["both_available_sessions", "value_differs_sessions", "one_sided_sessions"]
    columns += ["differing_sessions"]
    lines += _table(
        ["input", "both", "value differs", "one side", "differing", "first dates"],
        [
            [n, *(i[c] for c in columns), ", ".join(i["first_dates"])]
            for n, i in seam["inputs"].items()
        ],
    )
    lines += ["", "## Seam: raw / snapshot close", ""]
    columns = ["common_sessions", "max_abs_deviation", "steps", "raw_fetch_runs"]
    lines += _table(
        ["symbol", *columns],
        [[s, *(row[c] for c in columns)] for s, row in seam["closes"].items()],
    )
    return "\n".join(lines) + "\n"


def write_data_gate(report: dict, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "data_gate.json").write_text(to_json(report), encoding="utf-8")
    (out_dir / "data_gate.md").write_text(render_markdown(report), encoding="utf-8")
