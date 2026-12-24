from datetime import date

import pytest

from quant_system.events.expirations import monthly_expirations


def _one(month: int) -> date:
    return monthly_expirations(date(2026, month, 1), date(2026, month, 28))[0].expiration_date


def test_juneteenth_moves_to_prev_session():
    assert _one(6) == date(2026, 6, 18)


def test_april_and_january():
    assert _one(4) == date(2026, 4, 17)
    assert _one(1) == date(2026, 1, 16)


def test_range_ordered_and_metadata():
    rows = monthly_expirations(date(2026, 11, 15), date(2027, 2, 1))
    assert [r.month for r in rows] == ["2026-11", "2026-12", "2027-01", "2027-02"]
    assert [r.expiration_date for r in rows] == sorted(r.expiration_date for r in rows)
    assert all(r.rule == "third_friday_prev_session" and r.rule_verified is False for r in rows)


def test_out_of_range_raises():
    with pytest.raises(ValueError):
        monthly_expirations(date(2005, 12, 1), date(2006, 3, 1))
    with pytest.raises(ValueError):
        monthly_expirations(date(2030, 6, 1), date(2031, 1, 1))
