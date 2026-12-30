"""Azure's prices (`krater.azure.prices`): what one region's answer means, and how long it serves."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from krater.azure.errors import AzureUnavailableError
from krater.azure.prices import RetailPrices, SizePrice, disk_tier, parse


def _item(price: str, sku: str = "D4als v6", product: str = "Virtual Machines Dalsv6 Series", **changes) -> dict:
    return {
        "retailPrice": float(price),
        "armSkuName": "Standard_D4als_v6",
        "productName": product,
        "skuName": sku,
        "type": "Consumption",
        "unitOfMeasure": "1 Hour",
    } | changes


ITEMS = [
    _item("0.161"),
    _item("0.029753", "D4als v6 Spot"),
    _item("0.0322", "D4als v6 Low Priority"),
    _item("0.345", product="Virtual Machines Dalsv6 Series Windows"),
    _item("0.2", product="Dalsv6 Series Cloud Services"),
    _item("99", type="Reservation"),
]


class _Api:
    """Azure's price list, on a clock of its own."""

    def __init__(self) -> None:
        self.now = 0.0
        self.status = 200
        self.pages = [ITEMS]
        self.requests: list[httpx.Request] = []
        self.next = "https://prices.azure.com/api/retail/prices?page="
        self.prices = RetailPrices(
            http_client=httpx.Client(transport=httpx.MockTransport(self._answer)),
            clock=lambda: self.now,
            sleep=lambda _: None,
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        page = int(request.url.params.get("page", 0))
        more = f"{self.next}{page + 1}" if page + 1 < len(self.pages) else None
        return httpx.Response(self.status, json={"Items": self.pages[page], "NextPageLink": more})

    def d4(self) -> SizePrice | None:
        return self.prices.price("Standard_D4als_v6", "eastus2")


PRICE = SizePrice(Decimal("0.161"), Decimal("0.029753"))


def test_only_the_linux_on_demand_and_spot_items_count() -> None:
    assert parse(ITEMS) == {"standard_d4als_v6": PRICE}
    assert parse([_item("0.161"), "nonsense", _item("0", "D4als v6 Spot")]) == {
        "standard_d4als_v6": SizePrice(Decimal("0.161"), None)
    }


def test_a_region_is_read_once_an_hour_without_anything_of_kraters() -> None:
    api = _Api()

    assert api.d4() == PRICE and api.d4() == PRICE
    assert api.prices.price("Standard_D8als_v6", "eastus2") is None

    (request,) = api.requests
    assert "armRegionName eq 'eastus2'" in request.url.params["$filter"]
    assert "authorization" not in request.headers
    api.now = 3601
    api.d4()
    assert len(api.requests) == 2


def test_every_page_is_read_and_only_from_azures_price_list() -> None:
    api = _Api()
    api.pages = [[_item("0.161")], [_item("0.029753", "D4als v6 Spot")]]
    assert api.d4() == PRICE

    elsewhere = _Api()
    elsewhere.pages, elsewhere.next = api.pages, "https://elsewhere.example/?page="
    with pytest.raises(AzureUnavailableError):
        elsewhere.d4()
    assert len(elsewhere.requests) == 1


def test_the_last_prices_serve_for_a_day_and_then_none_do() -> None:
    api = _Api()
    api.d4()
    api.status = 503

    api.now = 4000
    assert api.d4() == PRICE
    assert api.d4() == PRICE and len(api.requests) == 2  # not asked again at once
    api.now = 24 * 3600 + 1
    with pytest.raises(AzureUnavailableError):
        api.d4()

    api.status, api.now = 200, api.now + 301
    assert api.d4() == PRICE


def test_an_empty_answer_is_not_a_price_list() -> None:
    api = _Api()
    api.pages = [[]]

    with pytest.raises(AzureUnavailableError):
        api.d4()


def test_the_disk_has_room_for_the_system_too() -> None:
    assert disk_tier(22)[0] == 32 and disk_tier(23)[0] == 64 and disk_tier(2038)[0] == 2048
    assert disk_tier(2039) is None
