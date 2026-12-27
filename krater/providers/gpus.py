"""The GPU models Krater knows, by one canonical name each.

A job names GPU models (`ComputeJob.gpu_names`), and every provider names them its own way: Vast says `RTX 4090`,
SkyPilot's price catalog `RTX4090`, Azure a VM size, HTCondor `GPUs_DeviceName`. The canonical names are Vast's own
spellings, so every job and price sample already stored keeps meaning the same thing. Each provider's package maps its
own naming to these (`canonical`), and says which it has (`ProviderInfo.gpu_names`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The `gpu_name` of a CPU-only offer (`num_gpus = 0`) and of the instance row it rents: not a GPU model, and never
#: in `names()`.
CPU = "CPU"


@dataclass(frozen=True)
class GpuModel:
    name: str
    #: Other names for it that the normalization below doesn't already match.
    aliases: tuple[str, ...] = ()
    #: For a family name (`A100`, as SkyPilot's catalog uses it), the models it covers.
    variants: tuple[str, ...] = ()


MODELS: tuple[GpuModel, ...] = (
    GpuModel("RTX 3060"),
    GpuModel("RTX 3070"),
    GpuModel("RTX 3080"),
    GpuModel("RTX 3090"),
    GpuModel("RTX 4060"),
    GpuModel("RTX 4060 Ti"),
    GpuModel("RTX 4070"),
    GpuModel("RTX 4080"),
    GpuModel("RTX 4090"),
    GpuModel("RTX 5060 Ti"),
    GpuModel("RTX 5070"),
    GpuModel("RTX 5070 Ti"),
    GpuModel("RTX 5080"),
    GpuModel("RTX 5090"),
    GpuModel("RTX A4000"),
    GpuModel("RTX A5000"),
    GpuModel("RTX A6000"),
    GpuModel("RTX 5880Ada"),
    GpuModel("RTX 6000Ada"),
    GpuModel("RTX PRO 6000 WS"),
    GpuModel("Tesla T4", aliases=("T4",)),
    GpuModel("Tesla V100", aliases=("V100",)),
    GpuModel("A10"),
    GpuModel("L4"),
    GpuModel("L40"),
    GpuModel("L40S"),
    GpuModel("A100 PCIE"),
    GpuModel("A100 SXM4"),
    GpuModel("A100", variants=("A100 PCIE", "A100 SXM4")),
    GpuModel("H100 PCIE"),
    GpuModel("H100 SXM"),
    GpuModel("H100 NVL"),
    GpuModel("H100", variants=("H100 PCIE", "H100 SXM", "H100 NVL")),
    GpuModel("H200"),
    GpuModel("B200"),
    GpuModel("B300"),
    GpuModel("Q RTX 6000", aliases=("Quadro RTX 6000",)),
)


def _key(name: str) -> str:
    """Case, spaces, hyphens and a vendor prefix don't matter: `RTX6000-Ada`, `rtx 6000ada` and `NVIDIA RTX 6000 Ada`
    are one model."""
    text = name.strip().lower()
    text = re.sub(r"^(nvidia\s+)?(geforce\s+)?", "", text)
    return re.sub(r"[\s_\-]+", "", text)


_BY_KEY: dict[str, GpuModel] = {}
for _model in MODELS:
    for _name in (_model.name, *_model.aliases):
        if _key(_name) in _BY_KEY:
            raise ValueError(f"two GPU models share the name {_name!r}")
        _BY_KEY[_key(_name)] = _model


def model(name: str) -> GpuModel | None:
    """The model `name` means, or `None` for a name Krater doesn't know."""
    return _BY_KEY.get(_key(name)) if name else None


def canonical(name: str) -> str | None:
    """`name` as Krater spells it, or `None` for a name Krater doesn't know."""
    found = model(name)
    return found.name if found is not None else None


def names() -> tuple[str, ...]:
    """Every canonical name, in catalog order."""
    return tuple(m.name for m in MODELS)
