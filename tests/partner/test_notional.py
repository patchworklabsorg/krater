"""Partner compute's price: one for an hour of any machine, which admins set (`krater.partner.notional`)."""

from __future__ import annotations

import pytest

from krater.models import ComputeProviderSettings
from krater.partner import notional
from krater.services import provider_settings


def test_a_machine_costs_fifteen_cents_an_hour_until_an_admin_sets_another_price(db_session) -> None:
    assert notional.machine_hour_microusd(db_session) == 150_000

    db_session.add(
        ComputeProviderSettings(provider="partner", machine_hour_microusd=200_000, price_multiplier_bp=5_000)
    )
    db_session.flush()

    assert notional.machine_hour_microusd(db_session) == 200_000
    # The scheduler multiplies what the provider asks, so what a budget pays has it once.
    assert provider_settings.machine_rate(db_session, "partner") == 100_000


@pytest.mark.parametrize("provider", ["vast", "lambda", "nowhere"])
def test_the_others_have_no_fixed_price(db_session, provider) -> None:
    assert provider_settings.machine_rate(db_session, provider) is None
