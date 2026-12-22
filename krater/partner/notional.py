"""What an hour of partner compute is worth (docs/compute/partner.md "Notional value").

Partner compute costs Patchwork nothing, but each GPU-hour is priced at a notional rate, so a project can't use
unlimited free compute and grant reports can say what the compute was worth: the median interruptible price of the same
GPU model in Krater's price history (`/pricing/history`, `gpu_price_samples`) at the time of the run. The rate a
machine is rented at is kept on its `compute_instances` row (`gpu_microusd`), as for every provider.

A sample's prices include the price history's basis disk (`price_history_disk_gb`), so the rate does too.
"""

from __future__ import annotations

from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import GpuPriceSample

#: The samples whose medians make the rate: the last day's.
RECENT = timedelta(hours=24)
#: With none that recent, the latest sample this old or newer.
FALLBACK = timedelta(days=30)


def _series(gpu_name: str) -> sa.Select:
    return sa.select(GpuPriceSample.median_microusd).where(
        GpuPriceSample.provider == "vast",
        GpuPriceSample.gpu_name == gpu_name,
        GpuPriceSample.rental_type == "bid",
        GpuPriceSample.num_gpus == 1,
        GpuPriceSample.median_microusd.is_not(None),
    )


def rate_microusd(session: Session, gpu_name: str, at: datetime) -> int | None:
    """One GPU of `gpu_name` for an hour at `at`, in micro-dollars: the median of the price history's interruptible
    medians over the day before `at`, else the latest within `FALLBACK`. `None` when the history has no price for it:
    Krater then offers no machine of that model, rather than value it at nothing."""
    recent = sorted(
        session.scalars(
            _series(gpu_name).where(GpuPriceSample.sampled_at > at - RECENT, GpuPriceSample.sampled_at <= at)
        )
    )
    if recent:
        middle = len(recent) // 2
        if len(recent) % 2:
            return recent[middle]
        return -(-(recent[middle - 1] + recent[middle]) // 2)  # rounded up: integers only
    return session.scalar(
        _series(gpu_name)
        .where(GpuPriceSample.sampled_at > at - FALLBACK, GpuPriceSample.sampled_at <= at)
        .order_by(GpuPriceSample.sampled_at.desc())
        .limit(1)
    )
