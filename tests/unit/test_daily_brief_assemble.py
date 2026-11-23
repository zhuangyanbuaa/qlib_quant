import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / ".claude" / "skills" / "daily-brief" / "assemble.py"
spec = importlib.util.spec_from_file_location("assemble", SCRIPT)
assemble = importlib.util.module_from_spec(spec)
spec.loader.exec_module(assemble)

MD = "# Risk\n\n| a | b |\n1.5%\n"
PREDS = [{"symbol": s, "claim": "up", "horizon": "5d"} for s in ("QQQ", "SPY", "SOXX")]


def setup(tmp_path, preds=PREDS, md=MD, session="2026-11-20", run_id="r1"):
    run = tmp_path / "daily" / "2026-11-20" / "r1"
    run.mkdir(parents=True)
    json_path = run / "portfolio_risk.json"
    json_path.write_text(
        json.dumps(
            {
                "session": session,
                "run_id": run_id,
                "data_cutoff_utc": "2026-11-21T00:00:00+00:00",
                "violations": [{"rule": "x"}],
            }
        )
    )
    if md is not None:
        (run / "portfolio_risk.md").write_text(md)
    briefs = tmp_path / "briefs"
    parts = briefs / ".tmp" / "2026-11-20"
    parts.mkdir(parents=True)
    for n in ("s1", "s3", "s4", "s5"):
        (parts / f"{n}.md").write_text(f"## {n}\n")
    (parts / "preds.json").write_text(json.dumps(preds))
    return json_path, briefs


def test_normal_path_is_idempotent(tmp_path):
    json_path, briefs = setup(tmp_path)
    brief, violations, appended = assemble.assemble(json_path, briefs)
    assert brief.read_text().count(MD) == 1
    assert (violations, appended) == (1, 3)
    rows = [json.loads(x) for x in (briefs / "predictions.jsonl").read_text().splitlines()]
    assert len(rows) == 3 and set(rows[0]) == {
        "session",
        "run_id",
        "data_cutoff_utc",
        "symbol",
        "claim",
        "horizon",
        "created_at",
    }
    assert not (briefs / ".tmp" / "2026-11-20").exists()


def test_verify_detects_altered_missing_or_duplicated_line():
    brief = "x\n" + MD + "y\n"
    assert assemble.verify(brief, MD)
    assert not assemble.verify(brief.replace("1.5%", "1.6%"), MD)
    assert not assemble.verify(brief.replace("| a | b |\n", ""), MD)
    assert not assemble.verify(brief + MD, MD)


@pytest.mark.parametrize(
    "preds",
    [
        PREDS[:2],
        PREDS + PREDS[:1],
        [{**PREDS[0], "claim": ""}, *PREDS[1:]],
        [{"symbol": "A"}, *PREDS[1:]],
    ],
)
def test_bad_preds_write_nothing(tmp_path, preds):
    json_path, briefs = setup(tmp_path, preds=preds)
    with pytest.raises(SystemExit):
        assemble.assemble(json_path, briefs)
    assert not (briefs / "2026-11-20.md").exists()
    assert not (briefs / "predictions.jsonl").exists()


def test_missing_md_exits(tmp_path):
    json_path, briefs = setup(tmp_path, md=None)
    with pytest.raises(SystemExit):
        assemble.assemble(json_path, briefs)
    assert not (briefs / "2026-11-20.md").exists()


@pytest.mark.parametrize("kwargs", [{"session": "2026-1-20"}, {"session": "../x"}, {"run_id": " "}])
def test_invalid_session_or_run_id_exits(tmp_path, kwargs):
    json_path, briefs = setup(tmp_path, **kwargs)
    with pytest.raises(SystemExit):
        assemble.assemble(json_path, briefs)
    assert not (briefs / "predictions.jsonl").exists()


def test_corrupted_log_exits_before_writing_brief(tmp_path, capsys):
    json_path, briefs = setup(tmp_path)
    (briefs / "predictions.jsonl").write_text('{"session": "2026-01-01"}\nnot json\n')
    with pytest.raises(SystemExit) as exit_info:
        assemble.assemble(json_path, briefs)
    assert exit_info.value.code == 2
    assert "predictions.jsonl corrupted at line 2" in capsys.readouterr().err
    assert not (briefs / "2026-11-20.md").exists()


def test_session_already_predicted_appends_nothing(tmp_path, capsys):
    json_path, briefs = setup(tmp_path)
    log = briefs / "predictions.jsonl"
    log.write_text(json.dumps({"session": "2026-11-20", "run_id": "old"}) + "\n")
    assert assemble.assemble(json_path, briefs)[2] == 0
    assert len(log.read_text().splitlines()) == 1
    assert "already has predictions" in capsys.readouterr().out


def test_parts_removed_so_rerun_needs_new_parts(tmp_path):
    json_path, briefs = setup(tmp_path)
    assemble.assemble(json_path, briefs)
    assert not (briefs / ".tmp" / "2026-11-20").exists()
    with pytest.raises(SystemExit):
        assemble.assemble(json_path, briefs)
