"""What Azure charges, from its public Retail Prices API (docs/compute/azure.md, "Prices"). No sign-in, and nothing of
Krater's is sent.

One size in one region answers several items that only their names tell apart: `skuName` ends in ` Spot` for the Spot
price and in ` Low Priority` for a retired tier, and `productName` ends in ` Windows` or `Cloud Services` for products
Krater doesn't rent. Prices are kept for an hour. When Azure can't be asked, the last ones serve for a day, and then
there are none: Krater rents nothing at a price it no longer knows.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol

import httpx

from krater.azure import skus
from krater.azure.errors import AzureUnavailableError
from krater.net_retry import LookupRetry

logger = logging.getLogger(__name__)

PRICES_URL = "https://prices.azure.com/api/retail/prices"
API_VERSION = "2023-01-01-preview"
#: How long an answer serves, and how long the last good one may stand in for a new one.
FRESH_SECONDS = 3600.0
STALE_SECONDS = 24 * 3600.0
#: After a failure, ask again only after this long: every waiting job's search would ask otherwise.
RETRY_SECONDS = 300.0
#: More pages than one region's answer has. A `NextPageLink` that never ends must not hold up the scheduler.
MAX_PAGES = 10

#: A Standard static public IP, per hour, from creation to deletion whatever the VM does.
PUBLIC_IP_HOURLY = Decimal("0.005")
#: Data out to the internet from North America: $0.087 per GB after the month's first 100 GB, which Krater ignores.
EGRESS_MICROUSD_PER_GB = 87_000
#: Standard SSD LRS disks: each size in GiB with its price per month (E4 to E50). Azure bills the whole size.
DISK_TIERS = (
    (32, Decimal("2.40")),
    (64, Decimal("4.80")),
    (128, Decimal("9.60")),
    (256, Decimal("19.20")),
    (512, Decimal("38.40")),
    (1024, Decimal("76.80")),
    (2048, Decimal("153.60")),
)
#: Of the disk, for Ubuntu, Docker and logs, on top of what the job asked for.
SYSTEM_DISK_GB = 10


def disk_tier(disk_gb: int) -> tuple[int, Decimal] | None:
    """The disk for a job that needs `disk_gb`: its size in GiB and its price per month. `None` when none is that
    large."""
    return next((tier for tier in DISK_TIERS if tier[0] >= disk_gb + SYSTEM_DISK_GB), None)


@dataclass(frozen=True)
class SizePrice:
    """One size's Linux price per hour in one region: on demand, and Spot when it has one."""

    on_demand: Decimal
    spot: Decimal | None


class PriceBook(Protocol):
    def price(self, size: str, region: str) -> SizePrice | None:
        """The price now, or `None` when Azure doesn't sell `size` in `region`. Raises `AzureUnavailableError` when
        Krater can't tell."""
        ...


@dataclass(frozen=True)
class StaticPrices:
    """A fixed price table, for tests and dev."""

    prices: dict[tuple[str, str], SizePrice]

    def price(self, size: str, region: str) -> SizePrice | None:
        return self.prices.get((size, region))


def parse(items: Iterable[Any]) -> dict[str, SizePrice]:
    """Each size's Linux prices from a region's items, by lower-case size name."""
    on_demand: dict[str, Decimal] = {}
    spot: dict[str, Decimal] = {}
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "Consumption" or item.get("unitOfMeasure") != "1 Hour":
            continue
        product, sku, name = (str(item.get(key, "")) for key in ("productName", "skuName", "armSkuName"))
        if product.endswith(" Windows") or "Cloud Services" in product or sku.endswith(" Low Priority"):
            continue
        price = Decimal(str(item.get("retailPrice", 0)))
        if name and price > 0:
            (spot if sku.endswith(" Spot") else on_demand)[name.lower()] = price
    return {name: SizePrice(price, spot.get(name)) for name, price in on_demand.items()}


class RetailPrices:
    """Prices from Azure, one request per region and hour. `http_client` and `clock` (seconds, monotonic) are
    injectable for tests."""

    def __init__(
        self,
        *,
        http_client: httpx.Client | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http_client if http_client is not None else httpx.Client(timeout=15.0)
        self._clock = clock
        self._retry = LookupRetry("Azure's price list", sleep=sleep)
        #: By region: when Azure answered, and what.
        self._known: dict[str, tuple[float, dict[str, SizePrice]]] = {}
        self._failed_at: dict[str, float] = {}

    def price(self, size: str, region: str) -> SizePrice | None:
        return self._region(region).get(size.lower())

    def _region(self, region: str) -> dict[str, SizePrice]:
        now = self._clock()
        known = self._known.get(region)
        if known is not None and now - known[0] < FRESH_SECONDS:
            return known[1]
        failed_at = self._failed_at.get(region)
        if failed_at is None or now - failed_at >= RETRY_SECONDS:
            try:
                prices = parse(self._items(region))
                if not prices:
                    raise ValueError("no prices")
            except (httpx.HTTPError, ValueError, TypeError, LookupError, ArithmeticError) as exc:
                self._failed_at[region] = now
                logger.warning("krater.azure: no prices for %s (%s)", region, type(exc).__name__)
            else:
                self._failed_at.pop(region, None)
                self._known[region] = (now, prices)
                return prices
        if known is not None and now - known[0] < STALE_SECONDS:
            return known[1]
        raise AzureUnavailableError(f"Azure's price list for {region} can't be read right now")

    def _items(self, region: str) -> list[Any]:
        # By series: Azure refuses a filter that names every size.
        sizes = " or ".join(f"contains(armSkuName, '{series}')" for series in skus.SERIES)
        params: dict[str, str] | None = {
            "api-version": API_VERSION,
            "$filter": f"serviceName eq 'Virtual Machines' and priceType eq 'Consumption' "
            f"and armRegionName eq '{region}' and startswith(armSkuName, 'Standard_D') and ({sizes})",
        }
        url, items = PRICES_URL, []
        for _ in range(MAX_PAGES):
            response = self._retry(lambda url=url, params=params: self._http.get(url, params=params))
            response.raise_for_status()
            data = response.json()
            items += data["Items"]
            url, params = data.get("NextPageLink"), None
            if not url:
                return items
            if not str(url).startswith(PRICES_URL):
                raise ValueError("the next page is somewhere else")
        raise ValueError("too many pages")
