"""`krater.providers`: where Krater Compute runs members' work, and what each place can do.

Krater Compute gets machines from a provider and runs its runner on them: Vast.ai, Lambda and partner compute so far.
This package is the seam another one plugs into (docs/compute/providers.md says how, and what each kind of provider
needs). It holds:

- `Capabilities`: what a provider can do. Krater branches on these, never on a provider's name: a provider without
  SSH gets no boxes, one without bids gets no limit orders, one that doesn't report charges keeps Krater's own
  estimate as the spend.
- `ComputeProvider`: the calls the scheduler, the reconciler and the price history make. A provider's package (like
  `krater.vast`) implements them and is the only code that knows that provider's URLs and wire shapes.
- The registry: `KRATER_COMPUTE_PROVIDERS` (or the older `KRATER_COMPUTE_MODE`) names the providers in use, and
  each job names its own (`ComputeJob.provider`). Like the Vast key, a provider's
  credentials are read only by the worker.

Nothing outside a provider's own package (like `krater.vast`) imports it, apart from the registration below.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from krater.providers.builds import BuildMachines, BuildOffer
from krater.providers.errors import (
    ProviderError,
    ProviderRateLimitedError,
    ProviderRequestFailedError,
    ProviderSearchQuotaError,
    ProviderUnavailableError,
)
from krater.providers.launch import Launch
from krater.providers.phase import Phase

if TYPE_CHECKING:
    from krater.config import Settings
    from krater.providers.types import Charge, ClusterMachine, Instance, NoRoom, Offer, OfferQuery, SearchQuota

__all__ = [
    "FUNDING_CASH",
    "FUNDING_CREDITS",
    "FUNDING_FREE",
    "FUNDING_KINDS",
    "BuildMachines",
    "BuildOffer",
    "Capabilities",
    "ClusterProvider",
    "ComputeProvider",
    "Launch",
    "Phase",
    "ProviderError",
    "ProviderInfo",
    "ProviderRateLimitedError",
    "ProviderRequestFailedError",
    "ProviderSearchQuotaError",
    "ProviderUnavailableError",
    "active",
    "build_machines",
    "client_for",
    "enabled",
    "get_provider",
    "info",
    "free",
    "not_cash",
    "unbilled",
    "register",
    "registered",
]


@dataclass(frozen=True)
class Capabilities:
    """What a provider can do. Every flag gates something members see, so a provider that can't do a thing never
    offers it."""

    #: Machines at a fixed hourly price that run until Krater ends them.
    on_demand: bool
    #: Cheaper machines the provider can take back (Vast's interruptible, AWS and GCP spot).
    interruptible: bool
    #: The interruptible price is a bid Krater sets and can raise (Vast). Limit orders need it. Without it the
    #: provider sets the price (AWS spot) and Krater can only choose whether to rent.
    bids: bool
    #: An interrupted machine pauses with its disk and resumes when it can (Vast). Without it, an interrupted
    #: machine is gone and the job starts again elsewhere from its last checkpoint in storage.
    outbid_pauses: bool
    #: A machine can be stopped, keeping its disk, and started again: boxes can stop and resume.
    stop_start: bool
    #: Members can SSH into a machine: boxes need it.
    ssh: bool
    #: The runner can stop its own machine when Krater is gone (the dead-man switch, docs/compute/runner.md).
    #: Without it the provider must end abandoned work itself (a batch system's own runtime limit).
    self_stop: bool
    #: The provider reports what it billed per machine, which replaces Krater's estimate (`krater.compute.reconcile`).
    charges: bool
    #: Searches count against a quota the provider reports (`krater.compute.search_quota`).
    search_quota: bool

    @property
    def boxes(self) -> bool:
        """Boxes are machines a member SSHes into, stops and resumes."""
        return self.ssh and self.stop_start


class ComputeProvider(Protocol):
    """The calls Krater Compute makes. Instances are found by the label Krater gives them, so a create whose answer
    was lost is still found (and anything left over is swept); every destroy is confirmed by `show_instance` returning
    `None`. Errors are `krater.providers.errors` subclasses."""

    #: The latest search quota the provider reported, when it has one (`Capabilities.search_quota`).
    search_quota: SearchQuota | None

    def search_offers(self, query: OfferQuery) -> list[Offer]: ...

    def create_instance(self, offer_id: str, request: Any) -> str:
        """Rent `offer_id` with the provider's own create request (`ProviderInfo.create_request`)."""
        ...

    def show_instance(self, instance_id: str) -> Instance | None: ...

    def list_instances(self, *, label_prefix: str | None = None) -> list[Instance]: ...

    def change_bid(self, instance_id: str, price: Decimal) -> None: ...

    def stop_instance(self, instance_id: str) -> None: ...

    def start_instance(self, instance_id: str) -> None: ...

    def destroy_instance(self, instance_id: str) -> bool: ...

    def charges(self, since: datetime, until: datetime) -> list[Charge]: ...

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        """SSH keys the provider installs in every machine of the account. Krater starts no boxes while there are any:
        their holder could get into every member's box."""
        ...

    def account_credit(self) -> Decimal | None:
        """Credit left on the account, in dollars, for the low-credit alert and the admin overview. `None` when the
        provider doesn't say (a provider billed by invoice)."""
        ...


class ClusterProvider(ComputeProvider, Protocol):
    """A provider whose machines can run a cluster job together (`ProviderInfo.clusters`)."""

    def cluster_machines(self, query: OfferQuery) -> list[ClusterMachine]:
        """Every machine that could take one of a cluster's places, also those that are busy now."""
        ...

    def without_room(self, query: OfferQuery, *, cluster: bool) -> NoRoom:
        """How many machines aren't among `search_offers` (or for a `cluster`, `cluster_machines`) only because of
        their disk."""
        ...

    def create_group(self, rentals: list[tuple[str, Any]]) -> list[str]:
        """Rent all of these offers (`offer_id`, create request) or none, and answer their instance ids in order."""
        ...

    def bench(self, machine_ids: set[str]) -> None:
        """Keep these machines from clusters until an admin looks at them."""
        ...

    def recall(self, machine_ids: Iterable[str]) -> None:
        """Take back those of these machines that are lent (`ClusterMachine.lent`)."""
        ...

    def recall_for(self, query: OfferQuery, *, skip: set[str], promised: dict[str, int]) -> bool:
        """Take back a lent machine for a job of this shape, unless one that comes back has room for it. `promised` has
        the GPUs that earlier jobs of the pass get on each. Returns whether one comes for it."""
        ...

    def balance_loans(self, *, most: int | None, keep: int | None, lend: bool, held: set[str]) -> None:
        """Once a pass: lend idle machines, or take some back. `lend`: no job waits for a machine. `held`: the machines
        that are kept for a job, which aren't free."""
        ...


class MovingProvider(ComputeProvider, Protocol):
    """A provider between whose machines a running job can move (`ProviderInfo.moves_jobs`)."""

    def stopped(self, instance_id: str) -> bool:
        """Whether nothing of an instance that Krater destroyed runs any more."""
        ...

    def has_image(self, machine_id: str, sha256: str) -> bool:
        """Whether the machine has this SIF already."""
        ...

    def machines_with_image(self, sha256: str) -> set[str]:
        """All machines that have it."""
        ...


#: The longest max runtime a job may ask for, unless its provider or an admin says otherwise: a week.
DEFAULT_MAX_RUNTIME_MINUTES = 7 * 24 * 60


@dataclass(frozen=True)
class ProviderInfo:
    #: The value of `KRATER_COMPUTE_MODE` that selects it.
    name: str
    #: What members and admins see ("Vast.ai").
    title: str
    capabilities: Capabilities
    #: How the runner stops its own machine when Krater is gone (`StartInfo.self_stop`, docs/compute/runner.md):
    #: `vast_api` (Vast's API with the container's own key), `shutdown` (a cloud VM whose shutdown behaviour is
    #: stop) or `flag_file` (the runner writes a file, and a helper on the host ends the machine). `None` with
    #: `capabilities.self_stop` off.
    self_stop_method: str | None
    #: The worker's client for these settings, or `None` when Krater has no usable account with the provider. Called
    #: on every pass, so a rotated credential takes effect without a restart; cache inside if building is costly.
    client: Callable[[Settings], ComputeProvider | None]
    #: The provider's create request for a `Launch` (`krater.providers.launch`), passed to `create_instance`.
    create_request: Callable[[Launch], Any]
    #: The GPU models it has, by canonical name (`krater.providers.gpus`). A job naming one it lacks is refused at
    #: submit. `None` means any name: Vast's market changes too often to list, and its names are the canonical ones.
    #: Empty: no GPUs at all.
    gpu_names: frozenset[str] | None = None
    #: Why `project` may not use the provider, or `None` when it may: `(session, weave_client, project) -> str | None`.
    #: Checked at submit, on top of the project's allowed providers. `None`: no gate (Vast).
    gates: Callable[[Any, Any, Any], str | None] | None = None
    #: The provider's name for members who see it on `project`: `(session, project) -> str`. `None`: `title`.
    display_title: Callable[[Any, Any], str] | None = None
    #: Whether `Offer.machine_id` names one physical host, so a host that failed a job is kept from later ones
    #: (`Scheduler._bad_machines`). A cloud's VM size in a region isn't one host.
    machine_is_host: bool = True
    #: The provider frees the machine when the job's process ends (a batch system's slot), so the runner exits when
    #: the job is done (`StartInfo.lifecycle`) and the bootstrap doesn't wait. Without it the bootstrap waits forever
    #: after the runner and Krater destroys the machine: Vast restarts a container whose main process ends. Not a
    #: `Capabilities` flag: it is how a machine ends, not something Krater offers members.
    ends_on_exit: bool = False
    #: It rents machines with no GPU, so a CPU-only job (`num_gpus = 0`) may run on it. A `ProviderInfo` flag, not a
    #: `Capabilities` one, because Vast lacks it and Vast's tests require it to have every capability.
    cpu_only: bool = False
    #: Who pays for its machines (docs/SPEC.md "Budgets"): `cash` (Vast, paid from Patchwork's money, the only spend
    #: Quilt hears of), `credits` (a cloud's credits: counted against the budget but kept out of Quilt's cash figures)
    #: or `free` (nothing billed: no accrual, no budget hold; `max_concurrent_per_project` rations it).
    funding: str = "cash"
    #: Somebody bills Patchwork for its machines, in money or in credits. A partner's machines bill nobody: their
    #: price is Krater's own, for the projects' budgets, so the organization's spending caps leave them out.
    billed: bool = True
    #: Once a machine is up, the provider bills its full price in every state until Krater's terminate call, and not
    #: after it (Lambda: an unhealthy machine, or one shut down from inside, still bills; one listed as `terminating`
    #: doesn't). Without it the GPU bills only while running and billing ends when the machine is gone (Vast).
    #: `krater.compute.spend.accrue` reads it.
    bills_up_to_terminate: bool = False
    #: It runs Apptainer SIF files, not Docker images (OSPool, a self-hosted provider with rootless Apptainer): a job
    #: on it runs the SIF Krater builds from its image (docs/compute/images.md, "One image for every provider"). A
    #: `ProviderInfo` flag, not a `Capabilities` one, for the same reason as `cpu_only`.
    runs_sif: bool = False
    #: It runs jobs only for projects an admin turned it on for: their allowed providers name it
    #: (`provider_settings.allowed_for`). A project with no list of its own may not use it.
    opt_in: bool = False
    #: How long a machine may take from its create until it runs the job, while it says it's downloading the image
    #: (`Instance.fetching`). Any other machine has the scheduler's `PROVISION_TIMEOUT`, which is also the default.
    fetch_limit: timedelta = timedelta(minutes=30)
    #: How much longer than the project's `runner_start_minutes` a new machine's runner may take: a plain VM says it
    #: runs before it has installed Docker and pulled the job's image.
    setup_time: timedelta = timedelta(0)
    #: One price for an hour of any of its machines, micro-dollars, however many of its GPUs a job uses. There is then
    #: no price to choose, no bid and no charge for data. This is the default; admins set it
    #: (`provider_settings.machine_rate`). `None`: each machine has its own price.
    machine_hour_microusd: int | None = None
    #: It bills nothing for data into or out of a machine (Lambda). One with `machine_hour_microusd` doesn't either.
    free_data: bool = False
    #: The longest max runtime a job may ask for: the default, which admins set (`provider_settings.max_runtime`).
    max_runtime_minutes: int = DEFAULT_MAX_RUNTIME_MINUTES
    #: Its machines can run a cluster job together (docs/compute/clusters.md): its client is a `ClusterProvider`. Off
    #: until an admin sets how many machines a cluster may have (`provider_settings.max_cluster_machines`).
    clusters: bool = False
    #: Its jobs reach the internet through a relay of Krater's operator, which may have several servers
    #: (`krater.compute.relays`).
    relay: bool = False
    #: Its offers come from Krater's own database, so each pass may search for each job: searches aren't paced
    #: (`krater.compute.search_pacing`), and a job that waits gets a machine on the first pass after one is free.
    own_offers: bool = False
    #: A person may move a running job to another of its machines (`krater.compute.moves`): its client is a
    #: `MovingProvider`, and an offer that Krater saw a moment ago is still there to be held.
    moves_jobs: bool = False
    #: Jobs there can have a shell (`krater.compute.job_shell`), once an admin turns shells on for the provider. Its
    #: machines run the job in a sandbox, and the runner beside it.
    shells: bool = False

    @property
    def bills_data(self) -> bool:
        """Whether a job there pays for its data, on top of the hours."""
        return not self.free_data and self.machine_hour_microusd is None

    def title_for(self, session: Any, project: Any) -> str:
        """What members on `project` call this provider; `title` unless the provider names itself per project."""
        return self.display_title(session, project) if self.display_title is not None else self.title

    def __post_init__(self) -> None:
        # A runner told to self-stop with no method would fall back to Vast's API, the wrong call anywhere else.
        if self.capabilities.self_stop != (self.self_stop_method is not None):
            raise ValueError(f"{self.name}: self_stop_method must be set exactly when capabilities.self_stop is on")
        if self.self_stop_method is not None and self.self_stop_method not in SELF_STOP_METHODS:
            raise ValueError(f"{self.name}: self_stop_method must be one of {', '.join(SELF_STOP_METHODS)}")
        if self.funding not in FUNDING_KINDS:
            raise ValueError(f"{self.name}: funding must be one of {', '.join(FUNDING_KINDS)}")


#: `ProviderInfo.self_stop_method` values, each one the runner knows (`runner/selfstop.go`).
SELF_STOP_METHODS = ("vast_api", "shutdown", "flag_file")

#: `ProviderInfo.funding` values.
FUNDING_CASH = "cash"
FUNDING_CREDITS = "credits"
FUNDING_FREE = "free"
FUNDING_KINDS = (FUNDING_CASH, FUNDING_CREDITS, FUNDING_FREE)


_REGISTRY: dict[str, ProviderInfo] = {}


def register(info: ProviderInfo) -> None:
    if info.name == "off":
        raise ValueError("`off` means no provider")
    _REGISTRY[info.name] = info


def registered() -> dict[str, ProviderInfo]:
    return dict(_REGISTRY)


def info(name: str) -> ProviderInfo | None:
    """The registered provider called `name`, or `None`."""
    return _REGISTRY.get(name)


def enabled(settings: Settings) -> list[ProviderInfo]:
    """The providers Krater Compute rents from (`Settings.compute_provider_names`), in the order configured. An unknown
    name is a configuration error."""
    found = []
    for name in settings.compute_provider_names:
        if name not in _REGISTRY:
            raise ValueError(f"Krater Compute is set to use {name!r}, which names no registered provider")
        found.append(_REGISTRY[name])
    return found


def active(settings: Settings) -> ProviderInfo | None:
    """The first enabled provider, or `None` when compute is off. Each job names its own (`ComputeJob.provider`)."""
    found = enabled(settings)
    return found[0] if found else None


def not_cash() -> list[str]:
    """Registered providers whose spend isn't Patchwork's cash (`funding` other than `cash`). A row whose provider
    isn't registered counts as cash: real money until shown otherwise."""
    return sorted(name for name, found in _REGISTRY.items() if found.funding != FUNDING_CASH)


def free() -> list[str]:
    """Registered providers that bill nothing (`ProviderInfo.funding == "free"`)."""
    return sorted(name for name, found in _REGISTRY.items() if found.funding == FUNDING_FREE)


def unbilled() -> list[str]:
    """Registered providers whose machines nobody bills Patchwork for, in money or in credits, whatever a project's
    budget pays for them."""
    return sorted(name for name, found in _REGISTRY.items() if found.funding == FUNDING_FREE or not found.billed)


def client_for(name: str, settings: Settings) -> ComputeProvider | None:
    """The worker's client for the registered provider `name`, whether or not it's the active one (price history and
    live prices read Vast's market even with compute off)."""
    return _REGISTRY[name].client(settings)


def get_provider(settings: Settings) -> ComputeProvider | None:
    """The worker's client for the active provider, or `None` when compute is off or the provider is unusable."""
    info = active(settings)
    return info.client(settings) if info is not None else None


# -- Built-in providers ----------------------------------------------------------------------------------------


def _vast_client(settings: Settings) -> ComputeProvider | None:
    # Imported here: `krater.vast` builds on this package's errors.
    from krater.vast import get_vast_client

    del settings  # get_vast_client reads the same settings
    return get_vast_client()


def _vast_create_request(launch: Launch) -> Any:
    from krater.vast.launch import create_request

    return create_request(launch)


register(
    ProviderInfo(
        name="vast",
        title="Vast.ai",
        capabilities=Capabilities(
            on_demand=True,
            interruptible=True,
            bids=True,
            outbid_pauses=True,
            stop_start=True,
            ssh=True,
            self_stop=True,
            charges=True,
            search_quota=True,
        ),
        self_stop_method="vast_api",
        client=_vast_client,
        create_request=_vast_create_request,
    )
)


def _lambda_client(settings: Settings) -> ComputeProvider | None:
    # Imported here: `krater.lambda_cloud` builds on this package's errors.
    from krater.lambda_cloud import get_lambda_client

    del settings  # get_lambda_client reads the same settings
    return get_lambda_client()


def _lambda_create_request(launch: Launch) -> Any:
    from krater.lambda_cloud.launch import create_request

    return create_request(launch)


#: Lambda's GPU cloud (docs/compute/lambda.md): whole VMs on demand at fixed prices, nothing else. No stop and start
#: (so no boxes), no bids, no spot, no usage API, and no self-stop: a key that can terminate one machine can terminate
#: them all, and a shutdown from inside keeps billing, so Krater's own reaper and caps end its machines. Paid from
#: Lambda's credit grant, not cash.
register(
    ProviderInfo(
        name="lambda",
        title="Lambda",
        capabilities=Capabilities(
            on_demand=True,
            interruptible=False,
            bids=False,
            outbid_pauses=False,
            stop_start=False,
            ssh=False,
            self_stop=False,
            charges=False,
            search_quota=False,
        ),
        self_stop_method=None,
        client=_lambda_client,
        create_request=_lambda_create_request,
        gpu_names=frozenset(
            {"A10", "A100 PCIE", "A100 SXM4", "RTX A6000", "Q RTX 6000", "H100 PCIE", "H100 SXM", "Tesla V100", "B200"}
        ),
        machine_is_host=False,
        cpu_only=True,
        funding="credits",
        bills_up_to_terminate=True,
        free_data=True,
    )
)


def build_machines(settings: Settings) -> BuildMachines | None:
    """The machines that build definition files (`krater.compute.auto_build`), for the worker only, or `None` when none
    are set up. Also with `compute_definition_builder` switched back to `by_hand`, while the credentials are there: what
    is left there must still be deleted."""
    from krater.azure.builder import get_build_machines

    return get_build_machines(settings)


def _azure_client(settings: Settings) -> ComputeProvider | None:
    # Imported here: `krater.azure` builds on this package's errors.
    from krater.azure import get_azure_client

    return get_azure_client(settings)


def _azure_create_request(launch: Launch) -> Any:
    from krater.azure.launch import create_request

    return create_request(launch)


#: Microsoft Azure (docs/compute/azure.md): VMs with no GPU, on demand or as Spot VMs. Azure sets the Spot price and
#: deletes a Spot VM that it takes back, so there are no bids and no pauses. No self-stop: a VM shut down from inside
#: still bills, and a key that can end one VM must not be on a member's machine, so Krater's reaper and caps end its
#: machines, as on Lambda. Paid from Azure's credits, not cash.
register(
    ProviderInfo(
        name="azure",
        title="Azure",
        capabilities=Capabilities(
            on_demand=True,
            interruptible=True,
            bids=False,
            outbid_pauses=False,
            stop_start=False,
            ssh=False,
            self_stop=False,
            charges=False,
            search_quota=False,
        ),
        self_stop_method=None,
        client=_azure_client,
        create_request=_azure_create_request,
        gpu_names=frozenset(),
        machine_is_host=False,
        cpu_only=True,
        funding="credits",
        bills_up_to_terminate=True,
        setup_time=timedelta(minutes=15),
    )
)


def _partner_client(settings: Settings) -> ComputeProvider | None:
    # Imported here: `krater.partner` builds on this package's errors.
    from krater.partner import get_partner_client

    return get_partner_client(settings)


#: Partner compute (docs/compute/partner.md): a partner's idle GPU machines, inside the windows its sites file gives.
#: Interruptible only, and nothing else: the partner's own use comes first. Free to Patchwork, but each hour of a
#: machine has a fixed price that counts against the project's budget, never as cash.
#: Only projects an admin turns it on for may use it, and only with an Apptainer image (#132).
register(
    ProviderInfo(
        name="partner",
        title="Partner compute",
        capabilities=Capabilities(
            on_demand=False,
            interruptible=True,
            bids=False,
            outbid_pauses=False,
            stop_start=False,
            ssh=False,
            self_stop=False,
            charges=False,
            search_quota=False,
        ),
        self_stop_method=None,
        client=_partner_client,
        create_request=lambda launch: launch,
        ends_on_exit=True,
        funding="credits",
        billed=False,
        runs_sif=True,
        opt_in=True,
        # A SIF is 5 to 10 GB, and many machines may download at once over one link.
        fetch_limit=timedelta(hours=3),
        machine_hour_microusd=150_000,
        max_runtime_minutes=30 * 24 * 60,
        clusters=True,
        relay=True,
        own_offers=True,
        moves_jobs=True,
        shells=True,
    )
)
