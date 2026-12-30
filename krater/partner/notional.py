"""What an hour of partner compute is worth (docs/compute/partner.md "Notional value").

Partner compute costs Patchwork nothing, but each hour of a machine has a price, so that a project can't use unlimited
free compute and grant reports can say what the compute was worth. It is one fixed price for any machine, however many
of its GPUs a job uses, which admins set on `/admin/compute` (`provider_settings.machine_price`). The rate a machine is
rented at is kept on its `compute_instances` row (`gpu_microusd`), as for every provider.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from krater.services import provider_settings


def machine_hour_microusd(session: Session) -> int:
    """An hour of one partner machine, in micro-dollars, before the provider's multiplier (the scheduler applies it)."""
    price = provider_settings.machine_price(session, "partner")
    if price is None:
        raise RuntimeError("partner compute is registered without its fixed price")
    return price
