"""The shapes every compute provider's calls take and return.

Krater Compute (the scheduler, offer ranking, live prices, reconciliation) reads only these fields. A provider's
package parses its own wire format and fills them in; it may subclass a shape to keep fields of its own (Vast's
`dph_total`, `actual_status` ...), which only that package reads.

Money: prices are `Decimal` dollars (per hour for machines, per GB-month for disk), and per-GB transfer prices are
integer micro-dollars (`krater.providers.money`).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from krater.providers.phase import Phase

#: "bid" is an interruptible rental (the provider can take the machine back), "ondemand" one at a fixed price.
RentalType = Literal["bid", "ondemand"]

#: Hours in the month that per-GB-month storage prices assume (Vast's own UI divides by 730; so does Azure's).
HOURS_PER_MONTH = Decimal(730)

#: The most rows a search asks for, and what Vast returns at most whatever `limit` asks (measured 2026-10-11). A
#: search that returns this many may have left offers out.
SEARCH_RESULT_CAP = 512


@dataclass(frozen=True, kw_only=True)
class Offer:
    """One rentable machine from a search.

    `on_demand_price` is the machine's GPU price per hour at a fixed price. `interruptible_price` is the lowest an
    interruptible rental costs: the minimum bid where Krater bids, the provider's own price where it sets one, `None`
    when the offer has no interruptible rental. Disk is priced separately, per GB-month.
    """

    id: str
    #: The physical host, when the provider names one. Krater bans a host that failed a job only when the
    #: provider's `machine_is_host` says this is one machine (Vast), not a size in a region.
    machine_id: str | None
    gpu_name: str
    num_gpus: int
    gpu_ram_mb: int | None
    on_demand_price: Decimal
    interruptible_price: Decimal | None
    disk_price_gb_month: Decimal
    #: Data into the machine (image pulls, datasets, checkpoint restores), micro-dollars per GB.
    transfer_in_microusd_per_gb: int
    #: Data out of the machine (checkpoints, outputs), micro-dollars per GB.
    transfer_out_microusd_per_gb: int
    reliability: float | None
    #: A performance score in the provider's own unit, for ranking offers of several GPU models by performance per
    #: dollar. Only offers from one provider are ever compared. `None` when the provider doesn't say.
    perf: float | None
    #: The host's measured network speeds, Mbps.
    inet_down_mbps: float | None = None
    inet_up_mbps: float | None = None
    location: str | None = None
    #: Dollars per hour billed whatever the machine does (a public IP address), on top of GPU and disk.
    fixed_hourly: Decimal = Decimal(0)
    #: The machine's CPU cores and memory (GB), when the provider says. A CPU-only offer has `num_gpus = 0` and
    #: `gpu_name` `krater.providers.gpus.CPU`.
    cpu_cores: int | None = None
    memory_gb: float | None = None
    #: How often the provider takes such an interruptible machine back, as a share of them per hour, when it says.
    #: Krater adds what its own rentals saw (`krater.compute.interruptions`) and prefers machines that last.
    interruption_rate: float | None = None

    def gpu_price(self, rental_type: RentalType) -> Decimal:
        """The GPU's own hourly price: the interruptible price for an interruptible rental, the on-demand price on
        demand."""
        if rental_type == "bid":
            return self.interruptible_price if self.interruptible_price is not None else self.on_demand_price
        return self.on_demand_price

    def disk_hourly(self, disk_gb: int | Decimal) -> Decimal:
        return self.disk_price_gb_month * Decimal(disk_gb) / HOURS_PER_MONTH

    def full_hourly(self, rental_type: RentalType, disk_gb: int | Decimal, *, bid: Decimal | None = None) -> Decimal:
        """GPU plus disk (plus any fixed hourly charge) per hour, comparable across offers and rental types.
        Bandwidth is per GB used, so it's left out here. `bid` replaces the interruptible price."""
        gpu = bid if (rental_type == "bid" and bid is not None) else self.gpu_price(rental_type)
        return gpu + self.disk_hourly(disk_gb) + self.fixed_hourly


#: `Instance.status` of a machine that hasn't begun on its job yet: a partner's agent hasn't reported it.
NOT_TAKEN_UP = "assigned"


@dataclass(frozen=True, kw_only=True)
class Instance:
    """One of the account's machines, as the provider reports it now."""

    id: str
    label: str | None
    phase: Phase
    #: Still running, but no longer meant to (a stop is under way).
    stopping: bool
    #: The provider's own word for the machine's state, for display and `last_provider_status`.
    status: str | None
    status_msg: str | None
    machine_id: str | None
    ssh_host: str | None
    ssh_port: int | None
    public_ipaddr: str | None
    ports: dict[str, Any] = field(default_factory=dict)
    #: When the machine last started running, if the provider says.
    started_at: datetime | None = None
    #: The provider's current hourly price when it moves while the machine runs (a spot price); else `None`.
    current_hourly: Decimal | None = None
    #: For an interruptible machine, the lowest price that would keep it running now (Vast's `min_bid`), if the
    #: provider says. Recorded on a "paused" event as evidence of an outbid.
    going_price: Decimal | None = None
    #: When the provider takes the machine back, if it says ahead (a partner's window closing). The scheduler saves a
    #: running job's checkpoints in time, then ends the machine and queues the job again.
    ends_at: datetime | None = None
    #: With `Phase.GONE`: the provider accepted the create and then had no machine of this kind to give. The offer is
    #: left out for a while, as when it refuses at once (`ProviderRequestFailedError.unavailable`).
    no_capacity: bool = False
    #: The machine is up and says it's downloading the job's image. It then has `ProviderInfo.fetch_limit` to run it.
    fetching: bool = False
    #: Over, because the job's image failed the machine's check of its signature or its checksum. Nothing of it ran.
    unverified: bool = False

    @property
    def is_running(self) -> bool:
        return self.phase is Phase.RUNNING
    #: It counts as gone only because it stopped reporting. The other machines of a cluster may still hear it.
    silent: bool = False
    #: The machine is wanted back now: its job saves at once, and `ends_at` is when it must be gone.
    leave: bool = False

    def status_detail(self) -> dict[str, Any]:
        """What the provider said about the machine's state, kept on a "paused" event. A provider with more to say
        (Vast's four status fields) overrides this."""
        return {"status": self.status, "status_msg": self.status_msg}


@dataclass(frozen=True, kw_only=True)
class ClusterMachine:
    """A machine that a cluster job could have, with what is on it now (`ComputeProvider.cluster_machines`)."""

    offer: Offer
    #: Machines of one site reach each other over the site's own network. A cluster is in one site.
    site: str
    #: The labels of the rentals on it.
    labels: tuple[str, ...]
    #: Something that was ended is still stopping there.
    clearing: bool
    #: The clusters whose checkpoint copies are on it, by id.
    clusters: frozenset[str] = frozenset()
    #: The SIF files on its disk, by their sha256.
    images: frozenset[str] = frozenset()
    #: Another Krater uses it, and gives it back when this one asks (`ClusterProvider.recall`).
    lent: bool = False

    @property
    def free(self) -> bool:
        return not self.labels and not self.clearing


@dataclass(frozen=True)
class NoRoom:
    """How many machines would take a job now but for their disk."""

    #: With less free disk than the job needs.
    full: int = 0
    #: They say that they take no new jobs for now.
    closed: int = 0

    def words(self, disk_gb: int) -> str:
        """For the job's team, to add to why it waits. Blank when there are none."""
        said = ""
        if self.full:
            said += f" {self.full} more {_are(self.full)} online but {_have(self.full)} too little free disk"
            said += f" ({disk_gb} GB needed)."
        if self.closed:
            said += f" {self.closed} more {_are(self.closed)} online but {_take(self.closed)} no new jobs right now."
        return said


def _are(n: int) -> str:
    return "is" if n == 1 else "are"


def _have(n: int) -> str:
    return "has" if n == 1 else "have"


def _take(n: int) -> str:
    return "takes" if n == 1 else "take"


#: Neutral kinds of charge item.
ChargeKind = Literal["gpu", "disk", "transfer_in", "transfer_out", "other"]


@dataclass(frozen=True)
class ChargeItem:
    #: The provider's own name for the item (Vast's `gpu`, `disk`, `bwd`, `bwu`), kept as is on the instance row.
    type: str
    amount: Decimal  # dollars
    #: What the item is for, in Krater's words.
    kind: ChargeKind = "other"


@dataclass(frozen=True, kw_only=True)
class Charge:
    """What the provider billed one machine over a span. Reconcile on a machine's cumulative total."""

    #: The provider's id of the machine billed, or `None` for a charge that isn't a machine's.
    instance_id: str | None
    label: str | None
    amount: Decimal
    items: tuple[ChargeItem, ...]
    start: datetime | None
    end: datetime | None


@dataclass(frozen=True)
class SearchQuota:
    """A provider's quota of search rows (Vast: 20,000 a day for the account, reset at 00:00 UTC), from its answer to
    a search. Once `remaining` reaches 0, every search fails until `reset_at`, so Krater can't find offers and rents
    nothing."""

    limit: int
    remaining: int
    reset_at: datetime

    def exhausted(self, now: datetime) -> bool:
        return self.remaining <= 0 and now < self.reset_at

    def fraction_left(self, now: datetime) -> float:
        """What's left of the quota, 1.0 once the reset has passed."""
        if now >= self.reset_at or self.limit <= 0:
            return 1.0
        return max(self.remaining, 0) / self.limit


@dataclass(frozen=True)
class OfferQuery:
    """A search for offers. Each provider turns it into its own search (`krater.vast.types.query_body`), sorted by
    full hourly cost ascending. `krater.compute.offers.shape_query` is the one place that builds it."""

    rental_type: RentalType = "bid"
    gpu_names: tuple[str, ...] = ()
    min_gpu_ram_gb: float | None = None
    num_gpus: int = 1
    disk_gb: int = 16
    min_reliability: float = 0.95
    #: The CUDA version the host's driver must support (from the job's `min_cuda_major`). Vast filters on its
    #: hosts' `cuda_max_good`; a cloud whose driver comes from the image Krater picks meets it when that image does.
    min_cuda: float | None = None
    min_direct_ports: int = 0
    machine_id: str | None = None
    verified: bool = True
    limit: int = SEARCH_RESULT_CAP
    #: Only offers that could cost this much or less an hour, in micro-dollars: the interruptible price at or under
    #: it for a bid (the GPU alone, so a necessary condition), GPU plus this query's disk on demand. A waiting job's
    #: search then returns no rows at all, and rows are what a search quota counts.
    max_price_microusd: int | None = None
    #: Only hosts charging at most this per GB of data into and out of the machine, in micro-dollars per GB.
    max_transfer_microusd_per_gb: int | None = None
    #: Sort by the price this rental type pays rather than the full hourly cost, so the first few rows are the
    #: cheapest: a live price check asks for only a few (`krater.services.live_prices`).
    order_by_price: bool = False
    #: At least this many CPU cores and GB of memory (`ComputeJob.cpu_cores`, `memory_gb`). `num_gpus = 0` asks for
    #: CPU-only machines, which only a provider with `ProviderInfo.cpu_only` has.
    min_cpu_cores: int | None = None
    min_memory_gb: int | None = None
    #: The key that the job's SIF is signed with (`krater.signing_keys.key_id`), for a provider that runs SIF files. A
    #: machine that checks signatures takes only SIFs of a key it trusts, and with `must_verify` no other machine does.
    image_key: str | None = None
    must_verify: bool = False
    #: The job's project and its image's file, for a provider whose machines keep files between jobs and share
    #: their disk between them (`ProviderInfo.clusters`): what a job needs there depends on what is there. Set
    #: for no other provider, whose searches jobs share. `None`: not known, so the most is counted.
    project_id: str | None = None
    sif_sha256: str | None = None
    sif_bytes: int | None = None

    def cache_key(self) -> str:
        """A stable string for this exact search, for pacing and for sharing one search's answer within a pass.
        Two queries have the same key exactly when every field is the same."""
        return json.dumps(asdict(self), sort_keys=True, default=str)
