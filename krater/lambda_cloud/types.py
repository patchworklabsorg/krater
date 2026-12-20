"""Lambda's shapes in Krater's terms: instance types as offers, the launch request, machines and their phases
(docs/compute/lambda.md).

A machine is one Lambda instance. Krater's label is its `name` (at most 64 characters) and also a `krater-label` tag,
so a launch whose answer was lost is found by label.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from krater.providers import gpus
from krater.providers.phase import Phase
from krater.providers.types import Instance, Offer

LABEL_TAG = "krater-label"
#: Lambda's longest instance name.
MAX_NAME = 64
#: The newest CUDA Krater assumes the default image's driver runs. **Assumed**, not documented: Lambda doesn't
#: publish the Lambda Stack image's driver (docs/compute/lambda.md, "Still open"). Lower than it may be, so a job
#: built for a newer CUDA waits for Vast rather than failing on Lambda.
IMAGE_CUDA = 12.4


def offer_id(instance_type: str, region: str) -> str:
    """An offer is an instance type in a region: `gpu_1x_a10@us-east-1`."""
    return f"{instance_type}@{region}"


def parse_offer_id(value: str) -> tuple[str, str]:
    instance_type, sep, region = value.partition("@")
    if not sep or not instance_type or not region or "@" in region:
        raise ValueError(f"not a Lambda offer id: {value!r}")
    return instance_type, region


# -- GPU names ---------------------------------------------------------------------------------------------------

#: Lambda's `gpu_description` ("A100 (40 GB SXM4)", "H100 (80 GB PCIe)") is a model, a memory size and sometimes a form
#: factor.
_DESCRIPTION = re.compile(r"^\s*(?P<model>[^()]+?)\s*\(\s*(?P<memory>\d+)\s*GB(?:\s+(?P<form>[^)]+?))?\s*\)\s*$", re.I)

#: Models whose canonical name depends on the form factor: `(model, form prefix) -> canonical`. No form: the family.
_BY_FORM = {
    ("a100", "sxm"): "A100 SXM4",
    ("a100", "pcie"): "A100 PCIE",
    ("h100", "sxm"): "H100 SXM",
    ("h100", "pcie"): "H100 PCIE",
    ("h100", "nvl"): "H100 NVL",
}
#: Lambda's short names that the catalog's normalization doesn't already match.
_ALIASES = {"a6000": "RTX A6000", "rtx6000": "Q RTX 6000", "quadrortx6000": "Q RTX 6000"}


def canonical_gpu(description: str) -> tuple[str, int] | None:
    """`(canonical GPU name, memory MB)` for a `gpu_description`, or `None` for one Krater can't name (its type is
    then left out of searches, and logged)."""
    match = _DESCRIPTION.match(description or "")
    if match is None:
        return None
    model = match["model"].strip()
    key = re.sub(r"^(nvidia\s+)?(tesla\s+)?", "", model.lower()).replace(" ", "").replace("-", "")
    form = (match["form"] or "").strip().lower()
    memory_mb = int(match["memory"]) * 1024
    if key in ("a100", "h100"):
        for (name, prefix), canonical in _BY_FORM.items():
            if name == key and form.startswith(prefix):
                return canonical, memory_mb
        return ("A100" if key == "a100" else "H100"), memory_mb
    name = _ALIASES.get(key) or gpus.canonical(model)
    return (name, memory_mb) if name is not None else None


# -- Instance types ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class InstanceType:
    """One entry of `GET /api/v1/instance-types`: what it is, what it costs, where it has capacity now."""

    name: str
    description: str
    gpu_description: str
    price_cents_per_hour: int
    vcpus: int
    memory_gib: int
    storage_gib: int
    gpus: int
    architecture: str
    regions: tuple[str, ...]

    @classmethod
    def from_json(cls, name: str, item: dict[str, Any]) -> InstanceType:
        found = item.get("instance_type") or {}
        specs = found.get("specs") or {}
        regions = tuple(
            r["name"]
            for r in item.get("regions_with_capacity_available") or ()
            if isinstance(r, dict) and isinstance(r.get("name"), str)
        )
        return cls(
            name=str(found.get("name") or name),
            description=str(found.get("description") or ""),
            gpu_description=str(found.get("gpu_description") or ""),
            price_cents_per_hour=int(found.get("price_cents_per_hour") or 0),
            vcpus=int(specs.get("vcpus") or 0),
            memory_gib=int(specs.get("memory_gib") or 0),
            storage_gib=int(specs.get("storage_gib") or 0),
            gpus=int(specs.get("gpus") or 0),
            architecture=str(found.get("architecture") or "x86_64"),
            regions=regions,
        )

    @property
    def hourly(self) -> Decimal:
        """The whole machine's price per hour, in dollars."""
        return Decimal(self.price_cents_per_hour) / 100

    def offer(self, region: str, gpu_name: str, gpu_ram_mb: int | None) -> Offer:
        """The type in `region`, priced in Krater's terms: on demand only, disk included (so it costs nothing extra),
        and no charge for data in or out."""
        return Offer(
            id=offer_id(self.name, region),
            machine_id=None,
            gpu_name=gpu_name,
            num_gpus=self.gpus,
            gpu_ram_mb=gpu_ram_mb,
            on_demand_price=self.hourly,
            interruptible_price=None,
            disk_price_gb_month=Decimal(0),
            transfer_in_microusd_per_gb=0,
            transfer_out_microusd_per_gb=0,
            reliability=None,
            perf=None,
            location=region,
            cpu_cores=self.vcpus,
            memory_gb=float(self.memory_gib),
        )


# -- Launching ---------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchRequest:
    """Lambda's launch request for one machine (the package that registers Lambda builds it from a `Launch`). The
    type and region come from the offer id, the SSH key from the client's settings. `user_data` (plain-text
    cloud-init, at most 1 MB) carries the runner's environment, so it is never in a repr, a str or a log line."""

    label: str
    user_data: str = field(repr=False)
    #: An image `{"family": ...}` or `{"id": ...}`; `None` for Lambda's default (the latest Lambda Stack).
    image: dict[str, str] | None = None
    #: Firewall rulesets to attach, by id (they must be in the instance's region).
    firewall_ruleset_ids: tuple[str, ...] = ()

    def __str__(self) -> str:
        return repr(self)


#: Most `user_data` Lambda takes.
MAX_USER_DATA = 1_000_000


def launch_body(request: LaunchRequest, *, instance_type: str, region: str, ssh_key_name: str) -> dict[str, Any]:
    if len(request.label) > MAX_NAME or not request.label:
        raise ValueError(f"a Lambda instance can't be named {request.label!r}: 1 to {MAX_NAME} characters")
    if len(request.user_data.encode()) > MAX_USER_DATA:
        raise ValueError("Lambda takes at most 1 MB of user data")
    body: dict[str, Any] = {
        "region_name": region,
        "instance_type_name": instance_type,
        "ssh_key_names": [ssh_key_name],  # Lambda requires exactly one
        "name": request.label,
        "user_data": request.user_data,
        "tags": [{"key": LABEL_TAG, "value": request.label}],
    }
    if request.image is not None:
        body["image"] = dict(request.image)
    if request.firewall_ruleset_ids:
        body["firewall_rulesets"] = [{"id": ruleset} for ruleset in request.firewall_ruleset_ids]
    return body


# -- Machines ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class LambdaInstance(Instance):
    """A machine as Lambda reports it. `status` is Lambda's own (`booting`, `active` ...)."""

    instance_type: str | None = None
    region: str | None = None


#: Lambda's statuses (`InstanceStatus`) to phases. `terminating` and `terminated` never reach here: the client
#: treats them as gone (`None`), as Vast's destroyed instances vanish.
#: - `booting` isn't billed yet (billing starts once health checks pass).
#: - `unhealthy`: Lambda still means it to run, but it isn't healthy. INTERRUPTED: the scheduler waits on it as on an
#:   interrupted machine, and its heartbeat timeout ends it if it never comes back. Whether Lambda bills it is open.
#: - `preempted`: Lambda took it back. GONE, so the job queues again.
_PHASES = {
    "booting": Phase.PROVISIONING,
    "active": Phase.RUNNING,
    "unhealthy": Phase.INTERRUPTED,
    "preempted": Phase.GONE,
}
#: Statuses Krater treats as already destroyed.
ENDED = frozenset({"terminating", "terminated"})


def phase_for(status: str | None) -> Phase:
    """An unknown status is PROVISIONING: not billed as running, not ended, and the start timeout ends it if it
    never runs."""
    return _PHASES.get((status or "").lower(), Phase.PROVISIONING)


def instance_from_json(data: dict[str, Any]) -> LambdaInstance:
    status = data.get("status") if isinstance(data.get("status"), str) else None
    tags = {t.get("key"): t.get("value") for t in data.get("tags") or () if isinstance(t, dict)}
    label = tags.get(LABEL_TAG) if isinstance(tags.get(LABEL_TAG), str) else None
    if label is None and isinstance(data.get("name"), str):
        label = data["name"]
    region = data.get("region")
    instance_type = data.get("instance_type")
    return LambdaInstance(
        id=str(data.get("id")),
        label=label,
        phase=phase_for(status),
        stopping=False,
        status=status,
        status_msg="Lambda took the machine back (preempted)" if status == "preempted" else None,
        machine_id=None,
        ssh_host=None,
        ssh_port=None,
        public_ipaddr=data.get("ip") if isinstance(data.get("ip"), str) else None,
        instance_type=instance_type.get("name") if isinstance(instance_type, dict) else None,
        region=region.get("name") if isinstance(region, dict) else None,
    )
