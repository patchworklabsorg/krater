"""Partner compute's notional rate: the price history's interruptible median (`krater.partner.notional`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from krater.partner import notional
from tests.partner.support import price

AT = datetime(2026, 10, 11, 12, 0, tzinfo=UTC)


def test_the_rate_is_the_median_of_the_last_days_medians(db_session) -> None:
    for hours, median in ((1, 100_000), (5, 300_000), (20, 200_000), (30, 900_000)):
        price(db_session, AT - timedelta(hours=hours), median=median)

    # 30 hours ago is outside the day.
    assert notional.rate_microusd(db_session, "RTX 3090", AT) == 200_000


def test_an_even_count_takes_the_middle_two_rounded_up(db_session) -> None:
    price(db_session, AT - timedelta(hours=1), median=100_001)
    price(db_session, AT - timedelta(hours=2), median=200_000)

    assert notional.rate_microusd(db_session, "RTX 3090", AT) == 150_001


def test_samples_after_the_run_dont_count(db_session) -> None:
    price(db_session, AT - timedelta(hours=1), median=100_000)
    price(db_session, AT + timedelta(hours=1), median=900_000)

    assert notional.rate_microusd(db_session, "RTX 3090", AT) == 100_000


def test_with_no_sample_that_day_the_latest_in_thirty_days_is_used(db_session) -> None:
    price(db_session, AT - timedelta(days=10), median=120_000)
    price(db_session, AT - timedelta(days=3), median=130_000)

    assert notional.rate_microusd(db_session, "RTX 3090", AT) == 130_000


def test_no_rate_without_a_price_for_the_model(db_session) -> None:
    price(db_session, AT - timedelta(days=31), median=120_000)
    price(db_session, AT - timedelta(hours=1), gpu_name="RTX 4090", median=400_000)

    assert notional.rate_microusd(db_session, "RTX 3090", AT) is None
