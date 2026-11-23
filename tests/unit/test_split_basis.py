import numpy as np
import pandas as pd
import pytest

from quant_system.domain.clocks import NyseSessionClock
from quant_system.quality.prices import split_basis_mismatches

SESSIONS = [
    t.date() for t in NyseSessionClock().calendar.sessions_in_range("2026-01-05", "2026-04-30")
]


def frame(closes, split_at=None, factor=3.0):
    return pd.DataFrame(
        {
            "symbol": "X",
            "session_date_ny": SESSIONS[: len(closes)],
            "close": closes,
            "split_factor": [factor if i == split_at else 1.0 for i in range(len(closes))],
        }
    )


def test_unadjusted_split_is_flagged() -> None:
    result = split_basis_mismatches(frame([300, 303, 306, 102, 103], split_at=3))
    assert result == {"X": SESSIONS[3]}


def test_seam_before_split_bar_is_flagged() -> None:
    # Overlap refresh adjusted the last few bars; the seam sits 3 sessions before the split bar.
    closes = [300, 303, 306, 102, 103, 104, 98, 99]
    assert split_basis_mismatches(frame(closes, split_at=6)) == {"X": SESSIONS[6]}


def test_adjusted_split_is_not_flagged() -> None:
    assert split_basis_mismatches(frame([100, 101, 102, 102, 103], split_at=3)) == {}


def test_split_outside_lookback_is_not_flagged() -> None:
    closes = [300, 303, 102] + [103] * 40
    assert split_basis_mismatches(frame(closes, split_at=2), lookback_sessions=30) == {}


def test_stale_symbol_old_split_is_not_flagged_against_as_of() -> None:
    data = frame([300, 303, 306, 102, 103], split_at=3)
    assert split_basis_mismatches(data, as_of=SESSIONS[3 + 31]) == {}
    assert split_basis_mismatches(data, as_of=SESSIONS[3 + 30]) == {"X": SESSIONS[3]}


def test_seam_just_outside_window_is_not_flagged() -> None:
    # Seam pair is rows (0, 1); both bars must lie in [s - lookback, s] with s = row 5.
    closes = [300, 100, 100, 100, 100, 100]
    assert split_basis_mismatches(frame(closes, split_at=5), lookback_sessions=3) == {}
    assert split_basis_mismatches(frame(closes, split_at=5), lookback_sessions=4) == {}
    assert split_basis_mismatches(frame(closes, split_at=5), lookback_sessions=5) == {
        "X": SESSIONS[5]
    }


def test_large_move_without_split_factor_is_not_flagged() -> None:
    assert split_basis_mismatches(frame([300, 303, 102, 103])) == {}


@pytest.mark.parametrize(
    ("factor", "closes"),
    [
        (0.2, [20, 20.2, 101, 102]),  # 1:5 reverse split, old basis seam at the split bar
        (0.5, [50, 51, 101, 102]),
    ],
)
def test_reverse_split_is_flagged(factor, closes) -> None:
    assert split_basis_mismatches(frame(closes, split_at=2, factor=factor)) == {"X": SESSIONS[2]}


def test_nan_close_in_window_is_tolerated() -> None:
    assert split_basis_mismatches(frame([300, np.nan, 306, 102, 103], split_at=3)) == {
        "X": SESSIONS[3]
    }
    assert split_basis_mismatches(frame([100, np.nan, 100, 100, 100], split_at=3)) == {}


@pytest.mark.parametrize(
    ("ratio", "flagged"),
    [(2.41, True), (3.59, True), (2.39, False), (3.61, False)],  # k=3, boundary 2.4..3.6
)
def test_ratio_boundary(ratio, flagged) -> None:
    result = split_basis_mismatches(frame([100 * ratio, 100, 100, 100], split_at=3))
    assert bool(result) is flagged
