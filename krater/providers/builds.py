"""The seam for machines that build definition files (`krater.compute.auto_build`): what Krater needs of a provider to
rent an empty VM, run one script on it and delete it. Such machines are apart from those that run jobs: other
credentials, another account, and no `ComputeInstance`."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from krater.providers.types import Instance

#: What a build machine must have. Compiling uses every core, and a build may take 3 hours.
CPU_CORES = 8
MEMORY_GB = 16
DISK_GB = 118


@dataclass(frozen=True)
class BuildOffer:
    """A machine that fits a build. Its `id` is the same for the same kind of machine from one search to the next."""

    id: str
    #: The provider may take it back at any time.
    interruptible: bool
    #: All of its price: the machine, its disk and its address.
    hourly_microusd: int
    #: What the provider charges for a GB that leaves the machine: the SIF's upload.
    transfer_microusd_per_gb: int = 0


class BuildMachines(Protocol):
    """A provider's build machines, in an account that holds nothing else. Every method raises only
    `krater.providers.errors`."""

    #: The provider's name for admins ("Azure").
    title: str
    #: What each `ref` starts with. No other machine in the account has it.
    prefix: str

    def offers(self) -> list[BuildOffer]:
        """What could be rented, cheapest first."""
        ...

    def create(self, offer: BuildOffer, ref: str, script: str) -> None:
        """Rent `offer` as the machine `ref`, which runs `script` (sh, as root) once. The script has a ticket in it, so
        it is in no log and no error. The machine must be amd64 with Ubuntu 24.04, and have no role at the provider, no
        private network and no open port."""
        ...

    def machines(self) -> list[Instance]:
        """Every machine whose name starts with `prefix`, by `ref` (`Instance.id`), also one that has ended and still
        costs something."""
        ...

    def destroy(self, ref: str) -> None:
        """Delete the machine `ref` and all that belongs to it. Safe to call on one that's gone."""
        ...


__all__ = ["CPU_CORES", "DISK_GB", "MEMORY_GB", "BuildMachines", "BuildOffer"]
