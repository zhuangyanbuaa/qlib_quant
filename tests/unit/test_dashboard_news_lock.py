import subprocess
import sys

from apps.decision_dashboard import _load_local_news

HOLD = "import duckdb, sys; c = duckdb.connect(sys.argv[1]); print('held', flush=True); input()"


def test_news_loads_while_another_process_holds_the_shared_database(tmp_path):
    shared = tmp_path / "db" / "analytics.duckdb"
    shared.parent.mkdir()
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(shared)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        articles, events = _load_local_news(
            data_root=tmp_path, selected_date="2026-12-24", symbols=("SPY",), lookback_hours=24
        )
    finally:
        holder.communicate("\n", timeout=10)
    assert articles.empty and events.empty
