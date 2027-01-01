"""Azure's shapes in Krater's terms: credentials, the create request, machines and their phases.

Every machine of one Krater is in that Krater's **resource group**, which an admin made (`KRATER_AZURE_RESOURCE_GROUP`;
docs/compute/azure.md, "One resource group"). A machine is one **template deployment** in it, named after Krater's
label, which is the instance id Krater stores. The deployment makes the machine's own security group, network, public
IP, network interface, disk and VM, each named `<label>-<part>` (`Names`) and tagged with the label. The deployment's
tags say which label, size, region and kind (Spot or on demand) it holds, so that a listing can price it. The
deployment record is what says the machine exists: Krater deletes it last but one, after the VM, and cleans up what
is left of a machine whose record is gone (`krater.azure.client`).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from krater.azure.skus import Size
from krater.providers.phase import Phase
from krater.providers.types import Instance

#: The tag that carries Krater's label on each deployment and on every resource it makes.
LABEL_TAG = "krater-label"
SIZE_TAG = "krater-size"
REGION_TAG = "krater-region"
#: `spot` or `on-demand`.
PRIORITY_TAG = "krater-priority"

#: Krater's labels: letters, digits and dashes. 58 at most, so that `<label>-disk` and `<label>-vm` fit Azure's limits
#: (a Linux VM's name is 64 at most, a deployment's 64). Azure compares names case-insensitively.
_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,57}$")

#: What each part of a machine is called: `<label>-<part>`.
PARTS = ("vm", "nic", "ip", "net", "nsg", "disk")


def check_label(label: str) -> str:
    """`label`, which names the machine's deployment and its parts. Krater builds labels from letters, digits and
    dashes: anything else is a bug, refused before Azure sees it."""
    if not _LABEL.match(label):
        raise ValueError(f"an Azure machine can't be named {label!r}")
    return label


def is_label(name: str) -> bool:
    return bool(_LABEL.match(name))


@dataclass(frozen=True)
class Names:
    """The names of one machine's parts in the resource group."""

    label: str

    def part(self, part: str) -> str:
        return f"{self.label}-{part}"

    @property
    def vm(self) -> str:
        return self.part("vm")


def label_of(resource_name: str) -> tuple[str, str] | None:
    """`(label, part)` for the name of a machine's part (`krater-prod-0123456789ab-1-nic`), else `None`."""
    label, sep, part = resource_name.rpartition("-")
    if not sep or part.lower() not in PARTS or not is_label(label):
        return None
    return label, part.lower()


# -- Credentials -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Credentials:
    """A service principal (`KRATER_AZURE_CREDENTIALS_FILE`, JSON with these four keys) and the subscription it
    rents in. The secret never reaches a repr or a log line."""

    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)
    subscription_id: str

    @classmethod
    def from_json(cls, text: str) -> Credentials:
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("the Azure credentials file isn't a JSON object")
        values = {}
        for key in ("tenant_id", "client_id", "client_secret", "subscription_id"):
            value = data.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"the Azure credentials file has no {key}")
            values[key] = value.strip()
        return cls(**values)


# -- Offers and creating -------------------------------------------------------------------------------------------


def offer_id(size: str, region: str) -> str:
    """An offer is a size in a region: `Standard_D4als_v6@eastus2`."""
    return f"{size}@{region}"


def parse_offer_id(value: str) -> tuple[str, str]:
    size, sep, region = value.partition("@")
    if not sep or not size or not region or "@" in region:
        raise ValueError(f"not an Azure offer id: {value!r}")
    return size, region


#: Ubuntu 24.04 for generation 2 VMs, from Canonical, free. It can boot from an NVMe disk, which the v6 sizes need.
IMAGE = {"publisher": "Canonical", "offer": "ubuntu-24_04-lts", "sku": "server", "version": "latest"}
ADMIN = "krater"


@dataclass(frozen=True)
class CreateVm:
    """Azure's create request for one machine. The size and region come from the offer id. `custom_data` (the first
    boot's script, in base64) carries a token, so it is never in a repr, a str or a log line, and goes to Azure as a
    `securestring` template parameter, which the deployment never gives back."""

    label: str
    #: The disk Azure makes, in GiB: a whole tier (`prices.disk_tier`).
    disk_gb: int
    custom_data: str = field(repr=False)
    #: Azure asks for an SSH key on a Linux VM without a password. Nobody has its private half, and no rule lets a
    #: connection in.
    ssh_public_key: str = field(repr=False)
    #: A Spot VM, which Azure evicts and deletes when it needs it back. Never for its price (`template`).
    spot: bool = False


def template(request: CreateVm, *, size: Size, region: str) -> dict[str, Any]:
    """The deployment's ARM template: security group, network, public IP, network interface, VM and its disk, all
    named after the label, so a retried create converges on the same resources and two machines in one group never
    share one. The security group has only Azure's own rules, which let nothing in from the internet: the public IP is
    the VM's way out. Each machine has a network of its own, with no peering, so it can't reach another one."""
    tags = {LABEL_TAG: request.label}
    n = Names(request.label)
    nsg, net, ip, nic = n.part("nsg"), n.part("net"), n.part("ip"), n.part("nic")

    def ref(kind: str, *names: str) -> str:
        quoted = ", ".join(f"'{name}'" for name in names)
        return f"[resourceId('Microsoft.Network/{kind}', {quoted})]"

    vm_properties: dict[str, Any] = {
        "hardwareProfile": {"vmSize": size.name},
        "storageProfile": {
            "imageReference": dict(IMAGE),
            "diskControllerType": "NVMe" if size.nvme else "SCSI",
            "osDisk": {
                "name": n.part("disk"),
                "createOption": "FromImage",
                "diskSizeGB": request.disk_gb,
                "managedDisk": {"storageAccountType": "StandardSSD_LRS"},
                "deleteOption": "Delete",
            },
        },
        "osProfile": {
            "computerName": "krater",
            "adminUsername": ADMIN,
            "customData": "[parameters('customData')]",
            "linuxConfiguration": {
                "disablePasswordAuthentication": True,
                "ssh": {
                    "publicKeys": [
                        {
                            "path": f"/home/{ADMIN}/.ssh/authorized_keys",
                            "keyData": "[parameters('sshPublicKey')]",
                        }
                    ]
                },
            },
        },
        "networkProfile": {
            "networkInterfaces": [
                {
                    "id": ref("networkInterfaces", nic),
                    "properties": {"deleteOption": "Delete"},
                }
            ]
        },
    }
    if request.spot:
        vm_properties["priority"] = "Spot"
        vm_properties["evictionPolicy"] = "Delete"
        # -1: never evicted for its price, and never above the on-demand price. A limit here would end the VM at the
        # first small rise. The scheduler holds the job's own max against the price now (`Instance.current_hourly`).
        vm_properties["billingProfile"] = {"maxPrice": -1}
    vm: dict[str, Any] = {
        "type": "Microsoft.Compute/virtualMachines",
        "apiVersion": COMPUTE_API,
        "name": n.vm,
        "location": region,
        "tags": tags,
        "dependsOn": [ref("networkInterfaces", nic)],
        "properties": vm_properties,
    }
    return {
        "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#",
        "contentVersion": "1.0.0.0",
        "parameters": {"customData": {"type": "securestring"}, "sshPublicKey": {"type": "securestring"}},
        "resources": [
            {
                "type": "Microsoft.Network/networkSecurityGroups",
                "apiVersion": NETWORK_API,
                "name": nsg,
                "location": region,
                "tags": tags,
                "properties": {"securityRules": []},
            },
            {
                "type": "Microsoft.Network/virtualNetworks",
                "apiVersion": NETWORK_API,
                "name": net,
                "location": region,
                "tags": tags,
                "properties": {
                    "addressSpace": {"addressPrefixes": ["10.0.0.0/24"]},
                    "subnets": [{"name": "default", "properties": {"addressPrefix": "10.0.0.0/24"}}],
                },
            },
            {
                "type": "Microsoft.Network/publicIPAddresses",
                "apiVersion": NETWORK_API,
                "name": ip,
                "location": region,
                "tags": tags,
                "sku": {"name": "Standard"},
                "properties": {"publicIPAllocationMethod": "Static"},
            },
            {
                "type": "Microsoft.Network/networkInterfaces",
                "apiVersion": NETWORK_API,
                "name": nic,
                "location": region,
                "tags": tags,
                "dependsOn": [
                    ref("networkSecurityGroups", nsg),
                    ref("virtualNetworks", net),
                    ref("publicIPAddresses", ip),
                ],
                "properties": {
                    "networkSecurityGroup": {"id": ref("networkSecurityGroups", nsg)},
                    "ipConfigurations": [
                        {
                            "name": "ipconfig",
                            "properties": {
                                "subnet": {"id": ref("virtualNetworks/subnets", net, "default")},
                                "publicIPAddress": {"id": ref("publicIPAddresses", ip)},
                            },
                        }
                    ],
                },
            },
            vm,
        ],
    }


#: API versions Krater pins (docs/compute/azure.md, "API versions").
RESOURCES_API = "2021-04-01"
COMPUTE_API = "2024-07-01"
DISK_API = "2024-03-02"
NETWORK_API = "2024-05-01"
RESOURCE_GRAPH_API = "2024-04-01"


# -- Machines --------------------------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class AzureInstance(Instance):
    """A machine (its deployment and VM) as Azure reports it. `status` is the VM's power state (`running`,
    `deallocated` ...), or the deployment's state while there is no VM yet."""

    size: str | None = None
    region: str | None = None
    spot: bool = False
    #: The VM's `provisioningState` (`Creating`, `Succeeded`, `Failed` ...), `None` with no VM.
    provisioning_state: str | None = None
    #: The template deployment's `provisioningState`, when Krater read it.
    deployment_state: str | None = None

    def status_detail(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "status_msg": self.status_msg,
            "provisioning_state": self.provisioning_state,
            "deployment_state": self.deployment_state,
        }


#: VM power states (`PowerState/<state>` in the instance view) to phases.
#: - `stopped` is a shutdown from inside the OS: Azure keeps the hardware and **bills it**. Krater never asks for it
#:   (its stop is deallocate), so the scheduler sees a machine that isn't running and wasn't meant to stop: STOPPED,
#:   which it starts again or destroys like any stopped machine.
#: - `stopping` and `deallocating` are still running, with a stop under way.
_POWER_PHASES = {
    "starting": (Phase.PROVISIONING, False),
    "running": (Phase.RUNNING, False),
    "stopping": (Phase.RUNNING, True),
    "deallocating": (Phase.RUNNING, True),
    "stopped": (Phase.STOPPED, False),
    "deallocated": (Phase.STOPPED, False),
}

#: Deployment states that mean the VM may still appear.
DEPLOYMENT_UNDER_WAY = frozenset({"Accepted", "Running", "Created", "Creating", "Updating", "Ready", "Waiting"})


def phase_for(
    *,
    vm_provisioning: str | None,
    power: str | None,
    deployment_state: str | None,
    failed: bool = False,
    no_capacity: bool = False,
) -> tuple[Phase, bool]:
    """A machine's `(phase, stopping)`. `failed`: Azure couldn't make the VM, and `no_capacity` says it had no room.

    - Failed for want of capacity: GONE, and the caller says so (`Instance.no_capacity`).
    - Failed for another reason: STOPPED. The scheduler counts it as a machine that never started, so a request that
      Azure can never fulfil ends the job after a few tries. GONE would try again for ever.
    - No VM: PROVISIONING while the deployment is under way. GONE once it has ended (Azure deletes a Spot VM that it
      evicts), and where there never was one: the create's second call didn't reach Azure.
    - A VM with no power state yet: PROVISIONING.
    - Otherwise by power state. One Krater has never seen is PROVISIONING: neither running nor ended, and the
      scheduler's start timeout ends it if it never runs.
    """
    if failed:
        return (Phase.GONE if no_capacity else Phase.STOPPED), False
    if vm_provisioning is None:
        return (Phase.PROVISIONING if deployment_state in DEPLOYMENT_UNDER_WAY else Phase.GONE), False
    if power is None:
        return Phase.PROVISIONING, False
    return _POWER_PHASES.get(power.lower(), (Phase.PROVISIONING, False))


def instance_view_states(view: dict[str, Any] | None) -> tuple[str | None, str | None]:
    """`(provisioning, power)` from a VM's instance view `statuses` (`ProvisioningState/succeeded`,
    `PowerState/running`)."""
    provisioning = power = None
    for status in (view or {}).get("statuses") or ():
        code = status.get("code") if isinstance(status, dict) else None
        if not isinstance(code, str):
            continue
        kind, _, value = code.partition("/")
        if kind == "ProvisioningState":
            provisioning = value
        elif kind == "PowerState":
            power = value
    return provisioning, power


def failure_message(view: dict[str, Any] | None) -> str:
    """What a VM's instance view says about its failed provisioning."""
    for status in (view or {}).get("statuses") or ():
        code = status.get("code") if isinstance(status, dict) else None
        if isinstance(code, str) and code.startswith("ProvisioningState/") and isinstance(status.get("message"), str):
            return status["message"]
    return ""
