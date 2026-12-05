from datetime import UTC, date, datetime, timedelta

import pytest
from typer.testing import CliRunner

from quant_system.cli import app
from quant_system.settings import get_settings
from quant_system.storage.events import (
    EarningsEvent,
    EarningsStatus,
    ManualEarnings,
    _sessions,
    earnings_blackout,
    earnings_blackout_series,
    load_manual_earnings,
)
from quant_system.storage.parquet import ParquetRepository

runner = CliRunner()
DAYS, INDEX = _sessions()
E0 = date(2024, 1, 2)  # an old 8-K reaction day; the estimate is E0 + 63 sessions
EST = DAYS[INDEX[E0] + 63]
MAN = date(2024, 6, 3)  # manual E; the estimate is clear around it (first rolled cycle opens later)


def at(day, k):
    return DAYS[INDEX[day] + k]


def utc(d, hour=22):
    return datetime(d.year, d.month, d.day, hour, tzinfo=UTC)


OLD = EarningsEvent(E0, utc(E0))


def gate(fill, manual, events=(OLD,), cutoff=None):
    return earnings_blackout(
        "MU", fill, cutoff or utc(fill), events=events, manual=manual
    ).status


def test_manual_wins_and_window_is_e_minus_3_to_e():
    m = [ManualEarnings(MAN, utc(date(2024, 3, 1)))]
    assert gate(at(MAN, -4), m) == EarningsStatus.CLEAR
    assert gate(at(MAN, -3), m) == EarningsStatus.BLOCKED
    assert gate(MAN, m) == EarningsStatus.BLOCKED
    # the estimate alone is clear here
    assert gate(at(MAN, -4), []) == EarningsStatus.CLEAR
    assert gate(at(MAN, -3), []) == EarningsStatus.CLEAR
    assert earnings_blackout(  # manual priority also covers a stock with no 8-K history
        "MU", at(MAN, -3), utc(MAN), events=[], manual=m
    ).status == EarningsStatus.BLOCKED


def test_manual_beats_estimate_when_estimate_would_block():
    far = at(EST, 30)  # estimate blocks [EST-8, EST+20]; manual says the report is much later
    m = [ManualEarnings(far, utc(date(2024, 3, 1)))]
    day = at(EST, 0)
    assert gate(day, []) == EarningsStatus.BLOCKED
    assert gate(day, m) == EarningsStatus.CLEAR


def test_manual_override_tag_only_when_clear_beats_blocked_estimate():
    m = [ManualEarnings(at(EST, 30), utc(date(2024, 3, 1)))]
    day = at(EST, 0)
    got = earnings_blackout("MU", day, utc(day), events=[OLD], manual=m)
    assert got.status == EarningsStatus.CLEAR and "manual_overrides_estimate" in got.tags
    one = [ManualEarnings(MAN, utc(date(2024, 3, 1)))]
    plain = earnings_blackout("MU", at(MAN, -3), utc(MAN), events=[], manual=one)
    assert plain.tags == ()


def test_expired_manual_without_events_is_unknown_and_lookahead_boundary():
    m = [ManualEarnings(MAN, utc(date(2024, 3, 1)))]
    assert gate(at(MAN, 1), m, events=[]) == EarningsStatus.UNKNOWN
    assert gate(at(MAN, -63), m, events=[]) == EarningsStatus.CLEAR  # E-63 is live
    assert gate(at(MAN, -64), m, events=[]) == EarningsStatus.UNKNOWN  # E-64 is not


def test_available_at_filter():
    m = [ManualEarnings(MAN, utc(date(2024, 5, 29)))]
    fill = at(MAN, -2)
    assert gate(fill, m, cutoff=utc(date(2024, 5, 28))) == EarningsStatus.CLEAR  # not yet entered
    assert gate(fill, m, cutoff=utc(date(2024, 5, 29))) == EarningsStatus.BLOCKED
    assert gate(fill, m, events=[], cutoff=utc(date(2024, 5, 28))) == EarningsStatus.UNKNOWN


def test_expired_manual_falls_back_to_estimate():
    m = [ManualEarnings(MAN, utc(date(2024, 3, 1)))]
    after = at(MAN, 1)
    assert gate(after, m) == gate(after, [])
    assert gate(at(EST, 63), m) == EarningsStatus.BLOCKED  # next cycle: estimate is back


def test_far_future_manual_does_not_silence_the_estimate():
    m = [ManualEarnings(at(EST, 100), utc(date(2024, 3, 1)))]
    assert gate(at(EST, 0), m) == EarningsStatus.BLOCKED


def test_etf_exempt_ignores_manual():
    m = [ManualEarnings(MAN, utc(date(2024, 3, 1)))]
    got = earnings_blackout(
        "QQQ", MAN, utc(MAN), events=[], etf_symbols=["QQQ"], manual=m
    )
    assert got.status == EarningsStatus.ETF_EXEMPT


def test_series_matches_single():
    m = [ManualEarnings(MAN, utc(at(MAN, -10)))]
    fills = [at(MAN, k) for k in range(-15, 6)]
    cuts = [utc(at(f, -1)) for f in fills]
    series = earnings_blackout_series("MU", fills, cuts, events=[OLD], manual=m)
    single = [
        earnings_blackout("MU", f, c, events=[OLD], manual=m).status
        for f, c in zip(fills, cuts, strict=True)
    ]
    assert series.status == single
    assert EarningsStatus.BLOCKED in single and EarningsStatus.CLEAR in single


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("QUANT_DATA_DIR", str(tmp_path))
    get_settings.cache_clear()
    yield ParquetRepository(tmp_path)
    get_settings.cache_clear()


def add(*extra, **over):
    args = {"--symbol": "mu", "--reaction-date": "2026-12-17", "--timing": "amc",
            "--source-url": "https://ir.example.com/mu"}  # fmt: skip
    args.update(over)
    flat = [x for kv in args.items() for x in kv if x is not None]
    return runner.invoke(app, ["data", "add-earnings-date", *flat, *extra])


def test_cli_appends_with_metadata_and_never_rewrites(env):
    before = datetime.now(UTC) - timedelta(seconds=5)
    assert add().exit_code == 0
    first = env.read_earnings_schedule().to_pylist()
    assert len(first) == 1
    row = first[0]
    assert row["symbol"] == "MU" and row["reaction_date"] == date(2026, 12, 17)
    assert row["timing"] == "amc" and row["source"] == "manual" and row["is_stale"] is False
    assert row["fetched_at_utc"] == row["available_at_utc"] >= before
    assert row["quality_flags"] == ["manual_entry"] and row["source_version"]
    assert add(**{"--timing": "bmo"}).exit_code == 0
    rows = env.read_earnings_schedule().to_pylist()
    assert len(rows) == 2 and row in rows  # the first record is untouched
    assert [m.reaction_day for m in load_manual_earnings(env, "mu")] == [date(2026, 12, 17)] * 2


@pytest.mark.parametrize(
    "over",
    [
        {"--timing": "intraday"},
        {"--source-url": "not a url"},
        {"--reaction-date": "2026-12-19"},  # Saturday
        {"--reaction-date": "12/17/2026"},
    ],
)
def test_cli_validation(env, over):
    result = add(**over)
    assert result.exit_code != 0
    assert env.read_earnings_schedule().num_rows == 0


def test_cli_source_url_required(env):
    result = runner.invoke(
        app,
        ["data", "add-earnings-date", "--symbol", "MU", "--reaction-date", "2026-12-17",
         "--timing", "amc"],
    )  # fmt: skip
    assert result.exit_code != 0 and env.read_earnings_schedule().num_rows == 0


def test_cli_echoes_reaction_day_and_warns_on_past_date_but_writes(env):
    result = add(**{"--reaction-date": "2024-06-03"})
    assert result.exit_code == 0 and "reaction day = 2024-06-03" in result.output
    assert "WARNING" in result.output and env.read_earnings_schedule().num_rows == 1
