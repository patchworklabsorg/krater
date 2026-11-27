"""A provider's prices as a project's budget counts them: its own, times the admin's price multiplier.

`budget_offer` is the one place a multiplier is applied. The scheduler and live prices pass every offer through it as
it arrives from the provider, so everything after (the job's target and max, the project's hourly cap, the budget
hold, spend, prices members see) reads the multiplied price. What a provider is actually paid is the price divided
back (`krater.compute.spend.list_microusd`).
"""

from __future__ import annotations

import dataclasses
from decimal import ROUND_HALF_UP, Decimal

from krater.providers.money import MICROUSD_PER_USD
from krater.providers.types import Offer

#: 1.00x in basis points.
ONE_BP = 10_000

#: The smallest non-zero dollar price after multiplying: one micro-dollar.
_MICRO = Decimal(1) / MICROUSD_PER_USD


def multiply_usd(price: Decimal, multiplier_bp: int) -> Decimal:
    """`price` (dollars) times `multiplier_bp`, rounded half up to the micro-dollar. A price that isn't zero never
    becomes zero, so a cheap machine is never free."""
    if multiplier_bp == ONE_BP or price == 0:
        return price
    multiplied = (price * multiplier_bp / ONE_BP).quantize(_MICRO, rounding=ROUND_HALF_UP)
    return multiplied if multiplied != 0 else _MICRO.copy_sign(price)


def multiply_microusd(microusd: int, multiplier_bp: int) -> int:
    """Integer micro-dollars times `multiplier_bp`, rounded half up, never zero for a non-zero price."""
    if multiplier_bp == ONE_BP or microusd == 0:
        return microusd
    multiplied = (microusd * multiplier_bp * 2 + ONE_BP) // (2 * ONE_BP)
    return multiplied if multiplied != 0 else (1 if microusd > 0 else -1)


def budget_offer(offer: Offer, multiplier_bp: int) -> Offer:
    """`offer` with every price multiplied: on demand, interruptible, disk, transfer in and out, and the fixed hourly
    charge. At 1.00x it is `offer` itself. A provider's own subclass keeps its own fields as they were."""
    if multiplier_bp == ONE_BP:
        return offer
    return dataclasses.replace(
        offer,
        on_demand_price=multiply_usd(offer.on_demand_price, multiplier_bp),
        interruptible_price=(
            multiply_usd(offer.interruptible_price, multiplier_bp) if offer.interruptible_price is not None else None
        ),
        disk_price_gb_month=multiply_usd(offer.disk_price_gb_month, multiplier_bp),
        transfer_in_microusd_per_gb=multiply_microusd(offer.transfer_in_microusd_per_gb, multiplier_bp),
        transfer_out_microusd_per_gb=multiply_microusd(offer.transfer_out_microusd_per_gb, multiplier_bp),
        fixed_hourly=multiply_usd(offer.fixed_hourly, multiplier_bp),
    )


def free_offer(offer: Offer) -> Offer:
    """`offer` at no cost, for a provider that bills nothing (`ProviderInfo.funding == "free"`): its rental accrues
    nothing and holds no budget."""
    return dataclasses.replace(
        offer,
        on_demand_price=Decimal(0),
        interruptible_price=Decimal(0) if offer.interruptible_price is not None else None,
        disk_price_gb_month=Decimal(0),
        transfer_in_microusd_per_gb=0,
        transfer_out_microusd_per_gb=0,
        fixed_hourly=Decimal(0),
    )


def list_microusd(microusd: int, multiplier_bp: int) -> int:
    """A multiplied figure back at the provider's own price, rounded half up."""
    if multiplier_bp == ONE_BP or microusd == 0:
        return microusd
    return (microusd * ONE_BP * 2 + multiplier_bp) // (2 * multiplier_bp)


def list_ceiling(microusd: int, multiplier_bp: int) -> int:
    """A multiplied limit (a price cap, a job's max) as the provider's own price, rounded up: the highest own price that
    is still within the limit once multiplied, give or take the rounding of `multiply_microusd`."""
    if multiplier_bp == ONE_BP or microusd == 0:
        return microusd
    return -(-microusd * ONE_BP // multiplier_bp)
