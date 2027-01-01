"""`krater.azure`: the only place that talks to Microsoft Azure (docs/compute/azure.md).

Nothing outside this package knows Azure's URLs or wire shapes. Only Krater's worker builds a client: a service
principal's secret (`KRATER_AZURE_CREDENTIALS_FILE`) never reaches the portal or a member's machine.

Registered as the provider `azure` (`krater.providers`) for jobs with no GPU, with its launch in `krater.azure.launch`;
off until `KRATER_COMPUTE_PROVIDERS` names it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from krater.azure.client import AzureClient
from krater.azure.errors import AzureError, AzureRateLimitedError, AzureRequestFailedError, AzureUnavailableError
from krater.azure.fake import FakeAzure
from krater.azure.prices import RetailPrices, SizePrice, StaticPrices
from krater.azure.types import AzureInstance, CreateVm, Credentials
from krater.config import Settings

logger = logging.getLogger(__name__)

__all__ = [
    "AzureClient",
    "AzureError",
    "AzureInstance",
    "AzureRateLimitedError",
    "AzureRequestFailedError",
    "AzureUnavailableError",
    "CreateVm",
    "Credentials",
    "FakeAzure",
    "RetailPrices",
    "SizePrice",
    "StaticPrices",
    "get_azure_client",
    "read_credentials",
]


def read_credentials(path: str) -> Credentials | None:
    """The service principal in the file `path`, or `None` when there is none that Krater can use."""
    if not path:
        return None
    try:
        return Credentials.from_json(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        # `Credentials` names a missing key, never a value, and a JSON error quotes nothing.
        logger.error("krater.azure: can't use the credentials file %s: %s", path, exc)
        return None


#: One per process, so that the prices are read once an hour, whatever client asks.
_prices: RetailPrices | None = None


def live_client(
    credentials: Credentials, *, resource_group: str, regions: list[str], timeout_seconds: float
) -> AzureClient:
    global _prices
    _prices = _prices or RetailPrices()
    return AzureClient(
        credentials,
        resource_group=resource_group,
        regions=tuple(regions),
        prices=_prices,
        timeout_seconds=timeout_seconds,
    )


#: The worker's client and what it was built from, so that a new secret takes effect without a restart, and the
#: client keeps its token otherwise.
_cached: tuple[object, AzureClient] | None = None


def get_azure_client(settings: Settings) -> AzureClient | None:
    """The worker's client, or `None` when Krater has no usable Azure account: live mode without credentials or
    without a resource group, or the fake in production (fake machines must never land in production's tables)."""
    global _cached
    if settings.azure_mode == "fake":
        if settings.env == "production":
            return None
        key: object = ("fake", tuple(settings.azure_regions))
        if _cached is None or _cached[0] != key:
            _cached = (key, FakeAzure().client(regions=tuple(settings.azure_regions)))
        return _cached[1]
    credentials = read_credentials(settings.azure_credentials_file)
    group = settings.azure_resource_group.strip()
    if credentials is not None and not group:
        logger.error("krater.azure: KRATER_AZURE_RESOURCE_GROUP is blank: Krater has no resource group to rent in")
    if credentials is None or not group:
        _cached = None
        return None
    key = (credentials, group, tuple(settings.azure_regions))
    if _cached is None or _cached[0] != key:
        _cached = (
            key,
            live_client(
                credentials,
                resource_group=group,
                regions=settings.azure_regions,
                timeout_seconds=settings.azure_timeout_seconds,
            ),
        )
    return _cached[1]
