"""`FakeAzure`: an in-memory Azure (Entra sign-in and the Resource Manager calls `AzureClient` makes), served
through an `httpx.MockTransport`, for dev and tests.

It models what costs money to get wrong, with levers for each:

- operations that finish later: a create, a deallocate, a start and a group delete each take `tick()`s (the world
  moves only when a test says so; `settle()` finishes everything);
- a create that fails halfway (`fail_next_deployment`: the group and its network stay, the VM never comes or comes
  up `Failed`);
- a preflight refusal, such as over a quota (`refuse_next_deployment`), nested the way ARM nests it;
- a Spot eviction (`evict`: Azure deletes the VM, the group stays), and the eviction rates Azure gives
  (`eviction_rates`);
- a delete that fails (`fail_next_delete`: the group comes back as `Succeeded`, the sweep's to find again);
- 429s with `Retry-After` (`throttle`), an operation already under way (`busy`), expiring tokens (`expire_tokens`).

Every request is kept in `requests` (method, path, query, JSON body) for request-shape tests. Paths are matched
case-insensitively, as ARM does.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx

from krater.azure.client import AzureClient
from krater.azure.prices import SizePrice, StaticPrices
from krater.azure.types import LABEL_TAG, Credentials

LOGIN_HOST = "login.microsoftonline.com"
#: What Compute says when a create would go over a vCPU quota.
QUOTA_MESSAGE = "Operation could not be completed as it results in exceeding approved LowPriorityCores quota."
MANAGEMENT_HOST = "management.azure.com"

FAKE_CREDENTIALS = Credentials(
    tenant_id="00000000-0000-0000-0000-00000000a2e0",
    client_id="00000000-0000-0000-0000-00000000c11e",
    client_secret="fake-azure-secret-9b8a7c",
    subscription_id="00000000-0000-0000-0000-0000000005b5",
)

#: Prices the fake and dev mode offer: eastus2's of 2026-12-23 (docs/compute/azure.md). westus2's are made up, dearer.
FAKE_REGIONS = ("eastus2", "westus2")
_EASTUS2 = {
    "Standard_D2als_v6": ("0.0804", "0.014858"),
    "Standard_D4als_v6": ("0.161", "0.029753"),
    "Standard_D8als_v6": ("0.322", "0.059506"),
    "Standard_D16als_v6": ("0.643", "0.118826"),
    "Standard_D4as_v6": ("0.182", "0.033634"),
    "Standard_D8as_v5": ("0.344", "0.063674"),
    "Standard_D32as_v5": ("1.376", None),
}


def fake_prices() -> StaticPrices:
    prices = {}
    for size, (on_demand, spot) in _EASTUS2.items():
        for region, factor in (("eastus2", Decimal(1)), ("westus2", Decimal("1.1"))):
            prices[(size, region)] = SizePrice(
                on_demand=(Decimal(on_demand) * factor).quantize(Decimal("0.000001")),
                spot=None if spot is None else (Decimal(spot) * factor).quantize(Decimal("0.000001")),
            )
    return StaticPrices(prices)


@dataclass
class _Operation:
    """Work under way on a resource, done after `ticks` more ticks."""

    ticks: int
    fail_code: str | None = None


@dataclass
class _Vm:
    size: str
    location: str
    tags: dict[str, str]
    spot: bool
    max_price: Any
    disk_gb: int
    custom_data: str = field(repr=False)
    provisioning: str = "Creating"
    power: str | None = None
    #: The power state an operation under way ends in.
    target: str | None = None
    operation: _Operation | None = None


@dataclass
class _Group:
    name: str
    location: str
    tags: dict[str, str]
    state: str = "Succeeded"
    delete: _Operation | None = None
    deployment_state: str | None = None
    deployment: _Operation | None = None
    deployment_error: dict[str, Any] | None = None
    #: Why the deployment under way will fail, and whether ARM gives that as JSON text.
    failure: dict[str, Any] | None = None
    failure_as_text: bool = False
    #: How a failing deployment leaves the VM: absent, or present and `Failed`.
    vm_on_failure: str = "absent"
    pending_vm: dict[str, Any] | None = None
    vm: _Vm | None = None


class FakeAzure:
    """See the module docstring. `create_ticks`, `action_ticks` and `delete_ticks` set how long each kind of
    operation takes; `page_size` how many items a list returns before its `nextLink`."""

    def __init__(
        self,
        *,
        credentials: Credentials = FAKE_CREDENTIALS,
        create_ticks: int = 2,
        action_ticks: int = 1,
        delete_ticks: int = 2,
        page_size: int = 50,
        token_lifetime: int = 3600,
    ) -> None:
        self.credentials = credentials
        self.create_ticks = create_ticks
        self.action_ticks = action_ticks
        self.delete_ticks = delete_ticks
        self.page_size = page_size
        self.token_lifetime = token_lifetime
        self.groups: dict[str, _Group] = {}
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        #: Seconds on the fake's clock (`client()` reads it for tokens); move it with `advance_clock`.
        self.now = 1_000_000.0
        self._tokens: set[str] = set()
        self._token_ids = itertools.count(1)
        self.tokens_issued = 0
        self._throttle: list[float | None] = []
        self._busy = 0
        self._refuse: tuple[int, str, str] | None = None
        self._fail_deployment: tuple[str, str, str, bool] | None = None
        self._fail_delete = False
        #: What Azure Resource Graph says of evictions: `{(size, region): "5-10"}`.
        self.eviction_rates: dict[tuple[str, str], str] = {}

    # -- Building a client ------------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def client(
        self,
        *,
        regions: tuple[str, ...] = FAKE_REGIONS,
        prices: Any = None,
        transport: httpx.BaseTransport | None = None,
    ) -> AzureClient:
        """A real `AzureClient` served by this fake; `transport` wraps `handle` (a test's timeouts, say)."""
        return AzureClient(
            self.credentials,
            regions=regions,
            prices=prices if prices is not None else fake_prices(),
            http_client=httpx.Client(transport=transport if transport is not None else self.transport()),
            clock=lambda: self.now,
            sleep=lambda seconds: None,
        )

    # -- Levers --------------------------------------------------------------------------------------

    def tick(self, times: int = 1) -> None:
        """Let operations under way move on by one step, `times` times."""
        for _ in range(times):
            for group in list(self.groups.values()):
                self._tick_group(group)

    def settle(self) -> None:
        """Finish every operation under way."""
        for _ in range(100):
            if not self.pending():
                return
            self.tick()
        raise AssertionError("FakeAzure: operations never finished")

    def pending(self) -> bool:
        return any(
            g.delete is not None or g.deployment is not None or (g.vm is not None and g.vm.operation is not None)
            for g in self.groups.values()
        )

    def evict(self, group: str) -> None:
        """Spot takes the VM back: with eviction policy Delete, Azure deletes it. The group, IP and network stay."""
        self._group(group).vm = None

    def set_power(self, group: str, power: str) -> None:
        vm = self._group(group).vm
        assert vm is not None, f"{group} has no VM"
        vm.power, vm.operation, vm.target = power, None, None

    def fail_next_deployment(
        self,
        code: str = "AllocationFailed",
        message: str = "Allocation failed.",
        *,
        vm: str = "absent",
        as_text: bool = False,
    ) -> None:
        """The next create is accepted, then fails: the VM never comes (`vm="absent"`) or comes up `Failed`. With
        `as_text`, the reason is JSON text in the message of a `Conflict`."""
        assert vm in ("absent", "failed")
        self._fail_deployment = (code, vm, message, as_text)

    def refuse_next_deployment(
        self,
        code: str = "QuotaExceeded",
        message: str = QUOTA_MESSAGE,
    ) -> None:
        """The next deployment is refused at preflight (400 `InvalidTemplateDeployment`, the reason nested)."""
        self._refuse = (400, code, message)

    def fail_next_delete(self) -> None:
        """The next group delete fails partway: the VM is deleted, the group comes back `Succeeded`."""
        self._fail_delete = True

    def throttle(self, times: int = 1, *, retry_after: float | None = 7) -> None:
        """The next `times` Resource Manager calls answer 429."""
        self._throttle.extend([retry_after] * times)

    def busy(self, times: int = 1) -> None:
        """The next `times` Resource Manager calls answer 409 `AnotherOperationInProgress`."""
        self._busy += times

    def expire_tokens(self) -> None:
        """Every token issued so far stops working (as on a revoked secret, or a clock that drifted)."""
        self._tokens.clear()

    def advance_clock(self, seconds: float) -> None:
        self.now += seconds

    def make_group(self, name: str, *, label: str | None = None, location: str = "eastus2") -> None:
        """A group with no deployment, as one left by a create whose deployment never reached Azure."""
        self.groups[name.lower()] = _Group(name, location, {LABEL_TAG: label or name})

    # -- Serving ---------------------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == LOGIN_HOST:
            return self._sign_in(request)
        if request.url.host != MANAGEMENT_HOST:
            return httpx.Response(404, json={"error": {"code": "NotFound", "message": "unknown host"}})
        body = json.loads(request.content) if request.content else None
        query = {k: v[-1] for k, v in parse_qs(request.url.query.decode()).items()}
        self.requests.append((request.method, request.url.path, query, body))
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or auth.removeprefix("Bearer ") not in self._tokens:
            return _error(
                401, "ExpiredAuthenticationToken", "The access token expiry UTC time is earlier than current UTC time."
            )
        if self._throttle:
            retry_after = self._throttle.pop(0)
            headers = {} if retry_after is None else {"Retry-After": str(int(retry_after))}
            return httpx.Response(
                429, headers=headers, json={"error": {"code": "TooManyRequests", "message": "Throttled"}}
            )
        if self._busy:
            self._busy -= 1
            return _error(409, "AnotherOperationInProgress", "Another operation on this resource is in progress.")
        if query.get("api-version") is None:
            return _error(400, "MissingApiVersionParameter", "The api-version query parameter is required.")
        return self._route(request.method, request.url.path, query, body)

    def _sign_in(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[-1] for k, v in parse_qs(request.content.decode()).items()}
        if not request.url.path.startswith(f"/{self.credentials.tenant_id}/oauth2/v2.0/token"):
            return httpx.Response(400, json={"error": "invalid_tenant"})
        if (
            form.get("grant_type") != "client_credentials"
            or form.get("client_id") != self.credentials.client_id
            or form.get("client_secret") != self.credentials.client_secret
        ):
            return httpx.Response(401, json={"error": "invalid_client", "error_description": "AADSTS7000215"})
        if form.get("scope") != "https://management.azure.com/.default":
            return httpx.Response(400, json={"error": "invalid_scope"})
        token = f"fake-azure-token-{next(self._token_ids)}"
        self._tokens.add(token)
        self.tokens_issued += 1
        return httpx.Response(
            200, json={"token_type": "Bearer", "expires_in": self.token_lifetime, "access_token": token}
        )

    def _route(self, method: str, path: str, query: dict[str, str], body: Any) -> httpx.Response:
        if method == "POST" and path == "/providers/Microsoft.ResourceGraph/resources":
            rows = [{"size": s.lower(), "location": r, "rate": v} for (s, r), v in self.eviction_rates.items()]
            return httpx.Response(200, json={"count": len(rows), "resultTruncated": "false", "data": rows})
        parts = [p for p in path.split("/") if p]
        low = [p.lower() for p in parts]
        if len(low) < 2 or low[0] != "subscriptions" or parts[1] != self.credentials.subscription_id:
            return _error(404, "SubscriptionNotFound", "The subscription could not be found.")
        rest = low[2:]
        if rest == ["resourcegroups"] and method == "GET":
            return self._list_groups(query)
        if rest == ["providers", "microsoft.compute", "virtualmachines"] and method == "GET":
            return self._list_vms(query)
        if len(rest) >= 2 and rest[0] == "resourcegroups":
            name = parts[3]
            tail = rest[2:]
            if not tail:
                return self._group_call(method, name, body)
            group = self.groups.get(name.lower())
            if group is None or group.state == "Deleting" and method != "GET":
                return _error(404, "ResourceGroupNotFound", f"Resource group '{name}' could not be found.")
            if tail == ["providers", "microsoft.resources", "deployments", "krater"]:
                return self._deployment_call(method, group, body)
            if tail[:4] == ["providers", "microsoft.compute", "virtualmachines", "vm"]:
                return self._vm_call(method, group, tail[4:], query)
        return _error(404, "NotFound", f"{method} {path} isn't something FakeAzure serves")

    # -- Groups ----------------------------------------------------------------------------------------

    def _group_json(self, group: _Group) -> dict[str, Any]:
        return {
            "id": f"/subscriptions/{self.credentials.subscription_id}/resourceGroups/{group.name}",
            "name": group.name,
            "type": "Microsoft.Resources/resourceGroups",
            "location": group.location,
            "tags": dict(group.tags),
            "properties": {"provisioningState": group.state},
        }

    def _group_call(self, method: str, name: str, body: Any) -> httpx.Response:
        group = self.groups.get(name.lower())
        if method == "PUT":
            if group is not None and group.state == "Deleting":
                return _error(
                    409, "ResourceGroupBeingDeleted", f"The resource group '{name}' is in deprovisioning state."
                )
            location = (body or {}).get("location")
            if not isinstance(location, str):
                return _error(400, "LocationRequired", "The location property is required for this definition.")
            created = group is None
            if created:
                group = self.groups[name.lower()] = _Group(name, location, {})
            group.tags = dict((body or {}).get("tags") or {})
            return httpx.Response(201 if created else 200, json=self._group_json(group))
        if group is None:
            return _error(404, "ResourceGroupNotFound", f"Resource group '{name}' could not be found.")
        if method == "GET":
            return httpx.Response(200, json=self._group_json(group))
        if method == "DELETE":
            if group.delete is None:
                group.state = "Deleting"
                group.delete = _Operation(self.delete_ticks, fail_code="Conflict" if self._fail_delete else None)
                self._fail_delete = False
            return httpx.Response(202, headers={"Location": self._operation_url(group.name, "delete")})
        return _error(405, "MethodNotAllowed", method)

    def _list_groups(self, query: dict[str, str]) -> httpx.Response:
        wanted_tag = None
        expression = query.get("$filter")
        if expression:
            # Only the filter Krater sends: `tagName eq '<tag>'`.
            prefix = "tagName eq '"
            assert expression.startswith(prefix) and expression.endswith("'"), expression
            wanted_tag = expression[len(prefix) : -1]
        groups = [self._group_json(g) for g in self.groups.values() if wanted_tag is None or wanted_tag in g.tags]
        return self._page(groups, query, "/resourcegroups")

    # -- Deployments -----------------------------------------------------------------------------------

    def _deployment_call(self, method: str, group: _Group, body: Any) -> httpx.Response:
        if method == "GET":
            if group.deployment_state is None:
                return _error(404, "DeploymentNotFound", "Deployment 'krater' could not be found.")
            return httpx.Response(200, json=self._deployment_json(group))
        if method != "PUT":
            return _error(405, "MethodNotAllowed", method)
        if self._refuse is not None:
            status, code, message = self._refuse
            self._refuse = None
            return httpx.Response(
                status,
                json={
                    "error": {
                        "code": "InvalidTemplateDeployment",
                        "message": "The template deployment 'krater' is not valid according to the validation "
                        "procedure.",
                        "details": [{"code": code, "message": message}],
                    }
                },
            )
        properties = (body or {}).get("properties") or {}
        resources = (properties.get("template") or {}).get("resources") or []
        vm = next((r for r in resources if r.get("type") == "Microsoft.Compute/virtualMachines"), None)
        if properties.get("mode") != "Incremental" or vm is None:
            return _error(400, "InvalidTemplate", "FakeAzure expects an incremental deployment with one VM")
        custom = ((properties.get("parameters") or {}).get("customData") or {}).get("value")
        if not isinstance(custom, str):
            return _error(400, "InvalidTemplate", "customData parameter missing")
        if group.vm is None:
            group.pending_vm = {"resource": vm, "custom_data": custom}
            group.deployment_state = "Running"
            group.deployment_error = None
            fail = self._fail_deployment
            self._fail_deployment = None
            group.vm_on_failure = fail[1] if fail else "absent"
            group.deployment = _Operation(self.create_ticks, fail_code=fail[0] if fail else None)
            group.failure = {"code": fail[0], "message": fail[2]} if fail else None
            group.failure_as_text = bool(fail and fail[3])
        return httpx.Response(201, json=self._deployment_json(group))

    def _deployment_json(self, group: _Group) -> dict[str, Any]:
        # Parameters come back without the securestring values, as ARM answers.
        properties: dict[str, Any] = {"provisioningState": group.deployment_state, "mode": "Incremental"}
        if group.deployment_error is not None:
            properties["error"] = group.deployment_error
        return {"name": "krater", "properties": properties}

    # -- VMs -------------------------------------------------------------------------------------------

    def _vm_json(self, group: _Group, vm: _Vm, *, status_only: bool = False) -> dict[str, Any]:
        statuses = [{"code": f"ProvisioningState/{vm.provisioning.lower()}"}]
        if vm.provisioning == "Failed":
            why = group.failure or {"code": "AllocationFailed", "message": "Allocation failed."}
            statuses = [{"code": f"ProvisioningState/failed/{why['code']}", "message": why["message"]}]
        if vm.power is not None:
            statuses.append({"code": f"PowerState/{vm.power}"})
        view = {"statuses": statuses}
        resource_id = (
            f"/subscriptions/{self.credentials.subscription_id}/resourceGroups/{group.name.upper()}"
            "/providers/Microsoft.Compute/virtualMachines/vm"
        )  # ARM may upper-case the group in ids
        if status_only:
            return {"id": resource_id, "name": "vm", "properties": {"instanceView": view}}
        return {
            "id": resource_id,
            "name": "vm",
            "location": vm.location,
            "tags": dict(vm.tags),
            "properties": {
                "provisioningState": vm.provisioning,
                "hardwareProfile": {"vmSize": vm.size},
                "priority": "Spot" if vm.spot else "Regular",
                "instanceView": view,
            },
        }

    def _vm_call(self, method: str, group: _Group, action: list[str], query: dict[str, str]) -> httpx.Response:
        vm = group.vm
        if vm is None:
            return _error(404, "ResourceNotFound", "The Resource 'Microsoft.Compute/virtualMachines/vm' was not found.")
        if not action and method == "GET":
            if query.get("$expand") == "instanceView":
                return httpx.Response(200, json=self._vm_json(group, vm))
            json_ = self._vm_json(group, vm)
            json_["properties"].pop("instanceView")
            return httpx.Response(200, json=json_)
        if method == "POST" and action in (["deallocate"], ["start"]):
            if vm.operation is not None:
                return _error(
                    409, "AnotherOperationInProgress", "Operation is not allowed while another is in progress."
                )
            if action == ["deallocate"]:
                vm.power, vm.target = "deallocating", "deallocated"
            else:
                if vm.power == "running":
                    return httpx.Response(200)
                vm.power, vm.target = "starting", "running"
            vm.operation = _Operation(self.action_ticks)
            return httpx.Response(202, headers={"Azure-AsyncOperation": self._operation_url(group.name, action[0])})
        return _error(405, "MethodNotAllowed", f"{method} {'/'.join(action)}")

    def _list_vms(self, query: dict[str, str]) -> httpx.Response:
        status_only = query.get("statusOnly") == "true"
        vms = [self._vm_json(g, g.vm, status_only=status_only) for g in self.groups.values() if g.vm is not None]
        return self._page(vms, query, "/providers/Microsoft.Compute/virtualMachines")

    # -- Time ------------------------------------------------------------------------------------------

    def _tick_group(self, group: _Group) -> None:
        if group.delete is not None:
            group.delete.ticks -= 1
            if group.delete.ticks <= 0:
                if group.delete.fail_code is not None:
                    group.state, group.delete, group.vm = "Succeeded", None, None  # the VM went, the group stayed
                else:
                    del self.groups[group.name.lower()]
                return
        if group.deployment is not None:
            operation = group.deployment
            operation.ticks -= 1
            pending = group.pending_vm or {}
            resource = pending.get("resource") or {}
            if (
                operation.ticks > 0
                and group.vm is None
                and (operation.fail_code is None or group.vm_on_failure == "failed")
            ):
                group.vm = self._new_vm(resource, pending.get("custom_data", ""))
            if operation.ticks <= 0:
                group.deployment = None
                group.pending_vm = None
                if operation.fail_code is not None:
                    group.deployment_state = "Failed"
                    detail = group.failure
                    if group.failure_as_text:
                        detail = {"code": "Conflict", "message": json.dumps({"error": group.failure}, indent=2)}
                    group.deployment_error = {
                        "code": "DeploymentFailed",
                        "message": "At least one resource deployment operation failed.",
                        "details": [detail],
                    }
                    if group.vm_on_failure == "failed":
                        if group.vm is None:
                            group.vm = self._new_vm(resource, pending.get("custom_data", ""))
                        group.vm.provisioning, group.vm.power = "Failed", None
                    else:
                        group.vm = None
                else:
                    if group.vm is None:
                        group.vm = self._new_vm(resource, pending.get("custom_data", ""))
                    group.vm.provisioning, group.vm.power = "Succeeded", "running"
                    group.deployment_state = "Succeeded"
            return
        vm = group.vm
        if vm is not None and vm.operation is not None:
            vm.operation.ticks -= 1
            if vm.operation.ticks <= 0:
                vm.power, vm.target, vm.operation = vm.target, None, None

    def _new_vm(self, resource: dict[str, Any], custom_data: str) -> _Vm:
        properties = resource.get("properties") or {}
        return _Vm(
            size=str((properties.get("hardwareProfile") or {}).get("vmSize")),
            location=str(resource.get("location")),
            tags=dict(resource.get("tags") or {}),
            spot=properties.get("priority") == "Spot",
            max_price=(properties.get("billingProfile") or {}).get("maxPrice"),
            disk_gb=((properties.get("storageProfile") or {}).get("osDisk") or {}).get("diskSizeGB"),
            custom_data=custom_data,
            provisioning="Creating",
            power="starting",
        )

    # -- Helpers ---------------------------------------------------------------------------------------

    def _group(self, name: str) -> _Group:
        return self.groups[name.lower()]

    def vm(self, group: str) -> _Vm | None:
        return self._group(group).vm

    def _operation_url(self, group: str, kind: str) -> str:
        return (
            f"https://{MANAGEMENT_HOST}/subscriptions/{self.credentials.subscription_id}/providers/"
            f"Microsoft.Resources/operations/{group}-{kind}?api-version=2021-04-01"
        )

    def _page(self, items: list[dict[str, Any]], query: dict[str, str], path: str) -> httpx.Response:
        start = int(query.get("$skiptoken", "0"))
        page = items[start : start + self.page_size]
        body: dict[str, Any] = {"value": page}
        if start + self.page_size < len(items):
            rest = {k: v for k, v in query.items() if k != "$skiptoken"}
            rest["$skiptoken"] = str(start + self.page_size)
            encoded = str(httpx.QueryParams(rest))
            body["nextLink"] = (
                f"https://{MANAGEMENT_HOST}/subscriptions/{self.credentials.subscription_id}{path}?{encoded}"
            )
        return httpx.Response(200, json=body)


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": message}})
