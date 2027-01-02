"""`FakeAzure`: an in-memory Azure (Entra sign-in and the Resource Manager calls `AzureClient` makes), served
through an `httpx.MockTransport`, for dev and tests.

It has one resource group (`FAKE_RESOURCE_GROUP`, or `resource_group=`), which already exists, and answers as a
service principal whose role is on that group alone: anything at the subscription's level, or on the group itself, is
refused (403). A machine is a deployment record named after its label and the parts it makes (`_Machine`).

It models what costs money to get wrong, with levers for each:

- operations that finish later: a create, a deallocate, a start and each delete take `tick()`s (the world moves only
  when a test says so; `settle()` finishes everything);
- a create that fails halfway (`fail_next_deployment`: the network stays, the VM never comes or comes up `Failed`);
- a preflight refusal, such as over a quota (`refuse_next_deployment`), nested the way ARM nests it;
- a Spot eviction (`evict`: Azure deletes the VM, its disk and its network interface; the rest stays), and the
  eviction rates Azure gives (`eviction_rates`);
- a VM delete that fails (`fail_next_delete`: the VM comes back as `Succeeded`, the listing's to delete again);
- parts in use can't be deleted (a network interface while its VM is there, a network or IP while its interface is);
- a deployment can't be deleted while it runs; `cancel` stops it;
- 429s with `Retry-After` (`throttle`), expiring tokens (`expire_tokens`).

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
from krater.azure.types import LABEL_TAG, Credentials, Names

LOGIN_HOST = "login.microsoftonline.com"
#: What Compute says when a create would go over a vCPU quota.
QUOTA_MESSAGE = "Operation could not be completed as it results in exceeding approved LowPriorityCores quota."
MANAGEMENT_HOST = "management.azure.com"

FAKE_RESOURCE_GROUP = "rg-krater-fake"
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
    disk_gb: int
    custom_data: str = field(repr=False)
    provisioning: str = "Creating"
    power: str | None = None
    #: The power state an operation under way ends in.
    target: str | None = None
    operation: _Operation | None = None


#: Each part's type, as ARM names it in ids and listings.
PART_TYPES = {
    "vm": "Microsoft.Compute/virtualMachines",
    "disk": "Microsoft.Compute/disks",
    "nic": "Microsoft.Network/networkInterfaces",
    "ip": "Microsoft.Network/publicIPAddresses",
    "nsg": "Microsoft.Network/networkSecurityGroups",
    "net": "Microsoft.Network/virtualNetworks",
}
_TYPE_PARTS = {kind.lower(): part for part, kind in PART_TYPES.items()}


@dataclass
class _Part:
    """A network part, or the disk: there, or being deleted."""

    deleting: _Operation | None = None


@dataclass
class _Machine:
    """One label's deployment record and the parts it made. `record` is `False` once the record is deleted; the
    machine is gone from `FakeAzure.machines` once nothing of it is left."""

    name: str
    location: str
    tags: dict[str, str]
    record: bool = True
    record_delete: _Operation | None = None
    deployment_state: str | None = None
    deployment: _Operation | None = None
    deployment_error: dict[str, Any] | None = None
    #: Why the deployment under way will fail, and whether ARM gives that as JSON text.
    failure: dict[str, Any] | None = None
    failure_as_text: bool = False
    #: How a failing deployment leaves the VM: absent, or present and `Failed`.
    vm_on_failure: str = "absent"
    pending_vm: dict[str, Any] | None = None
    #: A VM that Azure was already making when its deployment was cancelled, which comes anyway on the next tick.
    late_vm: dict[str, Any] | None = None
    vm: _Vm | None = None
    vm_delete: _Operation | None = None
    #: The parts other than the VM, by part name (`nic`, `ip` ...).
    parts: dict[str, _Part] = field(default_factory=dict)

    def empty(self) -> bool:
        return not self.record and self.vm is None and not self.parts and self.late_vm is None


class FakeAzure:
    """See the module docstring. `create_ticks`, `action_ticks` and `delete_ticks` set how long each kind of
    operation takes; `page_size` how many items a list returns before its `nextLink`."""

    def __init__(self, *, resource_group: str = FAKE_RESOURCE_GROUP) -> None:
        self.credentials = FAKE_CREDENTIALS
        self.resource_group = resource_group
        self.create_ticks = 2
        self.action_ticks = 1
        self.delete_ticks = 2
        self.page_size = 50
        self.token_lifetime = 3600
        #: Every label with anything left in Azure, by lower-cased label.
        self.machines: dict[str, _Machine] = {}
        self.requests: list[tuple[str, str, dict[str, str], Any]] = []
        #: Seconds on the fake's clock (`client()` reads it for tokens); move it with `advance_clock`.
        self.now = 1_000_000.0
        self._tokens: set[str] = set()
        self._token_ids = itertools.count(1)
        self.tokens_issued = 0
        self._throttle: list[float | None] = []
        self._refuse: tuple[int, str, str] | None = None
        self._fail_deployment: tuple[str, str, str, bool] | None = None
        self._fail_delete = False
        #: A cancelled deployment's VM still comes (`_Machine.late_vm`), as when Azure was already making it.
        self.vm_lands_after_cancel = False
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
            resource_group=self.resource_group,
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
            for machine in list(self.machines.values()):
                self._tick_machine(machine)
                if machine.empty():
                    del self.machines[machine.name.lower()]

    def settle(self) -> None:
        """Finish every operation under way."""
        for _ in range(100):
            if not self.pending():
                return
            self.tick()
        raise AssertionError("FakeAzure: operations never finished")

    def pending(self) -> bool:
        return any(
            m.late_vm is not None
            or m.record_delete is not None
            or m.deployment is not None
            or m.vm_delete is not None
            or (m.vm is not None and m.vm.operation is not None)
            or any(p.deleting is not None for p in m.parts.values())
            for m in self.machines.values()
        )

    def evict(self, label: str) -> None:
        """Spot takes the VM back: with eviction policy Delete, Azure deletes it with its disk and network interface
        (their delete option). The record, the IP and the network stay."""
        machine = self._machine(label)
        machine.vm = None
        machine.vm_delete = None
        machine.parts.pop("disk", None)
        machine.parts.pop("nic", None)

    def set_power(self, label: str, power: str) -> None:
        vm = self._machine(label).vm
        assert vm is not None, f"{label} has no VM"
        vm.power, vm.operation, vm.target = power, None, None

    def live(self) -> list[str]:
        """The labels whose deployment record is there: the machines Krater sees."""
        return sorted(m.name for m in self.machines.values() if m.record)

    def left(self) -> list[str]:
        """The labels with anything at all left in Azure: a record, a VM, a disk, an IP, a network ... What bills."""
        return sorted(m.name for m in self.machines.values())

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
        """The next VM delete fails: the VM comes back `Succeeded`."""
        self._fail_delete = True

    def throttle(self, times: int = 1, *, retry_after: float | None = 7) -> None:
        """The next `times` Resource Manager calls answer 429."""
        self._throttle.extend([retry_after] * times)

    def expire_tokens(self) -> None:
        """Every token issued so far stops working (as on a revoked secret, or a clock that drifted)."""
        self._tokens.clear()

    def advance_clock(self, seconds: float) -> None:
        self.now += seconds

    def make_record(self, label: str, *, state: str = "Failed", location: str = "eastus2") -> None:
        """A deployment record with nothing made, as one whose deployment failed at once."""
        self.machines[label.lower()] = _Machine(
            label, location, {LABEL_TAG: label, "krater-region": location}, deployment_state=state
        )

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
        if len(rest) < 2 or rest[0] != "resourcegroups":
            return _forbidden(method, path)  # the role is on one group, not on the subscription
        if rest[1] != self.resource_group.lower():
            return _forbidden(method, path)
        tail, names = rest[2:], parts[4:]
        if not tail:
            return _forbidden(method, path)  # nor on the group itself
        if tail == ["resources"] and method == "GET":
            return self._page(
                self._resources(expanded="provisioningstate" in query.get("$expand", "").lower()),
                query,
                f"/resourceGroups/{self.resource_group}/resources",
            )
        if tail[:3] == ["providers", "microsoft.resources", "deployments"]:
            if len(tail) == 3 and method == "GET":
                records = [self._deployment_json(m) for m in self.machines.values() if m.record]
                return self._page(
                    records, query, f"/resourceGroups/{self.resource_group}/providers/Microsoft.Resources/deployments"
                )
            if len(tail) == 4:
                return self._deployment_call(method, names[3], body)
            if len(tail) == 5 and tail[4] == "cancel" and method == "POST":
                return self._cancel(names[3])
        if len(tail) >= 4 and tail[0] == "providers":
            kind = f"{tail[1]}/{tail[2]}"
            part = _TYPE_PARTS.get(kind)
            label, _, suffix = names[3].rpartition("-")
            machine = self.machines.get(label.lower())
            if part is not None and suffix.lower() == part:
                if part == "vm":
                    return self._vm_call(method, machine, label, tail[4:], query)
                if method == "DELETE" and len(tail) == 4:
                    return self._delete_part(machine, part)
        return _error(404, "NotFound", f"{method} {path} isn't something FakeAzure serves")

    def _id(self, machine: _Machine, part: str) -> str:
        return (
            f"/subscriptions/{self.credentials.subscription_id}/resourceGroups/{self.resource_group.upper()}"
            f"/providers/{PART_TYPES[part]}/{Names(machine.name).part(part)}"
        )  # ARM may upper-case the group in ids

    def _resources(self, *, expanded: bool = False) -> list[dict[str, Any]]:
        """The group's resources, as `GET .../resources` lists them; with `$expand=provisioningState`, each says
        whether Azure is deleting it."""
        found = []
        for machine in self.machines.values():
            names = (["vm"] if machine.vm is not None else []) + list(machine.parts)
            for part in names:
                resource = {
                    "id": self._id(machine, part),
                    "name": Names(machine.name).part(part),
                    "type": PART_TYPES[part],
                    "location": machine.location,
                    "tags": {} if part == "disk" else {LABEL_TAG: machine.name},
                }
                if expanded:
                    deleting = machine.vm_delete is not None if part == "vm" else machine.parts[part].deleting
                    resource["provisioningState"] = "Deleting" if deleting else "Succeeded"
                found.append(resource)
        return found

    def _delete_part(self, machine: _Machine | None, part: str) -> httpx.Response:
        if machine is None or part not in machine.parts:
            return httpx.Response(204)
        if part == "nic" and machine.vm is not None:
            return _error(400, "NicInUse", "Network Interface is used by existing Virtual Machine.")
        if part == "disk" and machine.vm is not None:
            return _error(409, "OperationNotAllowed", "Disk is attached to VM.")
        if part in ("ip", "nsg", "net") and "nic" in machine.parts:
            return _error(400, "InUseByNetworkInterface", f"The {part} is in use by a network interface.")
        entry = machine.parts[part]
        if entry.deleting is None:
            entry.deleting = _Operation(self.delete_ticks)
        return httpx.Response(202)

    # -- Deployments -----------------------------------------------------------------------------------

    def _deployment_call(self, method: str, name: str, body: Any) -> httpx.Response:
        machine = self.machines.get(name.lower())
        if method == "GET":
            if machine is None or not machine.record:
                return _error(404, "DeploymentNotFound", f"Deployment '{name}' could not be found.")
            return httpx.Response(200, json=self._deployment_json(machine))
        if method == "DELETE":
            if machine is None or not machine.record:
                return httpx.Response(204)
            if machine.deployment is not None:
                return _error(409, "DeploymentActive", f"The deployment '{name}' is active and can't be deleted.")
            if machine.record_delete is None:
                machine.record_delete = _Operation(self.delete_ticks)
            return httpx.Response(202)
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
                        "message": f"The template deployment '{name}' is not valid according to the validation "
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
        if machine is not None and machine.record_delete is not None:
            return _error(409, "DeploymentBeingDeleted", f"The deployment '{name}' is being deleted.")
        tags = dict((body or {}).get("tags") or {})
        created = machine is None or not machine.record
        if machine is None:
            machine = self.machines[name.lower()] = _Machine(name, str(vm.get("location")), tags)
        machine.record, machine.tags = True, tags
        if machine.vm is None and machine.deployment is None:
            machine.pending_vm = {"resource": vm, "custom_data": custom}
            machine.deployment_state = "Running"
            machine.deployment_error = None
            fail = self._fail_deployment
            self._fail_deployment = None
            machine.vm_on_failure = fail[1] if fail else "absent"
            machine.deployment = _Operation(self.create_ticks, fail_code=fail[0] if fail else None)
            machine.failure = {"code": fail[0], "message": fail[2]} if fail else None
            machine.failure_as_text = bool(fail and fail[3])
        return httpx.Response(201 if created else 200, json=self._deployment_json(machine))

    def _cancel(self, name: str) -> httpx.Response:
        machine = self.machines.get(name.lower())
        if machine is None or not machine.record:
            return _error(404, "DeploymentNotFound", f"Deployment '{name}' could not be found.")
        if machine.deployment is None:
            return _error(409, "DeploymentCannotBeCancelled", "The deployment isn't running.")
        if self.vm_lands_after_cancel and machine.vm is None and machine.pending_vm is not None:
            machine.late_vm = machine.pending_vm
        machine.deployment, machine.pending_vm, machine.deployment_state = None, None, "Canceled"
        return httpx.Response(204)

    def _deployment_json(self, machine: _Machine) -> dict[str, Any]:
        # Parameters come back without the securestring values, as ARM answers.
        state = "Deleting" if machine.record_delete is not None else machine.deployment_state
        properties: dict[str, Any] = {"provisioningState": state, "mode": "Incremental"}
        if machine.deployment_error is not None:
            properties["error"] = machine.deployment_error
        return {
            "id": f"/subscriptions/{self.credentials.subscription_id}/resourceGroups/{self.resource_group}"
            f"/providers/Microsoft.Resources/deployments/{machine.name}",
            "name": machine.name,
            "tags": dict(machine.tags),
            "properties": properties,
        }

    # -- VMs -------------------------------------------------------------------------------------------

    def _vm_json(self, machine: _Machine, vm: _Vm) -> dict[str, Any]:
        statuses = [{"code": f"ProvisioningState/{vm.provisioning.lower()}"}]
        if vm.provisioning == "Failed":
            why = machine.failure or {"code": "AllocationFailed", "message": "Allocation failed."}
            statuses = [{"code": f"ProvisioningState/failed/{why['code']}", "message": why["message"]}]
        if vm.power is not None:
            statuses.append({"code": f"PowerState/{vm.power}"})
        return {
            "id": self._id(machine, "vm"),
            "name": Names(machine.name).vm,
            "location": vm.location,
            "tags": dict(vm.tags),
            "properties": {
                "provisioningState": "Deleting" if machine.vm_delete is not None else vm.provisioning,
                "hardwareProfile": {"vmSize": vm.size},
                "priority": "Spot" if vm.spot else "Regular",
                "instanceView": {"statuses": statuses},
            },
        }

    def _vm_call(
        self, method: str, machine: _Machine | None, label: str, action: list[str], query: dict[str, str]
    ) -> httpx.Response:
        vm = machine.vm if machine is not None else None
        if vm is None or machine is None:
            if method == "DELETE" and not action:
                return httpx.Response(204)
            return _error(
                404, "ResourceNotFound", f"The Resource 'Microsoft.Compute/virtualMachines/{label}-vm' was not found."
            )
        if not action and method == "GET":
            json_ = self._vm_json(machine, vm)
            if query.get("$expand") != "instanceView":
                json_["properties"].pop("instanceView")
            return httpx.Response(200, json=json_)
        if not action and method == "DELETE":
            if machine.vm_delete is None:
                machine.vm_delete = _Operation(self.delete_ticks, fail_code="Conflict" if self._fail_delete else None)
                self._fail_delete = False
            return httpx.Response(202)
        if method == "POST" and action in (["deallocate"], ["start"]):
            if vm.operation is not None or machine.vm_delete is not None:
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
            return httpx.Response(202, headers={"Azure-AsyncOperation": self._operation_url(label, action[0])})
        return _error(405, "MethodNotAllowed", f"{method} {'/'.join(action)}")

    # -- Time ------------------------------------------------------------------------------------------

    def _tick_machine(self, machine: _Machine) -> None:
        if machine.late_vm is not None:
            late, machine.late_vm = machine.late_vm, None
            machine.vm = self._new_vm(late.get("resource") or {}, late.get("custom_data", ""))
            machine.vm.provisioning, machine.vm.power = "Succeeded", "running"
            for part in ("nsg", "net", "ip", "nic", "disk"):
                machine.parts.setdefault(part, _Part())
        if machine.record_delete is not None:
            machine.record_delete.ticks -= 1
            if machine.record_delete.ticks <= 0:
                machine.record, machine.record_delete = False, None
        for name, part in list(machine.parts.items()):
            if part.deleting is not None:
                part.deleting.ticks -= 1
                if part.deleting.ticks <= 0:
                    del machine.parts[name]
        if machine.vm_delete is not None:
            machine.vm_delete.ticks -= 1
            if machine.vm_delete.ticks <= 0:
                if machine.vm_delete.fail_code is not None:
                    machine.vm_delete = None  # the VM stays, `Succeeded`
                    if machine.vm is not None:
                        machine.vm.provisioning = "Succeeded"
                else:
                    machine.vm, machine.vm_delete = None, None
                    machine.parts.pop("disk", None)  # their delete option
                    machine.parts.pop("nic", None)
            return
        if machine.deployment is not None:
            operation = machine.deployment
            operation.ticks -= 1
            pending = machine.pending_vm or {}
            resource = pending.get("resource") or {}
            for part in ("nsg", "net", "ip", "nic"):
                machine.parts.setdefault(part, _Part())
            if (
                operation.ticks > 0
                and machine.vm is None
                and (operation.fail_code is None or machine.vm_on_failure == "failed")
            ):
                machine.vm = self._new_vm(resource, pending.get("custom_data", ""))
                machine.parts.setdefault("disk", _Part())
            if operation.ticks <= 0:
                machine.deployment = None
                machine.pending_vm = None
                if operation.fail_code is not None:
                    machine.deployment_state = "Failed"
                    detail = machine.failure
                    if machine.failure_as_text:
                        detail = {"code": "Conflict", "message": json.dumps({"error": machine.failure}, indent=2)}
                    machine.deployment_error = {
                        "code": "DeploymentFailed",
                        "message": "At least one resource deployment operation failed.",
                        "details": [detail],
                    }
                    if machine.vm_on_failure == "failed":
                        if machine.vm is None:
                            machine.vm = self._new_vm(resource, pending.get("custom_data", ""))
                            machine.parts.setdefault("disk", _Part())
                        machine.vm.provisioning, machine.vm.power = "Failed", None
                    else:
                        machine.vm = None
                        machine.parts.pop("disk", None)
                else:
                    if machine.vm is None:
                        machine.vm = self._new_vm(resource, pending.get("custom_data", ""))
                        machine.parts.setdefault("disk", _Part())
                    machine.vm.provisioning, machine.vm.power = "Succeeded", "running"
                    machine.deployment_state = "Succeeded"
            return
        vm = machine.vm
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
            disk_gb=((properties.get("storageProfile") or {}).get("osDisk") or {}).get("diskSizeGB"),
            custom_data=custom_data,
            provisioning="Creating",
            power="starting",
        )

    # -- Helpers ---------------------------------------------------------------------------------------

    def _machine(self, label: str) -> _Machine:
        return self.machines[label.lower()]

    def vm(self, label: str) -> _Vm | None:
        return self._machine(label).vm

    def _operation_url(self, label: str, kind: str) -> str:
        return (
            f"https://{MANAGEMENT_HOST}/subscriptions/{self.credentials.subscription_id}/providers/"
            f"Microsoft.Resources/operations/{label}-{kind}?api-version=2021-04-01"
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


def _forbidden(method: str, path: str) -> httpx.Response:
    return _error(
        403,
        "AuthorizationFailed",
        f"The client does not have authorization to perform {method} over scope '{path}' or the scope is invalid.",
    )
