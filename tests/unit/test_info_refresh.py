"""D-I2..D-I9: information refresh window, child processes, step state and retry contract."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from uuid import uuid4

import pytest
from test_options_adapter import FETCH, SESSION, FakeTicker, make_adapter
from typer.testing import CliRunner

import quant_system.operations.info_refresh as info_refresh
import quant_system.operations.info_sources as info_sources
from quant_system.cli import app
from quant_system.domain.models import DailyPrice
from quant_system.ingestion import factory
from quant_system.ingestion.base import ProviderBatchResult
from quant_system.operations.info_refresh import (
    STEPS,
    info_refresh_status,
    run_info_phase,
    run_process,
)
from quant_system.operations.registry import PipelineRegistry, pipeline_lock
from quant_system.operations.scheduling import (
    DailySchedule,
    ScheduleState,
    load_schedule,
    schedule_windows,
)
from quant_system.operations.session_jobs import (
    run_session_job,
    session_windows,
    tick_session_jobs,
)
from quant_system.settings import PROJECT_ROOT, Settings, get_settings
from quant_system.storage.parquet import ParquetRepository

SIGNAL = date(2026, 10, 13)  # Tuesday
NOW = datetime(2026, 10, 13, 21, 30, tzinfo=UTC)
DEADLINE = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
CONFIG = DailySchedule(session_jobs=("info",))
KEY = f"daily|session|info|{SIGNAL}"
FETCH_NAMES = [s.name for s in STEPS if s.phase == "fetch"]
BOARD_NAMES = [s.name for s in STEPS if s.phase == "boards"]


def settings(tmp_path, **extra):
    return Settings(
        _env_file=None,
        data_dir=tmp_path,
        telegram_bot_token="123456:" + ("fixture_token_" * 3),
        telegram_chat_id="42",
        fred_api_key=None,
        alpha_vantage_api_key=None,
        **extra,
    )


class Notifier:
    def __init__(self):
        self.calls = []

    def send(self, chat, text):
        self.calls.append(text)
        return len(self.calls)


@pytest.fixture
def sources(monkeypatch):
    """Replace every source; ``failing`` names the ones that report FAILED."""
    calls, failing = [], set()

    def fake(name):
        def run(settings, **kwargs):
            calls.append(name)
            return {"status": "FAILED" if name in failing else "SUCCESS", "failed": []}

        return run

    for name in [*FETCH_NAMES, *BOARD_NAMES]:
        monkeypatch.setattr(info_sources, name, fake(name))
    return calls, failing


class InProcess:
    """Stands in for the child process; ``kill`` phases time out without doing anything."""

    def __init__(self, settings, now=NOW, kill=()):
        self.settings, self.now, self.kill, self.calls = settings, now, kill, []

    def __call__(self, argv, timeout):
        options = dict(zip(argv[5::2], argv[6::2], strict=True))
        phase = options["--phase"]
        self.calls.append((phase, timeout))
        if phase in self.kill:
            return None
        run_info_phase(
            self.settings,
            session=date.fromisoformat(options["--session"]),
            phase=phase,
            deadline=datetime.fromisoformat(options["--deadline"]),
            clock=lambda: self.now,
        )
        return 0


def tick(current, spawn, now=NOW, config=CONFIG, client=None, executor=None):
    return tick_session_jobs(
        current,
        config,
        now_utc=now,
        executor=executor or partial(run_session_job, spawn=spawn),
        client=client or Notifier(),
    )


def schedule_rows(current, query):
    state = ScheduleState(current.resolved_data_dir / "db/operations.sqlite")
    try:
        return [tuple(row) for row in state.db.execute(query)]
    finally:
        state.close()


def job(current):
    return schedule_rows(current, "SELECT status,attempts FROM scheduled_daily_runs")


def steps_of(current, session=SIGNAL):
    registry = PipelineRegistry(current.resolved_data_dir / "db/operations.sqlite")
    try:
        run_id = registry.start(f"info|{session}")["run_id"]
        return {row["step"]: row["status"] for row in registry.stages(run_id)}
    finally:
        registry.close()


def test_window_ordering_and_shipped_config():
    rows = session_windows(DailySchedule(session_jobs=("info", "weekly")), NOW)
    info = next(w for w in rows if w["kind"] == "info" and w["signal_session"] == SIGNAL)
    assert info["due"] == datetime(2026, 10, 13, 21, tzinfo=UTC)
    assert info["deadline"] == DEADLINE
    friday = [w["kind"] for w in rows if w["signal_session"] == date(2026, 10, 16)]
    assert friday == ["weekly", "info"]
    shipped = load_schedule(PROJECT_ROOT / "configs/operations/daily.yaml")
    assert "info" in shipped.session_jobs


def test_child_timeouts_and_argv_carry_no_secrets(tmp_path, sources):
    current = settings(tmp_path)
    spawn = InProcess(current)
    result = tick(current, spawn)
    assert result["jobs"][0]["result_status"] == "SUCCESS"
    assert spawn.calls == [("fetch", 3000.0), ("boards", 600.0)]
    assert job(current) == [("DONE", 1)]

    late = InProcess(settings(tmp_path / "late"), now=DEADLINE - timedelta(minutes=9))
    tick(late.settings, late, now=DEADLINE - timedelta(minutes=9))
    assert late.calls == [("boards", 540.0)]


def test_child_uses_current_interpreter(tmp_path, sources):
    seen = []
    tick(settings(tmp_path), lambda argv, timeout: seen.append(argv))
    assert seen[0][:5] == [sys.executable, "-m", "quant_system", "automation", "info-refresh"]


def test_sleeping_child_is_killed_and_premarket_still_runs(tmp_path):
    assert run_process([sys.executable, "-c", "pass"], 30) == 0
    started = time.monotonic()

    def sleeper(argv, timeout):
        return run_process([sys.executable, "-c", "import time; time.sleep(60)"], 0.2)

    current = settings(tmp_path)
    config = DailySchedule(session_jobs=("info", "premarket"))
    first = tick(current, sleeper, config=config)
    assert time.monotonic() - started < 30
    assert first["jobs"][0]["status"] == "FAILED"
    premarket = []

    def executor(current, config, window, **kwargs):
        premarket.append(window["kind"])
        return {"status": "SKIPPED"}

    due = datetime(2026, 10, 14, 12, 30, tzinfo=UTC)
    second = tick(current, sleeper, now=due, config=config, executor=executor)
    assert second["status"] == "COMPLETED" and premarket == ["premarket"]


def test_deadline_marks_remaining_steps_not_started(tmp_path, sources):
    current = settings(tmp_path)
    result = run_info_phase(current, session=SIGNAL, deadline=NOW, clock=lambda: NOW)
    assert result["status"] == "FAILED" and sources[0] == []
    assert set(steps_of(current).values()) == {"NOT_STARTED"}
    assert run_info_phase(current, session=SIGNAL)["status"] == "SUCCESS"


def test_step_failure_is_isolated_and_only_unfinished_fetches_rerun(tmp_path, sources):
    calls, failing = sources
    current = settings(tmp_path)
    failing.add("federal_register")
    assert run_info_phase(current, session=SIGNAL)["status"] == "FAILED"
    assert info_refresh_status(current.resolved_data_dir) == {
        "session": "2026-10-13",
        "status": "FAILED",
        "failed_steps": ["federal_register"],
    }
    assert "events_calendar" in calls and "fred_observations" not in calls
    calls.clear()
    failing.clear()
    assert run_info_phase(current, session=SIGNAL)["status"] == "SUCCESS"
    assert calls == ["federal_register", *BOARD_NAMES]


@pytest.mark.parametrize(
    "session,expected",
    [(date(2026, 10, 15), False), (date(2026, 10, 16), True), (date(2026, 7, 2), True)],
)
def test_fred_observations_only_last_session_of_week(tmp_path, sources, session, expected):
    current = settings(tmp_path)
    run_info_phase(current, session=session, phase="fetch")
    assert ("fred_observations" in sources[0]) is expected
    assert steps_of(current, session)["fred_observations"] == (
        "SUCCESS" if expected else "SKIPPED"
    )


def test_missing_api_keys_are_skipped_not_failed(tmp_path):
    current = settings(tmp_path)
    for name in ("earnings_calendar", "fred_release_dates", "fred_observations"):
        result = getattr(info_sources, name)(current)
        assert result["status"] == "SKIPPED" and result["reason"].endswith("_key_missing")
    steps = tuple(s for s in STEPS if s.name in {"earnings_calendar", "fred_release_dates"})
    assert run_info_phase(current, session=SIGNAL, steps=steps)["status"] == "SUCCESS"


def test_busy_pipeline_lock_fails_step_and_is_retryable(tmp_path, sources):
    current = settings(tmp_path)
    with pipeline_lock(current.resolved_data_dir):
        assert run_info_phase(current, session=SIGNAL)["status"] == "FAILED"
    assert sources[0] == []
    assert run_info_phase(current, session=SIGNAL)["status"] == "SUCCESS"


def test_concurrent_phase_leaves_step_state_alone(tmp_path, sources):
    current = settings(tmp_path)
    run_info_phase(current, session=SIGNAL)
    before = steps_of(current)
    with info_refresh._info_lock(current.resolved_data_dir):
        assert run_info_phase(current, session=SIGNAL)["status"] == "SKIPPED_BUSY"
    assert steps_of(current) == before


def test_fetch_killed_twice_still_writes_boards(tmp_path):
    current = settings(tmp_path)
    for attempt, now in enumerate((NOW, NOW + timedelta(minutes=16)), 1):
        spawn = InProcess(current, now=now, kill=("fetch",))
        result = tick(current, spawn, now=now)
        assert result["jobs"][0]["attempts"] == attempt
    reports = current.resolved_data_dir / "reports"
    for path in (
        reports / "sentiment" / str(SIGNAL) / "board.json",
        reports / "options" / str(SIGNAL) / "options.json",
        reports / "events" / str(SIGNAL) / "calendar.json",
    ):
        assert (NOW + timedelta(minutes=16)).isoformat() in path.read_text()
    board = (reports / "sentiment" / str(SIGNAL) / "board.json").read_text()
    calendar = (reports / "events" / str(SIGNAL) / "calendar.json").read_text()
    assert '"missing"' in board and '"missing_sources": [\n' in calendar
    assert result["status"] == "COMPLETED" and job(current) == [("DONE", 2)]


def test_board_success_of_earlier_attempt_does_not_hide_a_killed_rebuild(tmp_path, sources):
    sources[1].add("cftc_cot")
    current = settings(tmp_path)
    tick(current, InProcess(current))
    later = NOW + timedelta(minutes=16)
    time.sleep(0.01)
    tick(current, InProcess(current, now=later, kill=("boards",)), now=later)
    failed = info_refresh_status(current.resolved_data_dir)
    assert failed["status"] == "DEGRADED"
    result = schedule_rows(current, "SELECT result_json FROM scheduled_daily_runs")[0][0]
    assert all(name in result for name in BOARD_NAMES)


def test_two_failed_attempts_finish_done_and_never_page(tmp_path, sources):
    sources[1].add("board_prices")
    current = settings(tmp_path)
    notifier = Notifier()
    first = tick(current, InProcess(current), client=notifier)
    assert first["status"] == "FAILED" and job(current) == [("FAILED", 1)]
    later = NOW + timedelta(minutes=16)
    second = tick(current, InProcess(current, now=later), now=later, client=notifier)
    assert second["status"] == "COMPLETED" and job(current) == [("DONE", 2)]
    assert second["jobs"][0]["result_status"] == "DEGRADED"
    assert tick(current, InProcess(current), now=later, client=notifier)["status"] == "COMPLETED"
    assert not notifier.calls
    assert schedule_rows(current, "SELECT * FROM telegram_outbox") == []


def test_runner_exception_on_final_attempt_is_degraded(tmp_path):
    def broken(current, config, window, **kwargs):
        raise RuntimeError("boom")

    current = settings(tmp_path)
    tick(current, None, executor=broken)
    result = tick(current, None, executor=broken, now=NOW + timedelta(minutes=16))
    assert result["status"] == "COMPLETED"
    assert result["jobs"][0]["result_status"] == "DEGRADED"


@pytest.mark.parametrize("attempts", [1, 2])
def test_recover_is_silent_and_closes_spent_jobs(tmp_path, attempts):
    current = settings(tmp_path)
    state = ScheduleState(current.resolved_data_dir / "db/operations.sqlite")
    state.job(KEY, str(SIGNAL), NOW)
    for _ in range(attempts):
        state.reserve(KEY, NOW)
    state.close()
    calls, notifier = [], Notifier()

    def executor(*args, **kwargs):
        calls.append(args[2]["final_attempt"])
        return {"status": "SUCCESS"}

    tick(current, None, executor=executor, client=notifier)
    assert not notifier.calls
    assert schedule_rows(current, "SELECT * FROM telegram_outbox") == []
    if attempts == 1:  # attempts left: recovered as FAILED and retried
        assert calls == [True] and job(current) == [("DONE", 2)]
    else:
        assert calls == [] and job(current) == [("DONE", 2)]
        result = schedule_rows(current, "SELECT result_json FROM scheduled_daily_runs")[0][0]
        assert '"DEGRADED"' in result and "InterruptedPipeline" in result
        assert info_refresh_status(current.resolved_data_dir)["status"] == "DEGRADED"


def test_status_lists_board_steps_of_a_killed_final_rebuild(tmp_path, sources):
    sources[1].add("cftc_cot")
    current = settings(tmp_path)
    tick(current, InProcess(current))
    assert info_refresh_status(current.resolved_data_dir)["failed_steps"] == ["cftc_cot"]
    sources[1].clear()
    later = NOW + timedelta(minutes=16)
    time.sleep(0.01)
    tick(current, InProcess(current, now=later, kill=("boards",)), now=later)
    status = info_refresh_status(current.resolved_data_dir)
    assert status["status"] == "DEGRADED" and status["failed_steps"] == BOARD_NAMES


def test_recover_lists_boards_not_rebuilt_by_the_interrupted_attempt(tmp_path, sources):
    sources[1].add("cftc_cot")
    current = settings(tmp_path)
    tick(current, InProcess(current))
    sources[1].clear()
    later = NOW + timedelta(minutes=16)
    fetch = InProcess(current, now=later)

    def dies_before_boards(argv, timeout):
        if argv[argv.index("--phase") + 1] == "boards":
            raise SystemExit("tick died")
        return fetch(argv, timeout)

    with pytest.raises(SystemExit):
        tick(current, dies_before_boards, now=later)
    tick(current, None, now=later + timedelta(minutes=1))
    status = info_refresh_status(current.resolved_data_dir)
    assert status["status"] == "DEGRADED" and status["failed_steps"] == BOARD_NAMES


# -- attempt reservation and recovery -------------------------------------------------------


def dies(*args, **kwargs):
    raise SystemExit("tick died")


def run_row(current):
    return schedule_rows(current, "SELECT status,summary_json FROM pipeline_runs")


def test_crash_right_after_the_reservation_lists_all_boards(tmp_path, sources):
    sources[1].add("cftc_cot")
    current = settings(tmp_path)
    tick(current, InProcess(current))
    later = NOW + timedelta(minutes=16)
    with pytest.raises(SystemExit):
        tick(current, None, now=later, executor=dies)
    status = info_refresh_status(current.resolved_data_dir)
    assert status["status"] == "RUNNING"
    assert status["failed_steps"] == ["cftc_cot", *BOARD_NAMES]
    assert run_row(current) == [("RUNNING", "{}")] and job(current) == [("RUNNING", 2)]
    tick(current, None, now=later + timedelta(minutes=1))
    status = info_refresh_status(current.resolved_data_dir)
    assert status["status"] == "DEGRADED"
    assert status["failed_steps"] == ["cftc_cot", *BOARD_NAMES]
    assert job(current) == [("DONE", 2)]


def test_error_inside_the_reservation_changes_nothing(tmp_path, sources, monkeypatch):
    sources[1].add("cftc_cot")
    current = settings(tmp_path)
    tick(current, InProcess(current))
    steps = "SELECT step,status,updated_at_utc FROM pipeline_steps ORDER BY step"
    before = (job(current), run_row(current), schedule_rows(current, steps))

    def broken(*args):
        raise RuntimeError("disk")

    monkeypatch.setattr(info_refresh, "reset_step", broken, raising=False)
    with pytest.raises(RuntimeError):
        tick(current, None, now=NOW + timedelta(minutes=16), executor=dies)
    assert (job(current), run_row(current), schedule_rows(current, steps)) == before


def test_attempt_interrupted_just_before_the_deadline_is_closed_as_failed(tmp_path, sources):
    current = settings(tmp_path)
    late = DEADLINE - timedelta(minutes=1)
    with pytest.raises(SystemExit):
        tick(current, dies, now=late)
    tick(current, None, now=DEADLINE + timedelta(minutes=1))
    status = info_refresh_status(current.resolved_data_dir)
    assert status["status"] == "FAILED" and status["failed_steps"] == [s.name for s in STEPS]
    assert job(current) == [("FAILED", 1)]


def test_recovered_run_is_retried_without_repeating_finished_fetches(tmp_path, sources):
    current = settings(tmp_path)
    fetch, notifier = InProcess(current), Notifier()

    def dies_before_boards(argv, timeout):
        return dies() if "boards" in argv else fetch(argv, timeout)

    with pytest.raises(SystemExit):
        tick(current, dies_before_boards, client=notifier)
    sources[0].clear()
    later = NOW + timedelta(minutes=16)
    tick(current, InProcess(current, now=later), now=later, client=notifier)
    assert sources[0] == BOARD_NAMES and not notifier.calls
    assert info_refresh_status(current.resolved_data_dir)["status"] == "SUCCESS"
    assert job(current) == [("DONE", 2)]


@pytest.mark.parametrize("attempts,expected", [(1, "FAILED"), (2, "DEGRADED")])
def test_runner_exception_closes_the_run(tmp_path, attempts, expected):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    current = settings(tmp_path)
    for index in range(attempts):
        tick(current, None, executor=broken, now=NOW + timedelta(minutes=16 * index))
    assert info_refresh_status(current.resolved_data_dir)["status"] == expected


def test_queued_messages_are_sent_before_info_starts(tmp_path):
    current = settings(tmp_path)
    notifier, sent_before_info = Notifier(), []

    def executor(current, config, window, **kwargs):
        if window["kind"] == "info":
            sent_before_info.append(len(notifier.calls))
        return {"status": "SUCCESS", "summary": {}}

    friday = datetime(2026, 10, 16, 21, 30, tzinfo=UTC)
    config = DailySchedule(session_jobs=("info", "weekly"))
    tick(current, None, now=friday, config=config, client=notifier, executor=executor)
    assert sent_before_info == [1] and len(notifier.calls) == 1


@pytest.mark.parametrize("daily,attempts,waits", [
    ("FAILED", 1, True), ("FAILED", 2, False), ("DONE", 1, False),
])  # fmt: skip
def test_info_waits_while_the_daily_report_can_still_retry(tmp_path, daily, attempts, waits):
    current = settings(tmp_path)
    key = f"daily|after_close|True|{SIGNAL}"
    state = ScheduleState(current.resolved_data_dir / "db/operations.sqlite")
    state.job(key, str(SIGNAL), NOW)
    for _ in range(attempts):
        state.reserve(key, NOW)
    state.finish(key, daily, {"status": daily})
    state.close()
    calls = []

    def executor(current, config, window, **kwargs):
        calls.append(window["attempt"])
        return {"status": "SUCCESS"}

    tick(current, None, executor=executor)
    assert calls == ([] if waits else [1])
    info_attempts = schedule_rows(
        current, f"SELECT attempts FROM scheduled_daily_runs WHERE job_key='{KEY}'"
    )
    assert sum(row[0] for row in info_attempts) == (0 if waits else 1)


# -- child lifetime (D-I2) ----------------------------------------------------------------

# the real info-refresh command, with the phase replaced by "hold the lock and hang"
HANGING_CHILD = """
import os, sys, time
from types import SimpleNamespace
from pathlib import Path
import quant_system.cli as cli
from quant_system.operations.registry import pipeline_lock

root = Path(sys.argv[1])

def hang(current, **kwargs):
    with pipeline_lock(root):
        (root / "child.tmp").write_text(str(os.getpid()))
        (root / "child.tmp").rename(root / "child.pid")
        time.sleep(30)

cli.get_settings = lambda: SimpleNamespace(log_level="INFO")
cli.run_info_phase = hang
cli.app(sys.argv[2:])
"""

# a tick process: real run_info_job and run_process, only the child's program is swapped
TICK_PARENT = """
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from quant_system.operations import info_refresh

root, child = sys.argv[1], sys.argv[2]
now = datetime.now(UTC)
info_refresh.run_info_job(
    SimpleNamespace(resolved_data_dir=Path(root)),
    {"signal_session": info_refresh.latest_session(now), "deadline": now + timedelta(hours=2)},
    spawn=lambda argv, timeout: info_refresh.run_process(
        [argv[0], "-c", child, root, *argv[3:]], timeout
    ),
)
"""


def wait_for(predicate, seconds):
    end = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGKILL])
def test_child_exits_and_frees_lock_when_the_tick_dies(tmp_path, signum):
    parent = subprocess.Popen(
        [sys.executable, "-c", TICK_PARENT, str(tmp_path), HANGING_CHILD], cwd=PROJECT_ROOT
    )
    ready, child = tmp_path / "child.pid", None
    try:
        assert wait_for(ready.exists, 60), "child never took the lock"
        child = int(ready.read_text())
        parent.send_signal(signum)
        parent.wait(timeout=10)
        assert wait_for(lambda: not alive(child), 5), "orphaned child is still running"
        with pipeline_lock(tmp_path):
            pass
    finally:
        parent.kill()
        parent.wait()
        if child is not None and alive(child):
            os.kill(child, signal.SIGKILL)


def test_child_exits_at_its_own_limit_while_the_parent_lives(tmp_path):
    child = subprocess.Popen(
        [
            sys.executable, "-c", HANGING_CHILD, str(tmp_path), "automation", "info-refresh",
            "--parent-pid", str(os.getpid()), "--max-seconds", "1",
        ],
        cwd=PROJECT_ROOT,
    )  # fmt: skip
    try:
        assert child.wait(timeout=20) == 1
        assert (tmp_path / "child.pid").exists()
        with pipeline_lock(tmp_path):
            pass
    finally:
        child.kill()
        child.wait()


# -- board price retry (D-I5) -------------------------------------------------------------


def price_fixture(monkeypatch, reports):
    requested = []

    class Prices:
        def run(self, symbols, **kwargs):
            requested.append(tuple(symbols))
            report = reports[len(requested) - 1]
            return SimpleNamespace(to_dict=lambda: report), "quality.json"

    monkeypatch.setattr(info_sources, "build_price_service", lambda s, c, r: Prices())
    return requested


def test_board_prices_retry_fetches_failed_symbols_only(tmp_path, monkeypatch):
    requested = price_fixture(
        monkeypatch,
        [
            {"status": "DEGRADED", "failed_symbols": {"HYG": "ProviderError: boom"}},
            {"status": "SUCCESS", "failed_symbols": {}},
        ],
    )
    current = settings(tmp_path)
    steps = tuple(s for s in STEPS if s.name == "board_prices")
    assert run_info_phase(current, session=SIGNAL, steps=steps)["status"] == "FAILED"
    registry = PipelineRegistry(current.resolved_data_dir / "db/operations.sqlite")
    row = registry.step(registry.start(f"info|{SIGNAL}")["run_id"], "board_prices")
    registry.close()
    assert json.loads(row["result_json"])["failed"] == ["HYG"]
    assert run_info_phase(current, session=SIGNAL, steps=steps)["status"] == "SUCCESS"
    assert requested == [info_sources.board_price_symbols(), ("HYG",)]


def test_board_prices_degraded_without_failed_symbols_succeeds(tmp_path, monkeypatch):
    price_fixture(monkeypatch, [{"status": "DEGRADED", "failed_symbols": {}}])
    assert info_sources.board_prices(settings(tmp_path))["status"] == "SUCCESS"


def test_board_prices_receive_the_job_clock(tmp_path, monkeypatch):
    seen = []

    class Prices:
        def run(self, symbols, **kwargs):
            seen.append(kwargs)
            return SimpleNamespace(to_dict=lambda: {"status": "SUCCESS"}), "quality.json"

    monkeypatch.setattr(info_sources, "build_price_service", lambda s, c, r: Prices())

    def clock():
        return NOW

    steps = tuple(s for s in STEPS if s.name == "board_prices")
    run_info_phase(settings(tmp_path), session=SIGNAL, clock=clock, steps=steps)
    assert seen[0]["clock"] is clock
    info_sources.board_prices(settings(tmp_path), now_utc=NOW)
    assert seen[1]["clock"]() == NOW


def provider_fixture(monkeypatch):
    """The real price service over a provider that records calls and returns nothing."""
    calls = []

    class Provider:
        name, version = "fixture_prices", "v1"

        def __init__(self, **kwargs):
            pass

        def fetch_daily(self, symbols, *, start, end_exclusive):
            calls.append(tuple(symbols))
            return ProviderBatchResult(empty_symbols=tuple(symbols))

    monkeypatch.setattr(factory, "YahooFinancePriceAdapter", Provider)
    return calls


def seed_bars(current, symbols, days, closes, factors):
    run_id = uuid4()
    records = []
    for symbol in symbols:
        for day, close, factor in zip(days, closes, factors, strict=True):
            bar = datetime.combine(day, datetime.min.time(), tzinfo=UTC).replace(hour=21)
            records.append(
                DailyPrice(
                    symbol=symbol, timestamp_utc=bar, session_date_ny=day, open=close,
                    high=close, low=close, close=close, volume=1, adjusted=True,
                    split_factor=factor, source="fixture", source_version="v1",
                    fetched_at_utc=bar, available_at_utc=bar, ingestion_run_id=run_id,
                )
            )  # fmt: skip
    ParquetRepository(current.resolved_data_dir).write_daily_prices(records, run_id=run_id)


def test_board_prices_makes_no_provider_call_when_current(tmp_path, monkeypatch):
    calls = provider_fixture(monkeypatch)
    current = settings(tmp_path)
    seed_bars(current, info_sources.board_price_symbols(), [SIGNAL], [10.0], [1.0])
    result = info_sources.board_prices(current, now_utc=NOW)
    assert (result["status"], result["failed"], calls) == ("SUCCESS", [], [])


def test_board_prices_refreshes_history_after_a_split(tmp_path, monkeypatch):
    calls = provider_fixture(monkeypatch)
    current = settings(tmp_path)
    days = [date(2026, 1, day) for day in range(5, 10)]
    closes, factors = [300.0, 303.0, 306.0, 102.0, 103.0], [1.0, 1.0, 1.0, 3.0, 1.0]
    seed_bars(current, ("X",), days, closes, factors)
    now = datetime(2026, 1, 9, 22, 30, tzinfo=UTC)
    info_sources.board_prices(current, now_utc=now, symbols=("X",))
    assert calls == [("X",)]


def test_industry_steps_receive_the_job_clock(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(
        info_sources,
        "industry_fetch",
        lambda current, source, **kwargs: (
            seen.append((source, kwargs["clock"])) or {"status": "SUCCESS"}
        ),
    )

    def clock():
        return NOW

    steps = tuple(s for s in STEPS if s.name.startswith("industry_") and s.phase == "fetch")
    run_info_phase(settings(tmp_path), session=SIGNAL, clock=clock, steps=steps)
    assert seen == [(name, clock) for name in ("twse", "census", "epoch", "sec_xbrl")]


# -- options retry (D-I5) -----------------------------------------------------------------

OPTIONS_STEPS = tuple(s for s in STEPS if s.name == "options_snapshot")


def options_fixture(monkeypatch, failing):
    fetched = []

    def build(current, config):
        def factory(symbol, session):
            fetched.append(symbol)
            return FakeTicker(symbol, session, fail="options" if symbol in failing else None)

        return make_adapter(factory)

    monkeypatch.setattr(info_sources, "build_options_adapter", build)
    monkeypatch.setattr(info_sources, "_options_symbols", lambda current: ("NVDA", "MU"))
    return fetched


def run_options(current, minutes=0):
    return run_info_phase(
        current,
        session=SESSION,
        clock=lambda: FETCH + timedelta(minutes=minutes),
        steps=OPTIONS_STEPS,
    )


def stored_ok(current):
    from quant_system.storage.duckdb import DuckDBAnalytics

    repo = ParquetRepository(current.resolved_data_dir)
    path = current.resolved_data_dir / "db" / "test.duckdb"
    with DuckDBAnalytics(path, repo.daily_prices_root) as db:
        db.refresh_macro_views()
        return set(db.query_option_quotes(cutoff_utc=FETCH + timedelta(hours=1))["symbol"])


def test_options_retry_fetches_failed_symbols_only(tmp_path, monkeypatch):
    failing = {"MU"}
    fetched = options_fixture(monkeypatch, failing)
    current = settings(tmp_path)
    assert run_options(current)["status"] == "FAILED"
    assert fetched == ["NVDA", "MU"]
    fetched.clear()
    failing.clear()
    assert run_options(current, minutes=15)["status"] == "SUCCESS"
    assert fetched == ["MU"] and stored_ok(current) == {"NVDA", "MU"}


def test_options_killed_after_raw_write_does_not_refetch(tmp_path, monkeypatch):
    fetched = options_fixture(monkeypatch, set())
    current = settings(tmp_path)
    info_sources.options_snapshot(current, now_utc=FETCH, symbols=("NVDA",))
    registry = PipelineRegistry(current.resolved_data_dir / "db/operations.sqlite")
    registry.begin_step(registry.start(f"info|{SESSION}")["run_id"], "options_snapshot")
    registry.close()
    fetched.clear()
    assert run_options(current, minutes=15)["status"] == "SUCCESS"
    assert fetched == ["MU"]


def test_options_budget_skips_do_not_fail_the_step(tmp_path, monkeypatch):
    monkeypatch.setattr(
        info_sources,
        "options_snapshot",
        lambda current, **kwargs: {"status": "SUCCESS", "failed": [], "not_attempted": ["MU"]},
    )
    assert run_options(settings(tmp_path))["status"] == "SUCCESS"


# -- manual command (D-I9) ----------------------------------------------------------------


def test_cli_accepts_only_latest_completed_session(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path / str(uuid4())))
    monkeypatch.setattr(
        "quant_system.cli.run_info_phase",
        lambda current, **kwargs: seen.append(kwargs) or {"status": "SUCCESS"},
    )
    latest = info_refresh.latest_session(datetime.now(UTC))
    get_settings.cache_clear()
    try:
        runner = CliRunner()
        old = runner.invoke(app, ["automation", "info-refresh", "--session", "2026-01-05"])
        assert old.exit_code != 0 and "latest completed session" in old.output and not seen
        good = runner.invoke(app, ["automation", "info-refresh", "--session", str(latest)])
        assert good.exit_code == 0, good.output
        assert seen[0]["session"] == latest and seen[0]["phase"] is None
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize("session,due", [
    (date(2026, 10, 30), datetime(2026, 10, 30, 22, 30, tzinfo=UTC)),  # 18:30 EDT
    (date(2026, 11, 2), datetime(2026, 11, 2, 23, 30, tzinfo=UTC)),  # 18:30 EST
    (date(2026, 11, 27), datetime(2026, 11, 27, 20, 30, tzinfo=UTC)),  # early close: 15:30 EST
])  # fmt: skip
def test_info_has_its_own_delay(session, due):
    shipped = load_schedule(PROJECT_ROOT / "configs/operations/daily.yaml")
    assert (shipped.after_close_minutes, shipped.info_after_close_minutes) == (60, 150)
    config = DailySchedule(session_jobs=("info", "weekly"), info_after_close_minutes=150)
    windows = {
        w["kind"]: w for w in session_windows(config, due) if w["signal_session"] == session
    }
    assert windows["info"]["due"] == due
    close_plus_60 = due - timedelta(minutes=90)
    if "weekly" in windows:
        assert windows["weekly"]["due"] == close_plus_60
    active, _ = schedule_windows(DailySchedule(info_after_close_minutes=150), close_plus_60)
    assert active["due"] == close_plus_60  # the daily report is not delayed
