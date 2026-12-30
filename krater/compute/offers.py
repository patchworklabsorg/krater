"""Choosing an offer for a job: full hourly cost, the bid, and the ranking.

Full hourly cost is the GPU price (the bid for an interruptible rental, the on-demand price otherwise) plus the job's
disk at the host's storage price and what else bills whatever the machine does (`Offer.fixed_hourly`). It is what the
target, the max price and the project's hourly cap are all compared with.

Data transfer is billed per GB on top of it, at the host's own prices. No host above the transfer price cap is ever
chosen. The ranking adds, at each host, what the job's data would cost (the member's estimate, plus the image pull
when Krater knows the image's size), and the time the pull takes at the host's download speed, counted at the
machine's full hourly price: a pull delays the job as much as that much running would. Both are spread over the
job's max runtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from krater.providers import pricing
from krater.providers.money import microusd_to_usd, usd_to_microusd
from krater.providers.types import Offer, OfferQuery, RentalType

#: Bids are sent with this many decimal places (Vast takes dollars per hour as a JSON number).
BID_QUANTUM = Decimal("0.0001")


@dataclass(frozen=True)
class Choice:
    offer: Offer
    rental_type: RentalType
    bid: Decimal | None  # dollars per hour, for an interruptible rental
    gpu_microusd: int
    #: The disk, and a fixed charge like a public IP's: what bills from the create to the end.
    disk_microusd: int

    @property
    def full_microusd(self) -> int:
        return self.gpu_microusd + self.disk_microusd


#: Bytes in a GB as Vast bills data (decimal).
BYTES_PER_GB = 1_000_000_000
#: A host's download speed when its offer doesn't say, Mbps.
DEFAULT_DOWN_MBPS = 100.0


def pull_hours(image_bytes: int, down_mbps: float | None) -> Decimal:
    """How long a host takes to download an image of `image_bytes`, in hours."""
    if image_bytes <= 0:
        return Decimal(0)
    mbps = down_mbps if down_mbps and down_mbps > 0 else DEFAULT_DOWN_MBPS
    return Decimal(image_bytes * 8) / Decimal(str(mbps * 1_000_000)) / 3600


def bytes_cost_microusd(n_bytes: int, microusd_per_gb: int | None) -> int:
    """What `n_bytes` cost at a per-GB price, rounded up."""
    if n_bytes <= 0 or not microusd_per_gb:
        return 0
    return -(-n_bytes * microusd_per_gb // BYTES_PER_GB)


@dataclass(frozen=True)
class Transfer:
    """The data a job is expected to move and its image's size, for ranking hosts by what they would cost there.
    With neither, hosts rank by the hourly cost alone, with transfer prices only breaking ties."""

    in_gb: int = 0
    out_gb: int = 0
    runtime_hours: Decimal = Decimal(1)
    image_bytes: int = 0
    # The project inputs the job copies in (`compute_inputs`): data in, and time before the command starts.
    inputs_bytes: int = 0

    def image_microusd(self, offer: Offer) -> int:
        return bytes_cost_microusd(self.image_bytes, offer.transfer_in_microusd_per_gb)

    def cost_microusd(self, offer: Offer) -> int:
        """The member's data estimate and one image pull at `offer`'s prices."""
        return (
            self.in_gb * offer.transfer_in_microusd_per_gb
            + self.out_gb * offer.transfer_out_microusd_per_gb
            + self.image_microusd(offer)
            + bytes_cost_microusd(self.inputs_bytes, offer.transfer_in_microusd_per_gb)
        )

    def pull_hours(self, offer: Offer) -> Decimal:
        return pull_hours(self.image_bytes + self.inputs_bytes, offer.inet_down_mbps)

    def hourly_microusd(self, choice: Choice) -> int:
        """The data cost and the pull's time at `choice`'s host, spread over the runtime."""
        extra = Decimal(self.cost_microusd(choice.offer)) + self.pull_hours(choice.offer) * choice.full_microusd
        return int(extra / max(self.runtime_hours, Decimal("0.01")))


NO_TRANSFER = Transfer()


def within_transfer_cap(offer: Offer, cap_microusd_per_gb: int | None) -> bool:
    """Whether `offer`'s prices for data in and out are both at or under the cap (`None`: no cap)."""
    if cap_microusd_per_gb is None:
        return True
    return (
        offer.transfer_in_microusd_per_gb <= cap_microusd_per_gb
        and offer.transfer_out_microusd_per_gb <= cap_microusd_per_gb
    )


def shape_query(
    *,
    rental_type: RentalType,
    gpu_names: tuple[str, ...],
    min_gpu_ram_gb: float | None,
    num_gpus: int,
    disk_gb: int,
    box: bool,
    reliability_floor: float,
    transfer_cap_microusd_per_gb: int | None,
    limit: int,
    max_price_microusd: int | None = None,
    order_by_price: bool = False,
    min_cuda_major: int | None = None,
    multiplier_bp: int = pricing.ONE_BP,
    min_cpu_cores: int | None = None,
    min_memory_gb: int | None = None,
    image_key: str | None = None,
    must_verify: bool = False,
) -> OfferQuery:
    """The search for a job's shape: what the scheduler rents from, and what a live price check asks Vast for, so the
    two can't drift. A box needs a direct port for SSH.

    `max_price_microusd` and `transfer_cap_microusd_per_gb` are what the budget pays; the provider filters on its own
    prices, so they are sent divided back by the provider's multiplier (rounded up, so the filter never drops an offer
    that is within them once multiplied). The offers that come back are multiplied and checked again."""
    if max_price_microusd is not None:
        max_price_microusd = pricing.list_ceiling(max_price_microusd, multiplier_bp)
    if transfer_cap_microusd_per_gb is not None:
        transfer_cap_microusd_per_gb = pricing.list_ceiling(transfer_cap_microusd_per_gb, multiplier_bp)
    return OfferQuery(
        rental_type=rental_type,
        gpu_names=gpu_names,
        min_gpu_ram_gb=min_gpu_ram_gb,
        num_gpus=num_gpus,
        disk_gb=disk_gb,
        min_reliability=reliability_floor,
        min_direct_ports=1 if box else 0,
        limit=limit,
        max_price_microusd=max_price_microusd,
        max_transfer_microusd_per_gb=transfer_cap_microusd_per_gb,
        order_by_price=order_by_price,
        # Only hosts whose driver supports the image's CUDA major version (`krater.services.image_checks`); a
        # CPU-only machine has no driver to ask.
        min_cuda=float(min_cuda_major) if min_cuda_major and num_gpus > 0 else None,
        min_cpu_cores=min_cpu_cores,
        min_memory_gb=min_memory_gb,
        image_key=image_key,
        must_verify=must_verify,
    )


def bid_for(offer: Offer, *, margin_percent: int | None, max_gpu: Decimal) -> Decimal | None:
    """The offer's minimum bid plus the margin, rounded up to `BID_QUANTUM`, and never above `max_gpu`. `None` when
    even the minimum bid is over `max_gpu`. `margin_percent=None` where the provider sets the price: exactly that."""
    if offer.interruptible_price is None:
        return None
    if margin_percent is None:
        return offer.interruptible_price if offer.interruptible_price <= max_gpu else None
    bid = (offer.interruptible_price * (100 + margin_percent) / 100).quantize(BID_QUANTUM, rounding=ROUND_CEILING)
    if bid > max_gpu:
        bid = max_gpu.quantize(BID_QUANTUM, rounding=ROUND_FLOOR)
    if bid < offer.interruptible_price:
        return None
    return bid


def price(
    offer: Offer,
    *,
    rental_type: RentalType,
    disk_gb: int,
    margin_percent: int | None,
    max_microusd: int,
    transfer_cap_microusd_per_gb: int | None = None,
) -> Choice | None:
    """What renting `offer` would cost per hour, or `None` if it can't be rented within `max_microusd`, or its
    data transfer prices are over the cap. The cap is checked here as well as in the search: an offer Vast's filter
    let through is never rented."""
    if not within_transfer_cap(offer, transfer_cap_microusd_per_gb):
        return None
    disk_microusd = usd_to_microusd(offer.disk_hourly(disk_gb) + offer.fixed_hourly)
    if rental_type == "bid":
        max_gpu = microusd_to_usd(max_microusd - disk_microusd)
        bid = bid_for(offer, margin_percent=margin_percent, max_gpu=max_gpu)
        if bid is None:
            return None
        gpu_microusd = usd_to_microusd(bid)
    else:
        bid = None
        gpu_microusd = usd_to_microusd(offer.on_demand_price)
    choice = Choice(offer, rental_type, bid, gpu_microusd, disk_microusd)
    return choice if choice.full_microusd <= max_microusd else None


def _perf_per_dollar(choice: Choice, transfer: Transfer) -> float:
    # The provider's performance score divided by what Krater would actually pay, the expected transfer included.
    offer = choice.offer
    paid = choice.full_microusd + transfer.hourly_microusd(choice)
    if not offer.perf or paid <= 0:
        return 0.0
    return offer.perf / paid


#: What an interruption costs a job, in hours of its machine: the work since its last checkpoint, and the next machine's
#: start. A rough figure, to weigh a cheaper machine against one that lasts.
INTERRUPTION_HOURS = Decimal("0.5")


def _interruptions_microusd(choice: Choice) -> int:
    """What this machine's interruptions cost an hour of the job, on average."""
    rate = choice.offer.interruption_rate
    if choice.rental_type != "bid" or not rate:
        return 0
    return int(choice.full_microusd * Decimal(str(rate)) * INTERRUPTION_HOURS)


def _transfer_tiebreak(offer: Offer) -> int:
    return offer.transfer_in_microusd_per_gb + offer.transfer_out_microusd_per_gb


def choose(
    offers: list[Offer],
    *,
    rental_type: RentalType,
    disk_gb: int,
    margin_percent: int | None,
    limit_microusd: int,
    max_microusd: int,
    several_models: bool,
    exclude: set[str] = frozenset(),  # type: ignore[assignment]
    transfer_cap_microusd_per_gb: int | None = None,
    transfer: Transfer = NO_TRANSFER,
) -> Choice | None:
    """The offer to rent: every offer whose full hourly cost is at or under `limit_microusd` (and so under the max)
    and whose transfer prices are under the cap, then the cheapest with the expected transfer and
    interruptions counted, or, when the job allows several GPU models, the best performance per dollar."""
    candidates = []
    for offer in offers:
        if offer.id in exclude:
            continue
        choice = price(
            offer,
            rental_type=rental_type,
            disk_gb=disk_gb,
            margin_percent=margin_percent,
            max_microusd=min(max_microusd, limit_microusd),
            transfer_cap_microusd_per_gb=transfer_cap_microusd_per_gb,
        )
        if choice is not None:
            candidates.append(choice)
    if not candidates:
        return None
    if several_models:
        return max(
            candidates,
            key=lambda c: (_perf_per_dollar(c, transfer), -c.full_microusd, -_transfer_tiebreak(c.offer)),
        )
    return min(
        candidates,
        key=lambda c: (
            c.full_microusd + transfer.hourly_microusd(c) + _interruptions_microusd(c),
            transfer.pull_hours(c.offer),
            _transfer_tiebreak(c.offer),
            c.offer.id,
        ),
    )


def cheapest(
    offers: list[Offer],
    *,
    rental_type: RentalType,
    disk_gb: int,
    margin_percent: int | None,
    transfer_cap_microusd_per_gb: int | None = None,
) -> int | None:
    """The lowest full hourly cost Krater would pay among `offers` (bid margin included, hosts over the transfer
    cap left out), for telling a waiting member where prices are."""
    costs = [
        c.full_microusd
        for o in offers
        if (
            c := price(
                o,
                rental_type=rental_type,
                disk_gb=disk_gb,
                margin_percent=margin_percent,
                max_microusd=10**12,
                transfer_cap_microusd_per_gb=transfer_cap_microusd_per_gb,
            )
        )
    ]
    return min(costs) if costs else None
