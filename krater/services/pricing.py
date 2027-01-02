"""Vast GPU pricing: refresh from the public Vast catalog (`krater.pricing.catalog`), aggregate per accelerator, and
serve `/pricing` plus the proposal-form budget estimator. See `docs/dev/pricing.md` for where the numbers come from
(SkyPilot's public catalog CSV on GitHub), how aggregation works, and the refresh/failure
story. Framework-free like every other service: no FastAPI here.

The estimator prefers Krater's own Vast price history (`krater.services.price_history`, sampled by the worker while
it has a Vast key) once a GPU has at least a day of samples in the last week: the median of the samples' medians, a
typical price rather than the catalog's cheapest offer. Otherwise it uses the catalog.
"""

from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import GpuPrice, GpuPriceSample
from krater.pricing.catalog import FakeCatalog, GpuOffer, LiveCatalog
from krater.services import compute_settings, provider_settings
from krater.services.errors import ValidationFailed

#: `estimate_cost`'s `basis` values: which of a `GpuPrice` row's rates to price the estimate at.
BASIS_ON_DEMAND = "on_demand"
BASIS_SPOT = "spot"
VALID_BASES = (BASIS_ON_DEMAND, BASIS_SPOT)

#: Where an estimate's rate came from (`BudgetEstimate.rate_source`).
SOURCE_CATALOG = "catalog"
SOURCE_SAMPLES = "krater_samples"
# The team typed its own hourly price (a card Krater has no price for, or a price they expect to get).
SOURCE_MEMBER = "member"
# A CPU-only machine at the admins' price per core-hour (`/admin/compute`, `cpu_core_hour_microusd`).
SOURCE_CPU_PRICE = "krater_cpu_price"
# Partner compute's one price for an hour of a machine, whatever its GPUs (`provider_settings.machine_rate`).
SOURCE_MACHINE_PRICE = "krater_machine_price"
#: `BudgetEstimate.provider` of an estimate for partner compute.
PARTNER = "partner"
#: The most machines at once that an estimate for partner compute can ask for.
MAX_MACHINES = provider_settings.CLUSTER_MOST
PARTNER_HAS_NO_CPU_ONLY = "Partner compute has no CPU-only machines: choose a GPU, or a rented machine."
#: `BudgetEstimate.accelerator_name` for a CPU-only machine (`cpu_cores` set), priced per core-hour.
CPU_ONLY_NAME = "CPU only"
#: The most cores a CPU-only estimate can ask for, per instance: Vast's biggest hosts list 512.
MAX_CPU_CORES = 512
#: The most RAM one CPU-only instance can ask for, in GB.
MAX_CPU_MEMORY_GB = 2048
#: The most instances a CPU-only estimate can ask for: OSPool jobs often run thousands at once.
MAX_CPU_INSTANCES = 100_000
#: Krater's samples are used once a GPU has at least `SAMPLE_MIN_SPAN` of them within `SAMPLE_WINDOW`.
SAMPLE_WINDOW = timedelta(days=7)
SAMPLE_MIN_SPAN = timedelta(days=1)
#: Vast names variants the catalog lumps together (A100 SXM4 and A100 PCIE are both the catalog's A100). Never "Ti":
#: an RTX 5070 Ti is a different GPU from an RTX 5070.
_VARIANT_SUFFIXES = ("sxm", "sxm4", "sxm5", "pcie", "nvl")

#: Sort keys accepted by `list_prices`' `sort` argument (also what `/pricing`'s `?sort=` reads).
_SORT_COLUMNS: dict[str, tuple] = {
    "name": (GpuPrice.accelerator_name, GpuPrice.accelerator_count),
    "price": (GpuPrice.on_demand_median_cents, GpuPrice.accelerator_name),
    "price_desc": (sa.desc(GpuPrice.on_demand_median_cents), GpuPrice.accelerator_name),
    "vram": (sa.desc(sa.func.coalesce(GpuPrice.vram_gib, -1)), GpuPrice.accelerator_name),
    "count": (GpuPrice.accelerator_count, GpuPrice.accelerator_name),
    "offers": (sa.desc(GpuPrice.offer_count), GpuPrice.accelerator_name),
}
DEFAULT_SORT = "name"


def _cents(dollars: float) -> int:
    return round(dollars * 100)


@dataclass(frozen=True)
class _Aggregate:
    accelerator_name: str
    accelerator_count: int
    vram_gib: float | None
    vcpus_typical: float | None
    memory_gib_typical: float | None
    on_demand_min_cents: int
    on_demand_median_cents: int
    spot_min_cents: int | None
    offer_count: int


def aggregate_offers(offers: list[GpuOffer]) -> list[_Aggregate]:
    """Group `offers` by `(accelerator_name, accelerator_count)` and reduce each group to one row.

    See `docs/dev/pricing.md` for why: median (not mean) for "typical" specs, min *and* median for
    on-demand price, min-of-positive-only for spot (a `0.0` spot price in the source means "not
    quoted", not a real free offer). An offer with a non-positive on-demand price is dropped outright
    -- not a usable quote either way.
    """
    groups: dict[tuple[str, int], list[GpuOffer]] = {}
    for offer in offers:
        if offer.price_dollars <= 0:
            continue
        groups.setdefault((offer.accelerator_name, offer.accelerator_count), []).append(offer)

    aggregates: list[_Aggregate] = []
    for (name, count), rows in groups.items():
        prices = [row.price_dollars for row in rows]
        spot_prices = [row.spot_price_dollars for row in rows if row.spot_price_dollars > 0]
        vcpus = [row.vcpus for row in rows if row.vcpus is not None]
        memory = [row.memory_gib for row in rows if row.memory_gib is not None]
        vram = [row.device_memory_gib for row in rows if row.device_memory_gib is not None]
        aggregates.append(
            _Aggregate(
                accelerator_name=name,
                accelerator_count=count,
                vram_gib=round(statistics.median(vram), 1) if vram else None,
                vcpus_typical=statistics.median(vcpus) if vcpus else None,
                memory_gib_typical=round(statistics.median(memory), 1) if memory else None,
                on_demand_min_cents=_cents(min(prices)),
                on_demand_median_cents=_cents(statistics.median(prices)),
                spot_min_cents=_cents(min(spot_prices)) if spot_prices else None,
                offer_count=len(rows),
            )
        )
    return aggregates


def refresh_prices(session: Session, client: LiveCatalog | FakeCatalog) -> int:
    """Fetch the current catalog, aggregate it, and atomically replace every `GpuPrice` row. Returns
    the number of `(accelerator, count)` groups written.

    **Fails soft**: `client.list_gpu_prices()` (and `aggregate_offers`) run to completion *before* any
    database write, so a `CatalogError` from a bad fetch/parse propagates straight to the caller
    without touching existing rows -- the periodic task and CLI both leave last refresh's prices (and
    their `refreshed_at`) in place on failure. The delete + inserts below happen in the caller's own
    transaction (this only flushes; the caller commits), so a crash mid-write rolls back to the old
    rows too, never a half-replaced table.
    """
    offers = client.list_gpu_prices()
    aggregates = aggregate_offers(offers)
    refreshed_at = datetime.now(UTC)

    session.execute(sa.delete(GpuPrice))
    for agg in aggregates:
        session.add(
            GpuPrice(
                accelerator_name=agg.accelerator_name,
                accelerator_count=agg.accelerator_count,
                vram_gib=agg.vram_gib,
                vcpus_typical=agg.vcpus_typical,
                memory_gib_typical=agg.memory_gib_typical,
                on_demand_min_cents=agg.on_demand_min_cents,
                on_demand_median_cents=agg.on_demand_median_cents,
                spot_min_cents=agg.spot_min_cents,
                offer_count=agg.offer_count,
                refreshed_at=refreshed_at,
            )
        )
    session.flush()
    return len(aggregates)


# --------------------------------------------------------------------------------------------------
# Read helpers
# --------------------------------------------------------------------------------------------------


def list_prices(session: Session, *, sort: str = DEFAULT_SORT, accelerator_name: str | None = None) -> list[GpuPrice]:
    """Every `GpuPrice` row, sorted by `sort` (falls back to `DEFAULT_SORT` for an unknown value --
    `/pricing`'s `?sort=` is user-controlled query-string input, not meant to ever 422)."""
    stmt = sa.select(GpuPrice)
    if accelerator_name:
        stmt = stmt.where(GpuPrice.accelerator_name == accelerator_name)
    stmt = stmt.order_by(*_SORT_COLUMNS.get(sort, _SORT_COLUMNS[DEFAULT_SORT]))
    return list(session.scalars(stmt))


def list_accelerator_names(session: Session) -> list[str]:
    """Every distinct accelerator name currently priced, alphabetically -- for `/pricing`'s filter and
    the estimator's GPU dropdown."""
    return list(session.scalars(sa.select(GpuPrice.accelerator_name).distinct().order_by(GpuPrice.accelerator_name)))


def get_price(session: Session, *, accelerator_name: str, accelerator_count: int) -> GpuPrice | None:
    return session.scalar(
        sa.select(GpuPrice).where(
            GpuPrice.accelerator_name == accelerator_name, GpuPrice.accelerator_count == accelerator_count
        )
    )


def last_refreshed_at(session: Session) -> datetime | None:
    """When the current price set was refreshed, or `None` before the first refresh has ever run."""
    return session.scalar(sa.select(sa.func.max(GpuPrice.refreshed_at)))


def gpu_key(accelerator_name: str, accelerator_count: int) -> str:
    """The `"<name>:<count>"` value used in `<select>` options and posted form fields -- see
    `parse_gpu_key`."""
    return f"{accelerator_name}:{accelerator_count}"


def parse_gpu_key(key: str) -> tuple[str, int] | None:
    """Parse a `gpu_key`-shaped string back into `(accelerator_name, accelerator_count)`, or `None` if
    it isn't one (never raises -- callers turn `None` into a field error with their own wording)."""
    name, _, count_raw = key.rpartition(":")
    if not name or not (count_raw.isascii() and count_raw.isdigit() and len(count_raw) < 6):
        return None
    return name, int(count_raw)


# --------------------------------------------------------------------------------------------------
# Budget estimator
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BudgetEstimate:
    """The result of `estimate_cost`: what the proposal form's estimator shows, and what gets stored
    verbatim (via `as_dict`) on `ProjectRevision.budget_estimate` when the submitter uses it. Every
    field here was computed by the server from its own current `GpuPrice` row -- never trust a
    client-sent rate or total (see `docs/dev/pricing.md`)."""

    accelerator_name: str
    accelerator_count: int
    hours: float
    basis: str
    margin_percent: int
    rate_cents: int
    subtotal_cents: int
    margin_cents: int
    total_cents: int
    refreshed_at: datetime
    # `SOURCE_CATALOG` or `SOURCE_SAMPLES`. Estimates stored before this field read as the catalog.
    rate_source: str = SOURCE_CATALOG
    # Interruptible was asked for but Krater has no interruptible price for this GPU yet, so `basis` is on demand.
    spot_unavailable: bool = False
    # With `SOURCE_MEMBER`: what Krater's own prices say per GPU-hour, for reviewers to compare; `None` if it has none.
    market_rate_cents: int | None = None
    # The price per GPU-hour in micro-dollars when cents can't hold it: the team's own, exactly as typed (bids are
    # often a fraction of a cent, $0.0587/h), or one GPU's share of a catalog machine price ($5.65 for two H200s is
    # $2.825). `rate_cents` is that rounded, for display; the totals use this. `None` for Krater's whole-cent rates.
    rate_microusd: int | None = None
    # CPU only: `cpu_instances` instances (machines or jobs running at once) of `cpu_cores` cores and `cpu_memory_gb`
    # GB of RAM each. `accelerator_name` is `CPU_ONLY_NAME`, `accelerator_count` 1, and the rate is every instance's
    # together: cores x instances x Krater's price per core-hour, or the team's price per instance-hour x instances.
    # RAM isn't priced. `None` for GPUs; an estimate from before instances and RAM were asked has one instance and no
    # RAM.
    cpu_cores: int | None = None
    cpu_memory_gb: float | None = None
    cpu_instances: int | None = None
    # Partner compute (`PARTNER`; `None`: a rented machine): `machines` machines at once, for one job over all of them
    # or for several jobs, with `accelerator_count` GPUs each. The rate is one machine's, whatever its GPUs.
    provider: str | None = None
    machines: int | None = None
    # The team typed the card's name, as Krater's price list doesn't have it. Kept for partner compute only: elsewhere
    # the team's own price says so.
    other_gpu: bool = False

    def as_dict(self) -> dict:
        data = {
            "rate_source": self.rate_source,
            "spot_unavailable": self.spot_unavailable,
            "market_rate_cents": self.market_rate_cents,
            "rate_microusd": self.rate_microusd,
            "accelerator_name": self.accelerator_name,
            "accelerator_count": self.accelerator_count,
            "hours": self.hours,
            "basis": self.basis,
            "margin_percent": self.margin_percent,
            "rate_cents": self.rate_cents,
            "subtotal_cents": self.subtotal_cents,
            "margin_cents": self.margin_cents,
            "total_cents": self.total_cents,
            "refreshed_at": self.refreshed_at.isoformat(),
        }
        if self.cpu_cores is not None:
            data["cpu_cores"] = self.cpu_cores
            data["instances"] = self.cpu_instances or 1
            if self.cpu_memory_gb is not None:
                data["memory_gb"] = self.cpu_memory_gb
        if self.provider is not None:
            data |= {"provider": self.provider, "machines": self.machines or 1, "other_gpu": self.other_gpu}
        return data


def cpu_shape_text(cores, memory_gb=None, instances=None) -> str:
    """A CPU-only ask in words: `"4 cores, 8 GB RAM"`, or `"100 instances of 4 cores, 8 GB RAM each"`. A stored
    estimate from before RAM and instances were asked has no RAM and one instance."""
    shape = f"{cores} core{'' if cores == 1 else 's'}"
    if memory_gb:
        shape += f", {float(memory_gb):g} GB RAM"
    instances = int(instances or 1)
    if instances == 1:
        return shape
    return f"{instances:,} instances of {shape} each"


def machines_text(machines, count, name) -> str:
    """Whole machines in words: `"1 machine with 2× RTX 3090"`, `"8 machines with 2× RTX 3090 each"`."""
    gpus = f"{count or 1}× {name or '?'}"
    machines = int(machines or 1)
    return f"1 machine with {gpus}" if machines == 1 else f"{machines:,} machines with {gpus} each"


def _normalized(name: str) -> str:
    return re.sub(r"[\s_-]", "", name.lower())


def sample_name_matches(catalog_name: str, sample_name: str) -> bool:
    """Whether Vast's `sample_name` is the catalog's `catalog_name` (spacing aside, or one of its variants)."""
    catalog, sample = _normalized(catalog_name), _normalized(sample_name)
    return sample == catalog or (sample.startswith(catalog) and sample[len(catalog) :] in _VARIANT_SUFFIXES)


def sampled_rate_cents(
    session: Session, *, accelerator_name: str, basis: str, now: datetime
) -> tuple[int, datetime] | None:
    """A typical full hourly price for one `accelerator_name` (32 GB disk included) from Krater's samples of the last
    `SAMPLE_WINDOW`, and when the newest was taken; `None` without `SAMPLE_MIN_SPAN` of samples."""
    since = now - SAMPLE_WINDOW
    names = [
        name
        for name in session.scalars(
            sa.select(GpuPriceSample.gpu_name).where(GpuPriceSample.sampled_at >= since).distinct()
        )
        if sample_name_matches(accelerator_name, name)
    ]
    if not names:
        return None
    rows = session.execute(
        sa.select(GpuPriceSample.median_microusd, GpuPriceSample.sampled_at).where(
            GpuPriceSample.gpu_name.in_(names),
            GpuPriceSample.rental_type == ("bid" if basis == BASIS_SPOT else "ondemand"),
            GpuPriceSample.num_gpus == 1,
            GpuPriceSample.sampled_at >= since,
            GpuPriceSample.median_microusd.is_not(None),
        )
    ).all()
    if not rows:
        return None
    times = [sampled_at for _, sampled_at in rows]
    if max(times) - min(times) < SAMPLE_MIN_SPAN:
        return None
    median_microusd = statistics.median(median for median, _ in rows)
    return math.ceil(median_microusd / 10_000), max(times)


@dataclass(frozen=True)
class _MarketRate:
    # Per GPU-hour, in micro-dollars: a catalog row for several GPUs prices the whole machine, and its share per GPU
    # needn't be a whole number of cents ($5.65 for two H200s is $2.825 each).
    rate_microusd: int
    refreshed_at: datetime
    source: str
    basis: str
    spot_unavailable: bool

    @property
    def rate_cents(self) -> int:
        return round(self.rate_microusd / 10_000)


def _market_rate(
    session: Session, *, accelerator_name: str, accelerator_count: int, basis: str, now: datetime
) -> _MarketRate | None:
    """Krater's price per GPU-hour: its own Vast samples, else the catalog. Interruptible falls back to on demand
    (`spot_unavailable`) when Krater has no interruptible price for the GPU. `None` when it has no price at all."""
    sampled = sampled_rate_cents(session, accelerator_name=accelerator_name, basis=basis, now=now)
    price = get_price(session, accelerator_name=accelerator_name, accelerator_count=accelerator_count)
    spot_unavailable = False
    if basis == BASIS_SPOT and sampled is None and (price is None or price.spot_min_cents is None):
        basis, spot_unavailable = BASIS_ON_DEMAND, True
        sampled = sampled_rate_cents(session, accelerator_name=accelerator_name, basis=BASIS_ON_DEMAND, now=now)
    if sampled is not None:
        rate_cents, refreshed_at = sampled
        return _MarketRate(rate_cents * 10_000, refreshed_at, SOURCE_SAMPLES, basis, spot_unavailable)
    if price is None:
        return None
    # The catalog prices the whole machine: `accelerator_count` GPUs together, as `/pricing` shows it. Per GPU-hour
    # is that machine's price shared out.
    machine_cents = price.spot_min_cents if basis == BASIS_SPOT else price.on_demand_median_cents
    rate_microusd = round(machine_cents * 10_000 / accelerator_count)
    return _MarketRate(rate_microusd, price.refreshed_at, SOURCE_CATALOG, basis, spot_unavailable)


#: Krater's price for one CPU core-hour, in micro-dollars, while admins set none on `/admin/compute` ($0.05; RAM isn't
#: priced). Maintainer decision (Dec 17, 2026).
DEFAULT_CPU_CORE_HOUR_MICROUSD = 50_000


def cpu_core_rate_microusd(session: Session) -> int:
    """The price for one CPU core-hour, in micro-dollars: the admins' (`/admin/compute`), else Krater's default."""
    return compute_settings.org_limits(session).cpu_core_hour_microusd or DEFAULT_CPU_CORE_HOUR_MICROUSD


def partner_machine_rate_microusd(session: Session) -> int | None:
    """What an hour of one partner machine counts against a budget, in micro-dollars; `None` while Krater has no partner
    compute."""
    if PARTNER not in get_settings().compute_provider_names:
        return None
    return provider_settings.machine_rate(session, PARTNER)


def on_demand_rate(session: Session, *, accelerator_name: str, now: datetime) -> tuple[int, str] | None:
    """What renting one `accelerator_name` costs per hour, on demand: `(rate_cents, source)` from Krater's own Vast
    samples (`SOURCE_SAMPLES`), else the catalog (`SOURCE_CATALOG`); `None` when Krater has no price for it. What
    an OSPool grant's usage is valued at (`krater.services.ospool_grants`)."""
    rate = _market_rate(session, accelerator_name=accelerator_name, accelerator_count=1, basis=BASIS_ON_DEMAND, now=now)
    return None if rate is None else (rate.rate_cents, rate.source)


def estimate_cost(
    session: Session,
    *,
    accelerator_name: str,
    accelerator_count: int,
    hours: float,
    basis: str,
    margin_percent: int,
    rate_override_microusd: int | None = None,
    cpu_cores: int | None = None,
    cpu_memory_gb: float | None = None,
    cpu_instances: int = 1,
    partner_machines: int | None = None,
    other_gpu: bool = False,
    now: datetime | None = None,
) -> BudgetEstimate:
    """Recompute a budget estimate from Krater's own Vast samples, or else its current `GpuPrice` (catalog) row.

    Interruptible (`BASIS_SPOT`, Krater's default) prices at the typical bid Krater sampled. SkyPilot's catalog has no
    interruptible prices, so a GPU Krater hasn't sampled yet is priced on demand instead, and the estimate says so
    (`spot_unavailable`): an upper bound, never a refusal.

    `rate_override_microusd` is the team's own price per GPU-hour, in micro-dollars. It replaces Krater's rate
    (`SOURCE_MEMBER`), works for a card Krater has no price for, and keeps Krater's rate beside it
    (`market_rate_cents`) for reviewers.

    `cpu_cores` makes it CPU only (`accelerator_name`/`accelerator_count` become `CPU_ONLY_NAME` and 1):
    `cpu_instances` instances of `cpu_cores` cores and `cpu_memory_gb` GB of RAM each, priced at cores x instances x
    the admins' price per core-hour (`SOURCE_CPU_PRICE`), whatever the basis. RAM isn't priced. With no price set,
    it needs `rate_override_microusd`, then the price of one instance per hour.

    `partner_machines` makes it partner compute: that many machines at once, at Krater's fixed price for an hour of a
    machine (`SOURCE_MACHINE_PRICE`), whichever GPU it has and however many of them a job uses. The card is then only
    what the team asks for, so it needs no price (`other_gpu`: the team typed its name). It is always interruptible.

    Raises `ValidationFailed` (field name -> message, matching every other form-validating service
    call) for bad input or an accelerator/basis Krater has no current pricing for -- callers show these
    as field errors next to the estimator's own inputs, distinct from the budget field itself.
    """
    errors: dict[str, str] = {}
    core_rate_microusd = None
    if cpu_cores is not None:
        accelerator_name, accelerator_count = CPU_ONLY_NAME, 1
        core_rate_microusd = cpu_core_rate_microusd(session)
        if not 1 <= cpu_cores <= MAX_CPU_CORES:
            errors["estimator_cpu_cores"] = f"Between 1 and {MAX_CPU_CORES} cores."
        if not 1 <= cpu_instances <= MAX_CPU_INSTANCES:
            errors["estimator_cpu_instances"] = f"Between 1 and {MAX_CPU_INSTANCES:,} instances."
        if cpu_memory_gb is not None and not 0 < cpu_memory_gb <= MAX_CPU_MEMORY_GB:
            errors["estimator_cpu_memory_gb"] = f"Up to {MAX_CPU_MEMORY_GB:,} GB."
    machine_rate_microusd = None
    if partner_machines is not None:
        basis, rate_override_microusd = BASIS_SPOT, None
        machine_rate_microusd = partner_machine_rate_microusd(session)
        if machine_rate_microusd is None:
            errors["estimator_where"] = "Krater has no partner compute right now. Choose a rented machine."
        if not 1 <= partner_machines <= MAX_MACHINES:
            errors["estimator_machines"] = f"Between 1 and {MAX_MACHINES} machines."
        if cpu_cores is not None:
            errors["estimator_gpu"] = PARTNER_HAS_NO_CPU_ONLY
    if not accelerator_name or accelerator_count <= 0:
        errors["estimator_gpu"] = "Choose a GPU type."
    if hours <= 0:
        errors["estimator_hours"] = "Enter the number of hours."
    if basis not in VALID_BASES:
        errors["estimator_basis"] = "Choose a pricing basis."
    if margin_percent < 0:
        errors["estimator_margin_percent"] = "Safety margin can't be negative."
    if rate_override_microusd is not None and rate_override_microusd <= 0:
        errors["estimator_rate"] = "Enter an hourly price above zero, or leave it blank."
    if errors:
        raise ValidationFailed(errors)

    now = now or datetime.now(UTC)
    if machine_rate_microusd is not None:
        subtotal_cents = round(machine_rate_microusd * partner_machines * hours / 10_000)
        margin_cents = round(subtotal_cents * margin_percent / 100)
        return BudgetEstimate(
            accelerator_name=accelerator_name,
            accelerator_count=accelerator_count,
            hours=hours,
            basis=basis,
            margin_percent=margin_percent,
            rate_cents=round(machine_rate_microusd / 10_000),
            subtotal_cents=subtotal_cents,
            margin_cents=margin_cents,
            total_cents=subtotal_cents + margin_cents,
            refreshed_at=now,
            rate_source=SOURCE_MACHINE_PRICE,
            rate_microusd=machine_rate_microusd,
            provider=PARTNER,
            machines=partner_machines,
            other_gpu=other_gpu,
        )
    if cpu_cores is not None:
        market = _MarketRate(core_rate_microusd * cpu_cores * cpu_instances, now, SOURCE_CPU_PRICE, basis, False)
    else:
        market = _market_rate(
            session, accelerator_name=accelerator_name, accelerator_count=accelerator_count, basis=basis, now=now
        )
    rate_microusd = None
    if rate_override_microusd is not None:
        # The team prices one CPU instance; the estimate's rate is all of them together.
        rate_microusd = rate_override_microusd * (cpu_instances if cpu_cores is not None else 1)
        rate_cents, refreshed_at, rate_source, spot_unavailable = (
            round(rate_microusd / 10_000),
            now,
            SOURCE_MEMBER,
            False,
        )
        market_rate_cents = market.rate_cents if market is not None and market.basis == basis else None
    elif market is None:
        raise ValidationFailed(
            {"estimator_gpu": f"No current pricing for {accelerator_name}×{accelerator_count}: enter an hourly price."}
        )
    else:
        rate_cents, refreshed_at, rate_source = market.rate_cents, market.refreshed_at, market.source
        basis, spot_unavailable, market_rate_cents = market.basis, market.spot_unavailable, None
        # One GPU's share of a machine price needn't be whole cents: keep it exact, so the total is the machine's.
        if market.rate_microusd % 10_000:
            rate_microusd = market.rate_microusd

    if rate_microusd is not None:
        subtotal_cents = round(rate_microusd * accelerator_count * hours / 10_000)
    else:
        subtotal_cents = round(rate_cents * accelerator_count * hours)
    margin_cents = round(subtotal_cents * margin_percent / 100)

    return BudgetEstimate(
        accelerator_name=accelerator_name,
        accelerator_count=accelerator_count,
        hours=hours,
        basis=basis,
        margin_percent=margin_percent,
        rate_cents=rate_cents,
        subtotal_cents=subtotal_cents,
        margin_cents=margin_cents,
        total_cents=subtotal_cents + margin_cents,
        refreshed_at=refreshed_at,
        rate_source=rate_source,
        spot_unavailable=spot_unavailable,
        market_rate_cents=market_rate_cents,
        rate_microusd=rate_microusd,
        cpu_cores=cpu_cores,
        cpu_memory_gb=cpu_memory_gb if cpu_cores is not None else None,
        cpu_instances=cpu_instances if cpu_cores is not None else None,
    )


__all__ = [
    "BASIS_ON_DEMAND",
    "BASIS_SPOT",
    "CPU_ONLY_NAME",
    "cpu_shape_text",
    "MAX_CPU_INSTANCES",
    "MAX_CPU_MEMORY_GB",
    "DEFAULT_CPU_CORE_HOUR_MICROUSD",
    "MAX_CPU_CORES",
    "MAX_MACHINES",
    "PARTNER_HAS_NO_CPU_ONLY",
    "PARTNER",
    "machines_text",
    "partner_machine_rate_microusd",
    "SOURCE_MACHINE_PRICE",
    "SOURCE_CPU_PRICE",
    "SOURCE_CATALOG",
    "SOURCE_MEMBER",
    "SOURCE_SAMPLES",
    "VALID_BASES",
    "BudgetEstimate",
    "aggregate_offers",
    "cpu_core_rate_microusd",
    "estimate_cost",
    "get_price",
    "gpu_key",
    "last_refreshed_at",
    "list_accelerator_names",
    "list_prices",
    "parse_gpu_key",
    "refresh_prices",
    "sample_name_matches",
    "sampled_rate_cents",
]
