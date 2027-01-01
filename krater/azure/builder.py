"""Azure's machines that build definition files (`krater.providers.builds`; docs/compute/azure.md "Definition builds").

The same client, template and fake as for jobs. A build runs code that a team wrote, as a job does, so its machine is
as closed as a job's: a network of its own, no identity in Azure, no credential on the disk, and a
firewall that refuses Azure's own addresses. It can run in a subscription of its own, or with
`KRATER_AZURE_BUILDS_SHARE_JOBS_SUBSCRIPTION` in the jobs' one, with their service principal (docs/compute/azure.md,
"One subscription"), and in the jobs' resource group unless `KRATER_AZURE_BUILD_RESOURCE_GROUP` names another.
Its labels start with `build-` and Krater's label prefix, so neither the jobs' scheduler nor
another Krater's builds take its machines for their own (`krater.providers.labels`). The machine has no Docker and no
job. Its first boot's script is Krater's, and says all that the machine does."""

from __future__ import annotations

import logging

from krater.azure.client import AzureClient
from krater.azure.errors import AzureRequestFailedError
from krater.azure.fake import FakeAzure
from krater.azure.launch import custom_data, throwaway_ssh_key
from krater.azure.prices import disk_tier
from krater.azure.types import CreateVm
from krater.config import Settings
from krater.providers.builds import CPU_CORES, DISK_GB, MEMORY_GB, BuildOffer
from krater.providers.labels import owns
from krater.providers.money import usd_to_microusd
from krater.providers.types import Instance, OfferQuery, RentalType

logger = logging.getLogger(__name__)

_SPOT = "spot:"


class AzureBuildMachines:
    title = "Azure"

    def __init__(self, client: AzureClient, *, prefix: str) -> None:
        self._client = client
        self.prefix = prefix

    def __repr__(self) -> str:
        return f"AzureBuildMachines({self._client!r}, prefix={self.prefix!r})"

    def offers(self) -> list[BuildOffer]:
        found = self._search("bid") + self._search("ondemand")
        return sorted(found, key=lambda offer: (offer.hourly_microusd, offer.id))

    def _search(self, rental_type: RentalType) -> list[BuildOffer]:
        query = OfferQuery(
            rental_type=rental_type,
            num_gpus=0,
            min_cpu_cores=CPU_CORES,
            min_memory_gb=MEMORY_GB,
            disk_gb=DISK_GB,
            limit=20,
        )
        spot = rental_type == "bid"
        return [
            BuildOffer(
                id=f"{_SPOT if spot else ''}{offer.id}",
                interruptible=spot,
                hourly_microusd=usd_to_microusd(offer.full_hourly(rental_type, DISK_GB)),
                transfer_microusd_per_gb=offer.transfer_out_microusd_per_gb,
            )
            for offer in self._client.search_offers(query)
        ]

    def create(self, offer: BuildOffer, ref: str, script: str) -> None:
        tier = disk_tier(DISK_GB)
        assert tier is not None and owns(ref, self.prefix)
        request = CreateVm(
            label=ref,
            disk_gb=tier[0],
            custom_data=custom_data(script),
            ssh_public_key=throwaway_ssh_key(),
            spot=offer.interruptible,
        )
        self._client.create_instance(offer.id.removeprefix(_SPOT), request)

    def machines(self) -> list[Instance]:
        return [i for i in self._client.list_instances(label_prefix=self.prefix) if owns(i.label, self.prefix)]

    def destroy(self, ref: str) -> None:
        if not owns(ref, self.prefix):
            # In a subscription that jobs, or another Krater, share, a wrong ref could name their machine. A provider
            # error, so the pass reports it and goes on.
            raise AzureRequestFailedError(f"{ref} isn't one of this Krater's build machines", error="not_ours")
        self._client.destroy_instance(ref)


#: The worker's build machines and what they were built from, as `krater.azure.get_azure_client` keeps its client.
_cached: tuple[object, AzureBuildMachines] | None = None


def get_build_machines(settings: Settings) -> AzureBuildMachines | None:
    """The worker's build machines, or `None` when there are none it may use: no credentials, no resource group, the
    jobs' own subscription without `azure_builds_share_jobs_subscription`, or the fake in production.

    With that setting, the build credentials file may be left blank, and then builds use the jobs' one. A build file
    that is named but can't be read is still `None`: never the jobs' by mistake."""
    from krater.azure import live_client, read_credentials

    global _cached
    # Not the jobs' prefix: the scheduler destroys every machine with that one that it doesn't know.
    prefix = f"build-{settings.compute_label_prefix}"
    regions = settings.azure_build_regions or settings.azure_regions
    if settings.azure_mode == "fake":
        if settings.env == "production" or settings.compute_definition_builder != "azure":
            return None
        key: object = ("fake", tuple(regions), prefix)
        if _cached is None or _cached[0] != key:
            _cached = (key, AzureBuildMachines(FakeAzure().client(regions=tuple(regions)), prefix=prefix))
        return _cached[1]
    share = settings.azure_builds_share_jobs_subscription
    if share and not settings.azure_build_credentials_file.strip():
        credentials = read_credentials(settings.azure_credentials_file)
    else:
        credentials = read_credentials(settings.azure_build_credentials_file)
    if credentials is None:
        return None
    if not share:
        jobs = read_credentials(settings.azure_credentials_file)
        if jobs is not None and jobs.subscription_id.lower() == credentials.subscription_id.lower():
            logger.error(
                "krater.azure: definition builds are in the jobs' subscription: set "
                "KRATER_AZURE_BUILDS_SHARE_JOBS_SUBSCRIPTION=true to allow it (docs/compute/azure.md)"
            )
            return None
    group = (settings.azure_build_resource_group or settings.azure_resource_group).strip()
    if not group:
        logger.error("krater.azure: no resource group for definition builds: set KRATER_AZURE_RESOURCE_GROUP")
        return None
    key = (credentials, group, tuple(regions), prefix)
    if _cached is None or _cached[0] != key:
        client = live_client(
            credentials, resource_group=group, regions=regions, timeout_seconds=settings.azure_timeout_seconds
        )
        _cached = (key, AzureBuildMachines(client, prefix=prefix))
    return _cached[1]


__all__ = ["AzureBuildMachines", "get_build_machines"]
