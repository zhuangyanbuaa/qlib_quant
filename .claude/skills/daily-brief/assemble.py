"""Assemble the daily brief, verify the risk worksheet is verbatim, append predictions."""

import json
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

BRIEFS = Path("data/reports/briefs")
PARTS = ("s1.md", "s3.md", "s4.md", "s5.md", "preds.json")
# The dashboard finds the news by these exact line starts.
S3_LINES = ("- **大盘为什么涨跌**：", "- **持仓相关新闻**：", "- **未来几天的大事**：")  # noqa: RUF001


def fail(message: str, code: int = 2) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def validate_preds(path: Path) -> list[dict[str, str]]:
    try:
        preds = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        fail(f"preds.json invalid JSON: {error}")
    if not isinstance(preds, list) or len(preds) != 3:
        fail("preds.json must be a list of exactly 3 entries")
    for pred in preds:
        for key in ("symbol", "claim", "horizon"):
            value = pred.get(key) if isinstance(pred, dict) else None
            if not isinstance(value, str) or not value.strip():
                fail(f"preds.json entry needs non-empty string {key}")
    return preds


def verify(brief: str, worksheet: str) -> bool:
    return brief.count(worksheet) == 1


def assemble(json_path: Path, briefs: Path = BRIEFS) -> tuple[Path, int, int]:
    report = json.loads(json_path.read_text(encoding="utf-8"))
    session, run_id = report["session"], report["run_id"]
    if not isinstance(session, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", session):
        fail(f"invalid session: {session!r}")
    if not isinstance(run_id, str) or not run_id.strip():
        fail("run_id must be non-empty")
    md_path = json_path.with_name("portfolio_risk.md")
    if not md_path.is_file() or not md_path.read_text(encoding="utf-8").strip():
        fail(f"missing or empty {md_path}")
    worksheet = md_path.read_text(encoding="utf-8")
    parts_dir = briefs / ".tmp" / session
    missing = [name for name in PARTS if not (parts_dir / name).is_file()]
    if missing:
        fail(f"missing parts in {parts_dir}: {', '.join(missing)}")
    preds = validate_preds(parts_dir / "preds.json")
    s1, s3, s4, s5 = ((parts_dir / name).read_text(encoding="utf-8") for name in PARTS[:4])
    lines = s3.strip().splitlines()
    if not lines or not lines[0].startswith("## 3."):
        fail("s3.md must start with '## 3.'")
    if absent := [p for p in S3_LINES if not any(line.startswith(p) for line in lines)]:
        fail(f"s3.md needs one line starting with each of: {absent}")
    if not s4.lstrip().startswith("## 4."):
        fail("s4.md must start with '## 4.'")
    log = briefs / "predictions.jsonl"
    seen = set()
    if log.is_file():
        for number, line in enumerate(log.read_text(encoding="utf-8").splitlines(), 1):
            try:
                seen.add(json.loads(line)["session"])
            except (json.JSONDecodeError, KeyError, TypeError):
                fail(f"predictions.jsonl corrupted at line {number}")

    brief_path = briefs / f"{session}.md"
    now = datetime.now(UTC).isoformat()
    generated = f"生成时间（UTC）：{now}\n\n"  # noqa: RUF001 - the dashboard reads this line
    brief_path.write_text(
        f"{s1}\n## 2. 持仓风险底稿\n\n{worksheet}\n{generated}{s3}\n{s4}\n{s5}",
        encoding="utf-8",
    )
    if not verify(brief_path.read_text(encoding="utf-8"), worksheet):
        fail("VERIFY FAILED: portfolio_risk.md not found verbatim exactly once", 1)

    appended = 0
    if session in seen:
        print(f"predictions skipped: session {session} already has predictions")
    else:
        rows = [
            {
                "session": session,
                "run_id": run_id,
                "data_cutoff_utc": report["data_cutoff_utc"],
                "symbol": pred["symbol"],
                "claim": pred["claim"],
                "horizon": pred["horizon"],
                "created_at": now,
            }
            for pred in preds
        ]
        with log.open("a", encoding="utf-8") as handle:
            handle.write("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        appended = len(rows)
    shutil.rmtree(parts_dir)
    return brief_path, len(report.get("violations", [])), appended


def main() -> None:
    if len(sys.argv) != 2:
        fail("usage: assemble.py <portfolio_risk.json>")
    path, violations, appended = assemble(Path(sys.argv[1]))
    print(f"brief: {path}")
    print(f"violations: {violations}")
    print(f"predictions_appended: {appended}")


if __name__ == "__main__":
    main()
