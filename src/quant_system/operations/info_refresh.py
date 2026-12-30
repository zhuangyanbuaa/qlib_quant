"""Scheduled information refresh: durable per-step state, child processes, retry contract.

The tick starts two child processes (fetch, then boards) under hard timeouts because it
holds the scheduler lock while it waits. Step state lives in ``PipelineRegistry`` under
``info|<signal_session>``. Display only; this job never enqueues notifications.
"""

from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from quant_system.domain.clocks import NyseSessionClock
from quant_system.operations import info_sources
from quant_system.operations.registry import (
    PipelineBusy,
    PipelineRegistry,
    insert_run,
    pipeline_lock,
    reset_step,
    step_row,
    update_run,
)
from quant_system.settings import PROJECT_ROOT

PHASES = ("fetch", "boards")
DONE_STATES = frozenset({"SUCCESS", "SKIPPED"})
FETCH_TIMEOUT = timedelta(minutes=50)
BOARDS_TIMEOUT = timedelta(minutes=10)
KILL_GRACE_SECONDS = 10
WATCHDOG_INTERVAL_SECONDS = 0.5


@dataclass(frozen=True)
class InfoContext:
    settings: Any
    session: date
    clock: Callable[[], datetime]
    previous: dict[str, Any]  # result stored by an earlier attempt of this step
    attempted: bool


@dataclass(frozen=True)
class InfoStep:
    name: str
    phase: str
    run: Callable[[InfoContext], dict[str, Any]]


def _source(name: str) -> Callable[[InfoContext], dict[str, Any]]:
    return lambda context: getattr(info_sources, name)(context.settings, now_utc=context.clock())


def _fetch(name: str) -> Callable[[InfoContext], dict[str, Any]]:
    # the clock itself: availability is stamped after the responses arrive
    return lambda context: getattr(info_sources, name)(context.settings, clock=context.clock)


def _options_snapshot(context: InfoContext) -> dict[str, Any]:
    symbols = None
    if context.attempted:  # never re-fetch a symbol already stored for this session
        symbols = info_sources.options_retry_symbols(
            context.settings,
            context.session,
            context.previous.get("failed"),
        )
        if not symbols:
            return {"status": "SUCCESS", "reason": "nothing_to_retry", "failed": []}
    return info_sources.options_snapshot(context.settings, clock=context.clock, symbols=symbols)


def _squeezemetrics(context: InfoContext) -> dict[str, Any]:
    return info_sources.squeezemetrics(
        context.settings,
        session=context.session,
        clock=context.clock,
        requested_at_utc=context.previous.get("requested_at_utc"),
    )


def _board_prices(context: InfoContext) -> dict[str, Any]:
    return info_sources.board_prices(
        context.settings,
        now_utc=context.clock(),
        symbols=tuple(context.previous.get("failed") or ()) or None,  # retry failures only
        clock=context.clock,
    )


def _fred_observations(context: InfoContext) -> dict[str, Any]:
    following = NyseSessionClock().next_session(context.session)
    if following.isocalendar()[:2] == context.session.isocalendar()[:2]:
        return {"status": "SKIPPED", "reason": "not_last_session_of_week"}
    return info_sources.fred_observations(context.settings, clock=context.clock)


STEPS: tuple[InfoStep, ...] = (
    # first: the retry starts 15 minutes after the job did, so the two requests stay apart
    InfoStep("squeezemetrics", "fetch", _squeezemetrics),
    InfoStep("earnings_calendar", "fetch", _fetch("earnings_calendar")),
    InfoStep("options_snapshot", "fetch", _options_snapshot),
    InfoStep("board_prices", "fetch", _board_prices),
    InfoStep("fred_release_dates", "fetch", _fetch("fred_release_dates")),
    InfoStep("federal_register", "fetch", _fetch("federal_register")),
    InfoStep("cftc_cot", "fetch", _fetch("cftc_cot")),
    InfoStep("fred_observations", "fetch", _fred_observations),
    InfoStep("industry_twse", "fetch", _fetch("industry_twse")),
    InfoStep("industry_census", "fetch", _fetch("industry_census")),
    InfoStep("industry_epoch", "fetch", _fetch("industry_epoch")),
    InfoStep("industry_sec_xbrl", "fetch", _fetch("industry_sec_xbrl")),
    InfoStep("sentiment_board", "boards", _source("sentiment_board")),
    InfoStep("options_board", "boards", _source("options_board")),
    InfoStep("events_calendar", "boards", _source("events_calendar")),
    InfoStep("macro_board", "boards", _source("macro_board")),
    InfoStep("industry_board", "boards", _source("industry_board")),
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def latest_session(now: datetime) -> date:
    return NyseSessionClock().latest_completed_session(now.astimezone(UTC))


def request_key(session: date) -> str:
    return f"info|{session.isoformat()}"


def _database(data_root: Path) -> Path:
    return data_root / "db" / "operations.sqlite"


@contextmanager
def _info_lock(data_root: Path):
    """One refresh phase at a time, so manual and scheduled runs never share step rows."""
    path = data_root / "db" / "info-refresh.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise PipelineBusy("information refresh already running") from error
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _failed_steps(step_of, run_id, steps, *, boards_since=None) -> list[str]:
    """Steps not finished; with ``boards_since`` a board success must be at least that new."""
    failed = []
    for step in steps:
        row = step_of(run_id, step.name)
        ok = row is not None and row["status"] in DONE_STATES
        if ok and boards_since is not None and step.phase == "boards":
            ok = datetime.fromisoformat(row["updated_at_utc"]) >= boards_since
        if not ok:
            failed.append(step.name)
    return failed


def run_info_phase(
    settings,
    *,
    session: date,
    phase: str | None = None,
    deadline: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
    steps: tuple[InfoStep, ...] | None = None,
) -> dict[str, Any]:
    """Run one phase (or both). Finished fetch steps are kept; boards always rerun."""
    steps = STEPS if steps is None else steps
    root = settings.resolved_data_dir
    base = {"session": session.isoformat(), "phase": phase or "all"}
    try:
        with _info_lock(root):
            registry = PipelineRegistry(_database(root))
            try:
                run_id = registry.start(request_key(session))["run_id"]
                results: dict[str, str] = {}
                for step in steps:
                    if phase is not None and step.phase != phase:
                        continue
                    row = registry.step(run_id, step.name)
                    if row and step.phase == "fetch" and row["status"] in DONE_STATES:
                        results[step.name] = row["status"]
                        continue
                    previous = json.loads(row["result_json"]) if row else {}
                    registry.begin_step(run_id, step.name)
                    if deadline is not None and clock() >= deadline:
                        registry.end_step(run_id, step.name, "NOT_STARTED", previous)
                        results[step.name] = "NOT_STARTED"
                        continue
                    context = InfoContext(settings, session, clock, previous, row is not None)
                    try:
                        with pipeline_lock(root):
                            result = step.run(context)
                    except Exception as error:  # steps are isolated from each other
                        result = {"status": "FAILED", "error_type": type(error).__name__}
                        if "failed" in previous:
                            result["failed"] = previous["failed"]
                    registry.end_step(run_id, step.name, result["status"], result)
                    results[step.name] = result["status"]
                failed = _failed_steps(registry.step, run_id, steps)
                status = "FAILED" if failed else "SUCCESS"
                registry.finish(run_id, status, {"failed_steps": failed})
            finally:
                registry.close()
    except PipelineBusy:
        return {**base, "status": "SKIPPED_BUSY"}
    phase_failed = any(value not in DONE_STATES for value in results.values())
    return {
        **base,
        "status": "FAILED" if phase_failed else "SUCCESS",
        "steps": results,
    }


def reopen_info_run(data_root: Path, session: date) -> Callable[[sqlite3.Connection], None]:
    """Writes for the transaction that reserves an attempt.

    A board counts as done only when the current attempt rebuilds it, and the summary of an
    earlier attempt must not stay visible.
    """
    PipelineRegistry(_database(data_root)).close()  # the tables exist before the transaction

    def reopen(db) -> None:
        run_id = insert_run(db, request_key(session))
        for step in STEPS:
            if step.phase == "boards":
                reset_step(db, run_id, step.name)
        update_run(db, run_id, "RUNNING", {})

    return reopen


def close_info_run(
    data_root: Path, session: date, status: str, summary: dict[str, Any]
) -> Callable[[sqlite3.Connection], None]:
    """Writes for the transaction that records an attempt which did not close its run."""
    PipelineRegistry(_database(data_root)).close()

    def close(db) -> None:
        run_id = insert_run(db, request_key(session))
        failed = _failed_steps(lambda run, name: step_row(db, run, name), run_id, STEPS)
        update_run(db, run_id, status, {"failed_steps": failed, **summary})

    return close


def run_process(argv: list[str], timeout_seconds: float) -> int | None:
    """Run a child with a hard timeout; None means it was stopped."""
    process = subprocess.Popen(
        argv,
        cwd=PROJECT_ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        return process.wait(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        return None
    except BaseException:
        process.kill()
        process.wait()
        raise


def start_watchdog(parent_pid: int | None, max_seconds: float | None) -> None:
    """Child side: exit once the parent is gone or the own limit passed, freeing the locks.

    The parent cannot clean up when it is killed. Its PID is passed in because it may
    already be gone by the time this runs.
    """
    if parent_pid is None and max_seconds is None:
        return
    end = None if max_seconds is None else time.monotonic() + max_seconds

    def watch() -> None:
        while (parent_pid is None or os.getppid() == parent_pid) and (
            end is None or time.monotonic() < end
        ):
            time.sleep(WATCHDOG_INTERVAL_SECONDS)
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def run_info_job(
    settings,
    window: dict[str, Any],
    *,
    now_utc: datetime | None = None,
    spawn: Callable[[list[str], float], int | None] = run_process,
    clock: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Tick side: fetch child, then boards child whatever happened, then the retry contract."""
    clock = clock or ((lambda: now_utc) if now_utc is not None else _utc_now)
    session, deadline = window["signal_session"], window["deadline"]
    started = _utc_now()
    children: dict[str, Any] = {}

    def child(phase: str, budget: timedelta) -> None:
        argv = [
            sys.executable, "-m", "quant_system", "automation", "info-refresh",
            "--session", session.isoformat(), "--phase", phase,
            "--deadline", deadline.isoformat(),
            "--parent-pid", str(os.getpid()),
            # past the parent's own timeout, so a living parent stops the child first
            "--max-seconds", str(budget.total_seconds() + KILL_GRACE_SECONDS),
        ]  # fmt: skip
        try:
            code = spawn(argv, budget.total_seconds())
            children[phase] = "TIMEOUT" if code is None else code
        except Exception as error:
            children[phase] = type(error).__name__

    fetch_budget = min(FETCH_TIMEOUT, deadline - clock() - BOARDS_TIMEOUT)
    if fetch_budget > timedelta(0):
        child("fetch", fetch_budget)
    boards_budget = min(BOARDS_TIMEOUT, deadline - clock())
    if boards_budget > timedelta(0):
        child("boards", boards_budget)

    registry = PipelineRegistry(_database(settings.resolved_data_dir))
    try:
        run_id = registry.start(request_key(session))["run_id"]
        failed = _failed_steps(registry.step, run_id, STEPS, boards_since=started)
        status = (
            "SUCCESS"
            if not failed
            else "DEGRADED"
            if window.get("final_attempt")
            else "FAILED"
        )
        registry.finish(run_id, status, {"failed_steps": failed})
    finally:
        registry.close()
    return {"status": status, "failed_steps": failed, "child_exit": children}


def info_refresh_status(data_root: Path) -> dict[str, Any] | None:
    """Latest refresh session, its status and unfinished steps (read only)."""
    path = _database(data_root)
    if not path.exists():
        return None
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        run = db.execute(
            "SELECT run_id,request_key,status,summary_json FROM pipeline_runs "
            "WHERE substr(request_key,1,5)='info|' ORDER BY request_key DESC LIMIT 1"
        ).fetchone()
        if run is None:
            return None
        states = dict(
            db.execute("SELECT step,status FROM pipeline_steps WHERE run_id=?", (run[0],))
        )
    except sqlite3.OperationalError:
        return None
    finally:
        db.close()
    # a finished run keeps its own verdict: a step success may predate a killed rebuild
    failed = None if run[2] == "RUNNING" else json.loads(run[3]).get("failed_steps")
    if failed is None:
        failed = [s.name for s in STEPS if states.get(s.name) not in DONE_STATES]
    return {"session": run[1].removeprefix("info|"), "status": run[2], "failed_steps": failed}
