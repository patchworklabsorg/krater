"""What a compute job may cost before it runs, and what it cost, part by part.

Before: `estimate` turns a job's prices, runtime and data estimate into an upper bound ("up to $X at the max runtime",
since the max runtime is a limit, not a prediction) and, when Krater has price history for its GPU models, what
that shape costs per hour at recent prices. Shown on the job form (the "Estimate the cost" button), the job page,
the API and `krater submit --estimate`.

After: `breakdown` splits a job's spend into GPU, disk, data in (with the image pull) and data out, Krater's own
estimate (`ComputeInstance.est_*_microusd`) next to what Vast charged for each (`charged_items`). Shown on the job
page and in the job-ended notice.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import ComputeJob, GpuPriceSample
from krater.services import provider_settings, smoke

MICROUSD_PER_CENT = 10_000
BYTES_PER_GB = 1_000_000_000
#: Whose prices the history has (`krater.services.price_history`).
SAMPLED_PROVIDER = "vast"
#: How far back the price history is read for an estimate.
MARKET_WINDOW = timedelta(hours=24)


class _Shape(Protocol):
    gpu_names: tuple[str, ...] | list[str]
    num_gpus: int
    interruptible: bool
    max_microusd: int
    target_microusd: int
    max_runtime_minutes: int
    data_in_gb: int | None
    data_out_gb: int | None


@dataclass(frozen=True)
class MarketPrice:
    """Full hourly cost of this shape at recent prices: the cheapest seen, and the typical (median) offer."""

    low_microusd: int
    typical_microusd: int
    samples: int


@dataclass(frozen=True)
class JobEstimate:
    rental_type: str
    max_hourly_microusd: int
    runtime_hours: Decimal
    # The most the machine costs over the max runtime, at the job's max price.
    up_to_cents: int
    # The member's data estimate at the transfer price cap: the most it costs. 0 without an estimate.
    data_cents: int
    market: MarketPrice | None
    # Its provider has one price for every machine, with the data in it: no max price, no market.
    fixed: bool = False
    # Whether its provider bills data on top of the hours (`ProviderInfo.bills_data`).
    bills_data: bool = True
    # Whether Krater keeps a price history of its provider's machines, which `market` comes from.
    sampled: bool = True
    # A cluster's costs are for all its machines, except `max_hourly_microusd`, which is one machine's.
    machines: int = 1

    @property
    def total_up_to_cents(self) -> int:
        return self.up_to_cents + self.data_cents

    @property
    def market_above_max(self) -> bool:
        return self.market is not None and self.market.low_microusd > self.max_hourly_microusd

    def as_json(self) -> dict:
        return {
            "rental_type": self.rental_type,
            "machines": self.machines,
            "max_hourly_microusd": self.max_hourly_microusd,
            "runtime_hours": float(self.runtime_hours),
            "up_to_cents": self.up_to_cents,
            "data_cents": self.data_cents,
            "total_up_to_cents": self.total_up_to_cents,
            "market": None
            if self.market is None
            else {
                "low_microusd": self.market.low_microusd,
                "typical_microusd": self.market.typical_microusd,
                "samples": self.market.samples,
            },
        }

    def summary(self) -> str:
        """One plain sentence or two, for the CLI and notices."""
        if self.machines > 1:
            return (
                f"Up to ${self.up_to_cents / 100:,.2f} if it runs its full {_hours(self.runtime_hours)}, at "
                f"${self.max_hourly_microusd / 1_000_000:.2f} an hour for each of its {self.machines} machines."
            )
        if self.fixed:
            return (
                f"Up to ${self.up_to_cents / 100:,.2f} if it runs its full {_hours(self.runtime_hours)}, at the fixed "
                f"price of ${self.max_hourly_microusd / 1_000_000:.2f} an hour for the machine."
            )
        text = (
            f"Up to ${self.up_to_cents / 100:,.2f} if it runs its full {_hours(self.runtime_hours)} at its max price"
            + (f", plus up to ${self.data_cents / 100:,.2f} of data at the price cap" if self.data_cents else "")
            + ". Most jobs finish sooner and cost less."
        )
        if self.market is not None:
            text += (
                f" Recent prices for this shape: ${self.market.low_microusd / 1_000_000:.3f}/h cheapest, "
                f"${self.market.typical_microusd / 1_000_000:.3f}/h typical."
            )
            if self.market_above_max:
                text += " Even the cheapest is above its max price, so expect it to wait."
        return text


def _hours(hours: Decimal) -> str:
    """A max runtime for people: "20 minutes", "1 hour", "1 hour 30 minutes", "8 hours" (not "0.333333 hours")."""
    minutes = max(round(hours * 60), 1 if hours > 0 else 0)
    whole, rest = divmod(minutes, 60)
    parts = []
    if whole:
        parts.append(f"{whole} hour" + ("" if whole == 1 else "s"))
    if rest or not whole:
        parts.append(f"{rest} minute" + ("" if rest == 1 else "s"))
    return " ".join(parts)


def market_price(session: Session, job: _Shape, *, now: datetime) -> MarketPrice | None:
    """The shape's recent full hourly cost from Krater's price history (1-GPU samples, scaled by the GPU count).
    `None` for a job that takes any GPU model by memory, or with no samples in the window."""
    names = list(job.gpu_names or [])
    if not names:
        return None
    rows = list(
        session.scalars(
            sa.select(GpuPriceSample).where(
                GpuPriceSample.gpu_name.in_(names),
                GpuPriceSample.rental_type == ("bid" if job.interruptible else "ondemand"),
                GpuPriceSample.num_gpus == 1,
                GpuPriceSample.sampled_at >= now - MARKET_WINDOW,
                GpuPriceSample.min_microusd.is_not(None),
            )
        )
    )
    if not rows:
        return None
    low = min(row.min_microusd for row in rows)
    typical = int(statistics.median(row.median_microusd or row.min_microusd for row in rows))
    scale = max(job.num_gpus, 1)
    return MarketPrice(low_microusd=low * scale, typical_microusd=typical * scale, samples=len(rows))


def estimate(
    session: Session,
    job: _Shape,
    *,
    transfer_cap_microusd_per_gb: int,
    now: datetime,
    inputs_bytes: int | None = None,
) -> JobEstimate:
    """`inputs_bytes`: the size of the project inputs it copies in (a queued job's own `inputs_bytes` by default)."""
    provider = getattr(job, "provider", None) or "vast"
    fixed = provider_settings.machine_rate(session, provider) is not None
    info = providers.info(provider)
    bills_data = info is None or info.bills_data
    machines = getattr(job, "machines", 1)
    minutes = smoke.runtime_cap_minutes(job)  # a smoke test is priced at its own short cap
    runtime_hours = Decimal(minutes) / 60
    up_to = math.ceil(machines * job.max_microusd * minutes / 60 / MICROUSD_PER_CENT)
    if inputs_bytes is None:
        inputs_bytes = getattr(job, "inputs_bytes", 0) or 0
    data_bytes = machines * (((job.data_in_gb or 0) + (job.data_out_gb or 0)) * BYTES_PER_GB + inputs_bytes)
    data = math.ceil(data_bytes * transfer_cap_microusd_per_gb / BYTES_PER_GB / MICROUSD_PER_CENT)
    return JobEstimate(
        rental_type="bid" if job.interruptible else "ondemand",
        max_hourly_microusd=job.max_microusd,
        runtime_hours=runtime_hours,
        up_to_cents=up_to,
        data_cents=data if bills_data else 0,
        market=market_price(session, job, now=now) if provider == SAMPLED_PROVIDER else None,
        fixed=fixed,
        bills_data=bills_data,
        sampled=provider == SAMPLED_PROVIDER,
        machines=machines,
    )


# -- What it cost --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CostLine:
    label: str
    estimate_microusd: int
    # What Vast charged for it at the last hourly check; `None` before any check.
    charged_microusd: int | None


@dataclass(frozen=True)
class Breakdown:
    lines: tuple[CostLine, ...]
    # Krater's estimate split by part only covers machines rented since the split was kept (2026-11-12).
    split_known: bool
    charged: bool

    def notice_cents(self, total_cents: int) -> dict[str, int]:
        """GPU, disk and data (everything else) in cents that add up to `total_cents`, the job's spend, which is
        rounded up once. Rounding each part up on its own made a $0.01 job read "GPU $0.01, disk $0.01, data $0.02"
        (staging, 2026-11-12). Split by each part's share, Vast's figure where it has one; leftover cents go to the
        largest remainders."""
        micro = {
            line.label: line.charged_microusd if line.charged_microusd is not None else line.estimate_microusd
            for line in self.lines
        }
        weights = {
            "gpu": micro.get("GPU", 0),
            "disk": micro.get("Disk", 0),
            "data": sum(amount for label, amount in micro.items() if label not in ("GPU", "Disk")),
        }
        whole = sum(weights.values())
        if total_cents <= 0 or whole <= 0:
            return {"gpu": max(total_cents, 0), "disk": 0, "data": 0}
        shares = {name: divmod(total_cents * weight, whole) for name, weight in weights.items()}
        cents = {name: share for name, (share, _) in shares.items()}
        by_remainder = sorted(weights, key=lambda name: shares[name][1], reverse=True)
        for name in by_remainder[: total_cents - sum(cents.values())]:
            cents[name] += 1
        return cents


#: Krater's parts against Vast's item types. Vast's `bwd` covers the image pull too.
_PARTS = (
    ("GPU", ("est_gpu_microusd",), ("gpu",)),
    ("Disk", ("est_disk_microusd",), ("disk",)),
    ("Data in (and image pulls)", ("est_image_microusd", "est_transfer_in_microusd"), ("bwd",)),
    ("Data out", ("est_transfer_out_microusd",), ("bwu",)),
)


def breakdown(job: ComputeJob) -> Breakdown:
    instances = list(job.instances)
    charged_any = any(row.charged_items for row in instances)
    known_types = {kind for _, _, kinds in _PARTS for kind in kinds}
    lines = []
    for label, est_fields, kinds in _PARTS:
        est = sum(getattr(row, f) or 0 for row in instances for f in est_fields)
        charged = (
            sum((row.charged_items or {}).get(kind, 0) for row in instances for kind in kinds) if charged_any else None
        )
        lines.append(CostLine(label, est, charged))
    if charged_any:
        other = sum(
            amount for row in instances for kind, amount in (row.charged_items or {}).items() if kind not in known_types
        )
        if other:
            lines.append(CostLine("Other", 0, other))
    split_known = any(line.estimate_microusd for line in lines) or not any(row.accrued_microusd for row in instances)
    return Breakdown(lines=tuple(lines), split_known=split_known, charged=charged_any)
