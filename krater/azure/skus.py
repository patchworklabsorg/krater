"""The Azure VM sizes Krater rents: machines with no GPU, in three general-purpose AMD series.

Cores and memory are from Microsoft's size pages (docs/compute/azure.md, "Sizes"). Several series, so that a size with
no Spot capacity, or with many evictions, has others to take its place. The v6 series have no SCSI controller and no
generation 1: their VMs name the NVMe controller, and Krater's image is a generation 2 one.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Size:
    #: Azure's size name (`Standard_D4als_v6`), the `armSkuName` of the Retail Prices API.
    name: str
    vcpus: int
    memory_gb: int
    #: Its disks are NVMe only.
    nvme: bool


#: vCPUs of each series' sizes: `Standard_D<vCPUs><series>`.
_VCPUS = (2, 4, 8, 16, 32, 48, 64, 96)

#: Each series' memory per vCPU in GB, and whether its disks are NVMe only.
SERIES = {"als_v6": (2, True), "as_v6": (4, True), "as_v5": (4, False)}

SIZES: tuple[Size, ...] = tuple(
    Size(f"Standard_D{vcpus}{series}", vcpus, vcpus * gb_per_vcpu, nvme)
    for series, (gb_per_vcpu, nvme) in SERIES.items()
    for vcpus in _VCPUS
)

_BY_NAME = {size.name.lower(): size for size in SIZES}


def size(name: str) -> Size | None:
    """The size called `name` (Azure's names are case-insensitive), or `None` for one Krater doesn't rent."""
    return _BY_NAME.get(name.lower())
