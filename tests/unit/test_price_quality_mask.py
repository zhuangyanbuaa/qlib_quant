import pandas as pd

from quant_system.quality.prices import price_quality_mask


def test_migration_stale_flag_alone_does_not_reject_a_bar() -> None:
    good = {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 1, "is_stale": True}
    frame = pd.DataFrame(
        [
            {**good, "quality_flags": ["stale_at_migration"]},
            {**good, "quality_flags": []},
            {**good, "close": -1.0, "quality_flags": ["stale_at_migration"]},
            {**good, "quality_flags": ["stale_at_migration", "quality_blocked"]},
        ]
    )

    assert price_quality_mask(frame).tolist() == [True, False, False, False]
    assert not price_quality_mask(frame.drop(columns="quality_flags")).any()


def test_missing_flag_cells_behave_like_empty_flags() -> None:
    bar = {"open": 10.0, "high": 11.0, "low": 9.0, "close": 10.0, "volume": 1}
    frame = pd.DataFrame(
        [
            {**bar, "is_stale": stale, "quality_flags": flags}
            for flags in (None, float("nan"))
            for stale in (True, False)
        ]
    )

    assert price_quality_mask(frame).tolist() == [False, True, False, True]
