"""How often a provider takes its interruptible machines back, from Krater's own rentals.

A cloud's offer is a size in a region, which Krater rents again and again, so its past rentals say how the next one will
go. `rate` puts that on each offer (`Offer.interruption_rate`), and `offers.choose` weighs it against the price. The
provider's own figure, when it gives one, counts like `PRIOR_HOURS` of rentals: it decides at first, and Krater's own
numbers do once there are enough. Nothing is stored for this: every rental is a `ComputeInstance` that says how long it
ran and why it ended.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeInstance
from krater.providers.types import Offer

#: Older rentals say little about a cloud's spare machines now.
WINDOW = timedelta(days=30)
#: How many hours of Krater's own rentals weigh as much as the figure it starts from.
PRIOR_HOURS = 20.0
#: That figure for an offer whose provider gives none, as a share per hour.
DEFAULT_RATE = 0.05
#: `ComputeInstance.destroy_reason` of a machine that the provider took back (the scheduler's `ENDED_BY_PROVIDER`).
TAKEN_BACK = "ended by the provider"
#: The same, of one that Krater ended because compute was stopped (the scheduler's `HALTED`).
STOPPED_ALL = "compute stopped"


def seen(session: Session, provider: str, *, now: datetime) -> dict[str, tuple[int, float]]:
    """For each offer that `provider` rented to Krater as interruptible in `WINDOW`: how many machines it took back
    while they ran, and the hours that all of them ran."""
    rows = session.execute(
        sa.select(
            ComputeInstance.provider_offer_id,
            sa.func.count().filter(ComputeInstance.destroy_reason == TAKEN_BACK),
            sa.func.sum(ComputeInstance.run_seconds),
        )
        .where(
            ComputeInstance.provider == provider,
            ComputeInstance.interruptible.is_(True),
            ComputeInstance.running_since.is_not(None),
            ComputeInstance.created_at >= now - WINDOW,
        )
        .group_by(ComputeInstance.provider_offer_id)
    )
    return {offer_id: (taken, float(seconds or 0) / 3600) for offer_id, taken, seconds in rows if offer_id}


def rate(session: Session, provider: str, offers: list[Offer], *, now: datetime) -> list[Offer]:
    """`offers` with the interruption rate Krater expects of each. Unchanged when neither the provider nor Krater's
    rentals say anything: then nothing tells them apart."""
    rentals = seen(session, provider, now=now)
    if not any(offer.interruption_rate is not None or offer.id in rentals for offer in offers):
        return offers
    rated = []
    for offer in offers:
        first = offer.interruption_rate if offer.interruption_rate is not None else DEFAULT_RATE
        taken, hours = rentals.get(offer.id, (0, 0.0))
        rated.append(replace(offer, interruption_rate=(taken + first * PRIOR_HOURS) / (hours + PRIOR_HOURS)))
    return rated
