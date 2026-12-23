"""`AzureClient`: the only code that talks to Azure Resource Manager (docs/compute/azure.md).

Rules it follows:

- **One resource group per machine.** The group's name is Krater's label and is the instance id; its `krater-label`
  tag holds the label. A create makes the group, then one template deployment in it (network, public IP, network
  interface, VM, all with fixed names), so a retried or half-answered create converges on the same machine and a
  lost answer is found by label. Destroy deletes the group and everything in it.
- **A deleting group is gone.** Once Azure has accepted a group's delete (`provisioningState: Deleting`), neither
  `show_instance` nor `list_instances` returns it, as Vast's instances vanish once destroyed. A delete that fails puts
  the group back (`Succeeded`), where the sweep finds and destroys it again.
- Calls that start work on Azure's side (create, deallocate, start, delete) return once Azure has accepted it; the
  scheduler watches the machine's phase on later passes instead of polling the operation.
- A sign-in token (client credentials, scope `https://management.azure.com/.default`) is cached until five minutes
  before it expires, and dropped and fetched again once if Azure answers 401.
- A 429 is `AzureRateLimitedError` with Azure's `Retry-After`; a 5xx, a timeout and "another operation is under way"
  are `AzureUnavailableError`.
- The client secret, the token and the VM's custom data never reach a log line, a repr or an exception.

Only Krater's worker builds one of these.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from functools import partial
from typing import Any

import httpx

from krater.azure import skus
from krater.azure.errors import AzureError, AzureRateLimitedError, AzureRequestFailedError, AzureUnavailableError
from krater.azure.prices import EGRESS_MICROUSD_PER_GB, PUBLIC_IP_HOURLY, PriceBook, SizePrice, disk_tier
from krater.azure.types import (
    COMPUTE_API,
    DEPLOYMENT_NAME,
    LABEL_TAG,
    PRIORITY_TAG,
    RESOURCE_GRAPH_API,
    RESOURCES_API,
    SIZE_TAG,
    VM_NAME,
    AzureInstance,
    CreateVm,
    Credentials,
    group_name,
    instance_view_states,
    is_group_name,
    offer_id,
    parse_offer_id,
    phase_for,
    template,
)
from krater.net_retry import LookupRetry
from krater.providers import Phase, gpus
from krater.providers.launch import hide_logins
from krater.providers.money import usd_to_microusd
from krater.providers.types import SEARCH_RESULT_CAP, Charge, Offer, OfferQuery, SearchQuota

logger = logging.getLogger(__name__)

MANAGEMENT_URL = "https://management.azure.com"
LOGIN_URL = "https://login.microsoftonline.com"
SCOPE = "https://management.azure.com/.default"
#: A token is fetched again this long before Azure says it expires.
TOKEN_MARGIN_SECONDS = 300
#: How often Krater reads Azure's eviction rates. They cover weeks, so they move slowly.
EVICTION_SECONDS = 24 * 3600.0
#: After a failure, ask again only after this long.
EVICTION_RETRY_SECONDS = 3600.0
#: Azure's codes for "another operation on this resource is under way": try again on a later pass.
IN_PROGRESS_CODES = frozenset({"AnotherOperationInProgress", "OperationPreempted", "RetryableError"})


class AzureClient:
    """A typed client for the Azure calls Krater Compute needs. `http_client` is injectable for tests (backed by
    `krater.azure.fake.FakeAzure`), and so is `clock` (seconds, monotonic) for the token's expiry."""

    def __init__(
        self,
        credentials: Credentials,
        *,
        regions: tuple[str, ...],
        prices: PriceBook,
        http_client: httpx.Client | None = None,
        timeout_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        management_url: str = MANAGEMENT_URL,
        login_url: str = LOGIN_URL,
    ) -> None:
        self._credentials = credentials
        self._regions = tuple(regions)
        self._prices = prices
        self._http = http_client if http_client is not None else httpx.Client(timeout=timeout_seconds)
        self._clock = clock
        self._management_url = management_url.rstrip("/")
        self._login_url = login_url.rstrip("/")
        self._retry = LookupRetry("Azure", sleep=sleep)
        #: When Azure's eviction rates are read again, and the last ones, by size and region.
        self._evictions_due = 0.0
        self._evictions: dict[tuple[str, str], float] = {}
        self._warned_transfer = False
        self._token: str | None = None
        self._token_expires_at = 0.0
        #: Azure has no search quota; kept for the `ComputeProvider` protocol.
        self.search_quota: SearchQuota | None = None

    def __repr__(self) -> str:
        return f"AzureClient(subscription={self._credentials.subscription_id!r}, regions={self._regions!r})"

    @property
    def _subscription(self) -> str:
        return f"/subscriptions/{self._credentials.subscription_id}"

    def _group_path(self, group: str) -> str:
        return f"{self._subscription}/resourcegroups/{group}"

    def _vm_path(self, group: str) -> str:
        return f"{self._group_path(group)}/providers/Microsoft.Compute/virtualMachines/{VM_NAME}"

    def _deployment_path(self, group: str) -> str:
        return f"{self._group_path(group)}/providers/Microsoft.Resources/deployments/{DEPLOYMENT_NAME}"

    # -- Offers ----------------------------------------------------------------------------------------

    def search_offers(self, query: OfferQuery) -> list[Offer]:
        """The CPU-only sizes in the configured regions that match `query`, cheapest first. Krater rents no GPU sizes
        here. Raises `AzureUnavailableError` when no region's prices can be read."""
        if query.num_gpus != 0 or query.gpu_names or query.machine_id is not None or query.min_direct_ports > 0:
            return []  # no GPUs, no hosts to pin to, and no way in
        cap = query.max_transfer_microusd_per_gb
        if cap is not None and cap < EGRESS_MICROUSD_PER_GB:
            if not self._warned_transfer:
                self._warned_transfer = True
                logger.warning(
                    "krater.azure: the transfer price cap of $%.2f/TB leaves out every Azure machine (data out is "
                    "$%.2f/TB): set Azure's own cap on /admin/compute",
                    cap / 1000,
                    EGRESS_MICROUSD_PER_GB / 1000,
                )
            return []
        tier = disk_tier(query.disk_gb)
        if tier is None:
            return []
        # Azure bills the whole disk it makes; the scheduler multiplies a price per GB by the GB the job asked for.
        disk_price = tier[1] / max(query.disk_gb, 1)
        spot = query.rental_type == "bid"
        offers = []
        unread: AzureUnavailableError | None = None
        for region in self._regions:
            try:
                priced = [(size, self._prices.price(size.name, region)) for size in skus.SIZES if _fits(size, query)]
            except AzureUnavailableError as exc:
                unread = exc
                continue
            for size, price in priced:
                if price is None or (spot and price.spot is None):
                    continue
                offer = _offer(size, region, price, disk_price)
                limit = query.max_price_microusd
                if limit is None or usd_to_microusd(_capped_price(offer, query)) <= limit:
                    offers.append(offer)
        if unread is not None and not offers:
            raise unread
        if query.order_by_price:
            offers.sort(key=lambda o: (o.gpu_price(query.rental_type), o.id))
        else:
            offers.sort(key=lambda o: (o.full_hourly(query.rental_type, query.disk_gb), o.id))
        offers = offers[: min(query.limit, SEARCH_RESULT_CAP)]
        if not spot or not offers:
            return offers
        rates = self._eviction_rates()
        return [replace(offer, interruption_rate=rates.get(parse_offer_id(offer.id.lower()))) for offer in offers]

    def _eviction_rates(self) -> dict[tuple[str, str], float]:
        """How often Azure says it evicted each size in each region, as a share of the VMs per hour. Only for choosing
        among offers, so a failure leaves the last rates, or none."""
        if self._clock() < self._evictions_due:
            return self._evictions
        sizes = ", ".join(f"'{size.name.lower()}'" for size in skus.SIZES)
        regions = ", ".join(f"'{region}'" for region in self._regions)
        query = (
            "SpotResources | where type =~ 'microsoft.compute/skuspotevictionrate/location' "
            f"| where sku.name in~ ({sizes}) | where location in~ ({regions}) "
            "| project size = tostring(sku.name), location, rate = tostring(properties.evictionRate)"
        )
        try:
            response = self._request(
                "POST",
                "/providers/Microsoft.ResourceGraph/resources",
                api_version=RESOURCE_GRAPH_API,
                json={"subscriptions": [self._credentials.subscription_id], "query": query},
            )
            rows = (_json(response) or {}).get("data")
        except AzureError as exc:
            logger.warning("krater.azure: no eviction rates: %s", exc)
            self._evictions_due = self._clock() + EVICTION_RETRY_SECONDS
            return self._evictions
        found = {}
        for row in rows if isinstance(rows, list) else ():
            rate = _eviction_rate(row.get("rate")) if isinstance(row, dict) else None
            if rate is not None:
                found[(str(row.get("size")).lower(), str(row.get("location")).lower())] = rate
        self._evictions = found
        self._evictions_due = self._clock() + EVICTION_SECONDS
        return found

    # -- Machines --------------------------------------------------------------------------------------

    def create_instance(self, offer_id: str, request: Any) -> str:
        """Create the machine for `request` (a `CreateVm`) on the offer `<size>@<region>`, and return its id (the
        resource group's name) once Azure has accepted the deployment. A refused deployment deletes the group it
        left (best effort: the sweep removes it otherwise)."""
        if not isinstance(request, CreateVm):
            raise TypeError("AzureClient.create_instance takes a CreateVm")
        size_name, region = parse_offer_id(offer_id)
        size = skus.size(size_name)
        if size is None or region not in self._regions:
            raise AzureRequestFailedError(f"Krater doesn't rent {size_name} in {region}", error="unknown_offer")
        group = group_name(request.label)
        tags = {
            LABEL_TAG: request.label,
            SIZE_TAG: size.name,
            PRIORITY_TAG: "spot" if request.spot else "on-demand",
        }
        try:
            self._request(
                "PUT", self._group_path(group), api_version=RESOURCES_API, json={"location": region, "tags": tags}
            )
        except AzureUnavailableError as exc:
            exc.not_done = True  # at most an empty group, which costs nothing and which the sweep deletes
            raise
        body = {
            "properties": {
                "mode": "Incremental",
                "template": template(request, size=size, region=region),
                "parameters": {
                    "customData": {"value": request.custom_data},
                    "sshPublicKey": {"value": request.ssh_public_key},
                },
            }
        }
        try:
            self._request("PUT", self._deployment_path(group), api_version=RESOURCES_API, json=body)
        except (AzureRequestFailedError, AzureRateLimitedError) as exc:
            if isinstance(exc, AzureRateLimitedError):
                exc.not_done = True  # turned away unread
            try:
                self._request("DELETE", self._group_path(group), api_version=RESOURCES_API)
            except AzureError:
                logger.warning("krater.azure: could not delete group %s after a refused create", group)
            raise
        return group

    def show_instance(self, instance_id: str) -> AzureInstance | None:
        """The machine, or `None` once its group is gone or being deleted."""
        if not is_group_name(instance_id):
            return None
        group = self._get(self._group_path(instance_id), api_version=RESOURCES_API)
        if group is None or _deleting(group):
            return None
        vm = self._get(self._vm_path(instance_id), api_version=COMPUTE_API, params={"$expand": "instanceView"})
        deployment = (
            None if vm is not None else self._get(self._deployment_path(instance_id), api_version=RESOURCES_API)
        )
        return self._instance(group, vm, deployment)

    def list_instances(self, *, label_prefix: str | None = None) -> list[AzureInstance]:
        """Every Krater machine in the subscription (groups tagged `krater-label`), whose label starts with
        `label_prefix` if given. Two listings (groups, and every VM with its power state), plus one deployment read
        for each group that has no VM yet."""
        groups = [
            g
            for g in self._pages(
                f"{self._subscription}/resourcegroups",
                api_version=RESOURCES_API,
                params={"$filter": f"tagName eq '{LABEL_TAG}'"},
            )
            if not _deleting(g) and (label_prefix is None or _tags(g).get(LABEL_TAG, "").startswith(label_prefix))
        ]
        if not groups:
            return []
        vms: dict[str, dict[str, Any]] = {}
        for vm in self._pages(
            f"{self._subscription}/providers/Microsoft.Compute/virtualMachines",
            api_version=COMPUTE_API,
            params={"statusOnly": "true"},
        ):
            group = _group_of(vm.get("id"))
            if group is not None and str(vm.get("name", "")).lower() == VM_NAME:
                vms[group.lower()] = vm
        found = []
        for group in groups:
            name = str(group.get("name"))
            vm = vms.get(name.lower())
            deployment = None
            if vm is None:
                deployment = self._get(self._deployment_path(name), api_version=RESOURCES_API)
            found.append(self._instance(group, vm, deployment))
        return found

    def change_bid(self, instance_id: str, price: Decimal) -> None:
        del instance_id, price
        raise AzureRequestFailedError(
            "Azure has no bids: a Spot VM's max price is fixed when it's created", error="no_bids"
        )

    def stop_instance(self, instance_id: str) -> None:
        """Deallocate the VM: compute stops billing (its disk and IP don't). Shutting it down from inside would keep
        billing."""
        self._vm_action(instance_id, "deallocate")

    def start_instance(self, instance_id: str) -> None:
        self._vm_action(instance_id, "start")

    def destroy_instance(self, instance_id: str) -> bool:
        """Delete the machine's group and everything in it. `False` when it's already gone or being deleted. Callers
        confirm with `show_instance`, which is `None` from the moment Azure accepts the delete."""
        if not is_group_name(instance_id):
            return False
        group = self._get(self._group_path(instance_id), api_version=RESOURCES_API)
        if group is None or _deleting(group):
            return False
        response = self._request("DELETE", self._group_path(instance_id), api_version=RESOURCES_API, allow_404=True)
        return response.status_code not in (204, 404)

    def _vm_action(self, instance_id: str, action: str) -> None:
        if not is_group_name(instance_id):
            raise AzureRequestFailedError(
                f"no Azure machine {instance_id!r}", status_code=404, error="ResourceNotFound"
            )
        self._request("POST", f"{self._vm_path(instance_id)}/{action}", api_version=COMPUTE_API)

    # -- Account -------------------------------------------------------------------------------------

    def charges(self, since: Any, until: Any) -> list[Charge]:
        """Nothing: a sponsored subscription has no usage API (docs/compute/azure.md), so Krater's own estimate is the
        spend."""
        del since, until
        return []

    def list_ssh_keys(self) -> list[dict[str, Any]]:
        return []

    def account_credit(self) -> Decimal | None:
        """`None`: Azure has no API for a sponsorship's balance. Admins watch it in Azure's portal."""
        return None

    def _instance(
        self, group: dict[str, Any], vm: dict[str, Any] | None, deployment: dict[str, Any] | None
    ) -> AzureInstance:
        name, tags = str(group.get("name")), _tags(group)
        region = str(group.get("location") or "")
        deployment_state = vm_state = power = failure = status_msg = None
        if vm is not None:
            properties = vm.get("properties") or {}
            view_state, power = instance_view_states(properties.get("instanceView"))
            vm_state = properties.get("provisioningState") or view_state or "Unknown"
            if str(vm_state).lower().startswith("failed"):
                # The instance view has the reason: `failed/AllocationFailed`.
                failure = (view_state or "").partition("/")[2] or "Failed"
                status_msg = f"Azure couldn't start the VM ({failure})"
        elif deployment is not None:
            properties = deployment.get("properties") or {}
            deployment_state = str(properties.get("provisioningState"))
            codes = _failure_codes(properties.get("error"))
            if deployment_state in ("Failed", "Canceled"):
                failure = codes[-1] if codes else deployment_state
                status_msg = f"Azure couldn't create the VM ({' / '.join(codes) or deployment_state})"
        phase, stopping = phase_for(
            vm_provisioning=vm_state, power=power, deployment_state=deployment_state, failure=failure
        )
        if phase is Phase.GONE and status_msg is None:
            status_msg = "Azure took the Spot VM back" if deployment is not None else "the VM was never made"
        spot, size = tags.get(PRIORITY_TAG) == "spot", tags.get(SIZE_TAG)
        return AzureInstance(
            id=name,
            label=tags.get(LABEL_TAG),
            phase=phase,
            stopping=stopping,
            status=power or (deployment_state.lower() if deployment_state else None),
            status_msg=status_msg,
            no_capacity=phase is Phase.GONE and failure is not None,
            machine_id=None,
            ssh_host=None,
            ssh_port=None,
            public_ipaddr=None,
            current_hourly=self._spot_price(size, region) if spot and size else None,
            size=size,
            region=region,
            spot=spot,
            provisioning_state=vm_state,
            deployment_state=deployment_state,
        )

    def _spot_price(self, size: str, region: str) -> Decimal | None:
        """The Spot price now, or `None` when Krater can't tell: the machine then keeps its last price."""
        try:
            price = self._prices.price(size, region)
        except AzureUnavailableError:
            return None
        return price.spot if price is not None else None

    # -- HTTP ----------------------------------------------------------------------------------------

    def _access_token(self) -> str:
        if self._token is not None and self._clock() < self._token_expires_at - TOKEN_MARGIN_SECONDS:
            return self._token
        url = f"{self._login_url}/{self._credentials.tenant_id}/oauth2/v2.0/token"
        try:
            response = self._retry(
                lambda: self._http.post(
                    url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._credentials.client_id,
                        "client_secret": self._credentials.client_secret,
                        "scope": SCOPE,
                    },
                    headers={"Accept": "application/json"},
                    follow_redirects=False,
                )
            )
        except httpx.TimeoutException as exc:
            raise AzureUnavailableError("Azure sign-in timed out") from exc
        except httpx.HTTPError as exc:
            raise AzureUnavailableError(f"could not reach Azure sign-in: {type(exc).__name__}") from exc
        if response.status_code == 429:
            raise AzureRateLimitedError("Azure sign-in rate-limited Krater", retry_after=_retry_after(response))
        if response.status_code >= 500:
            raise AzureUnavailableError(f"Azure sign-in answered {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            data = {}
        token = data.get("access_token") if isinstance(data, dict) else None
        if response.status_code != 200 or not isinstance(token, str):
            # Entra's `error` (invalid_client ...) only: the description can echo request fields.
            code = data.get("error") if isinstance(data, dict) and isinstance(data.get("error"), str) else None
            raise AzureRequestFailedError(
                f"Azure refused Krater's sign-in ({response.status_code}, {code or 'no error code'})",
                status_code=response.status_code,
                error=code,
            )
        try:
            expires_in = float(data.get("expires_in", 3600))
        except (TypeError, ValueError):
            expires_in = 3600.0
        self._token = token
        self._token_expires_at = self._clock() + expires_in
        return token

    def _request(
        self,
        method: str,
        path: str,
        *,
        api_version: str,
        params: dict[str, str] | None = None,
        json: dict | None = None,
        allow_404: bool = False,
        url: str | None = None,
    ) -> httpx.Response:
        """One ARM call; `url` (a `nextLink`) replaces `path` and its query. Returns the response for any 2xx (and a
        404 with `allow_404`); raises otherwise."""
        what = f"{method} {path}"
        for attempt in range(2):
            token = self._access_token()
            send = partial(
                self._http.request,
                method,
                url if url is not None else f"{self._management_url}{path}",
                params=None if url is not None else {**(params or {}), "api-version": api_version},
                json=json,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                follow_redirects=False,
            )
            try:
                response = self._retry(send)
            except httpx.TimeoutException as exc:
                raise AzureUnavailableError(f"Azure timed out on {what}") from exc
            except httpx.HTTPError as exc:
                raise AzureUnavailableError(f"could not reach Azure for {what}: {type(exc).__name__}") from exc
            if response.status_code == 401 and attempt == 0:
                self._token = None  # expired or revoked early: sign in again, once
                continue
            break
        status = response.status_code
        if status == 429:
            raise AzureRateLimitedError(f"Azure rate-limited {what}", retry_after=_retry_after(response))
        if status >= 500:
            raise AzureUnavailableError(f"Azure answered {status} to {what}")
        if 200 <= status < 300 or (status == 404 and allow_404):
            return response
        code, message = _error(response)
        if code in IN_PROGRESS_CODES:
            raise AzureUnavailableError(f"Azure is busy with another operation for {what} ({code})")
        raise AzureRequestFailedError(
            f"Azure refused {what} ({status}, {code or 'no error code'}): {hide_logins(message)[:300]}",
            status_code=status,
            error=code,
        )

    def _get(self, path: str, *, api_version: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        """A resource, or `None` when Azure says it doesn't exist."""
        response = self._request("GET", path, api_version=api_version, params=params, allow_404=True)
        if response.status_code == 404:
            return None
        data = _json(response)
        if data is None:
            raise AzureUnavailableError(f"Azure answered GET {path} without a JSON object")
        return data

    def _pages(self, path: str, *, api_version: str, params: dict[str, str]) -> Iterator[dict[str, Any]]:
        """Every item of a list, following `nextLink`."""
        response = self._request("GET", path, api_version=api_version, params=params)
        while True:
            data = _json(response)
            if data is None:
                raise AzureUnavailableError(f"Azure answered GET {path} without a JSON object")
            for item in data.get("value") or ():
                if isinstance(item, dict):
                    yield item
            next_link = data.get("nextLink")
            if not isinstance(next_link, str) or not next_link:
                return
            if not next_link.startswith(self._management_url + "/"):
                raise AzureUnavailableError(f"Azure's nextLink for GET {path} points elsewhere")
            response = self._request("GET", path, api_version=api_version, url=next_link)


# -- Parsing -----------------------------------------------------------------------------------------------


def _json(response: httpx.Response) -> dict[str, Any] | None:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _error(response: httpx.Response) -> tuple[str | None, str]:
    """Azure's most specific error code, and its message. A deployment's preflight refusal nests the reason:
    `{"error": {"code": "InvalidTemplateDeployment", "details": [{"code": "QuotaExceeded", ...}]}}`."""
    data = _json(response) or {}
    error = data.get("error")
    if not isinstance(error, dict):
        return None, "no message"
    code = error.get("code") if isinstance(error.get("code"), str) else None
    message = error.get("message") if isinstance(error.get("message"), str) else ""
    inner = error
    while True:
        details = inner.get("details")
        first = details[0] if isinstance(details, list) and details and isinstance(details[0], dict) else None
        if first is None or not isinstance(first.get("code"), str):
            break
        inner = first
        code = first["code"]
        if isinstance(first.get("message"), str):
            message = first["message"]
    return code, message or "no message"


def _retry_after(response: httpx.Response) -> float | None:
    try:
        return float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        return None


def _deleting(group: dict[str, Any]) -> bool:
    return str((group.get("properties") or {}).get("provisioningState", "")).lower() == "deleting"


def _tags(group: dict[str, Any]) -> dict[str, str]:
    tags = group.get("tags")
    return {k: v for k, v in tags.items() if isinstance(v, str)} if isinstance(tags, dict) else {}


def _group_of(resource_id: Any) -> str | None:
    """The resource group in a resource id. Azure may change the group name's case in ids."""
    if not isinstance(resource_id, str):
        return None
    parts = resource_id.split("/")
    for i, part in enumerate(parts[:-1]):
        if part.lower() == "resourcegroups":
            return parts[i + 1]
    return None


def _failure_codes(error: Any) -> list[str]:
    """The codes of a failed deployment's error, from the outer one to the reason."""
    codes = []
    while isinstance(error, dict):
        if isinstance(error.get("code"), str):
            codes.append(error["code"])
        details = error.get("details")
        error = details[0] if isinstance(details, list) and details else None
    return codes


def _eviction_rate(text: Any) -> float | None:
    """Azure's band of evicted VMs per hour ("0-5", "20+") as a share: its middle, or its start for the open one."""
    found = re.fullmatch(r"(\d+)(?:-(\d+)|\+)%?", str(text).strip())
    if found is None:
        return None
    low, high = int(found[1]), int(found[2] or found[1])
    return (low + high) / 200


# -- Offers ------------------------------------------------------------------------------------------------


def _fits(size: skus.Size, query: OfferQuery) -> bool:
    return size.vcpus >= (query.min_cpu_cores or 0) and size.memory_gb >= (query.min_memory_gb or 0)


def _offer(size: skus.Size, region: str, price: SizePrice, disk_price: Decimal) -> Offer:
    found = offer_id(size.name, region)
    return Offer(
        id=found,
        # A size in a region, not one host (`ProviderInfo.machine_is_host`): one without capacity is left out for a
        # while by this name.
        machine_id=found,
        gpu_name=gpus.CPU,
        num_gpus=0,
        gpu_ram_mb=None,
        on_demand_price=price.on_demand,
        interruptible_price=price.spot,
        disk_price_gb_month=disk_price,
        transfer_in_microusd_per_gb=0,
        transfer_out_microusd_per_gb=EGRESS_MICROUSD_PER_GB,
        reliability=None,
        perf=None,
        location=region,
        fixed_hourly=PUBLIC_IP_HOURLY,
        cpu_cores=size.vcpus,
        memory_gb=size.memory_gb,
    )


def _capped_price(offer: Offer, query: OfferQuery) -> Decimal:
    """What `max_price_microusd` is compared with (`OfferQuery`): the interruptible price alone for an interruptible
    rental, the machine plus its disk on demand."""
    if query.rental_type == "bid":
        assert offer.interruptible_price is not None
        return offer.interruptible_price
    return offer.on_demand_price + offer.disk_hourly(query.disk_gb)
