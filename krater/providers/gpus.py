"""The GPU models Krater knows, by one canonical name each.

A job names GPU models (`ComputeJob.gpu_names`), and every provider names them its own way: Vast says `RTX 4090`,
SkyPilot's price catalog `RTX4090`, Azure a VM size, HTCondor `GPUs_DeviceName`. The canonical names are Vast's own
spellings, so every job and price sample already stored keeps meaning the same thing. Each provider's package maps its
own naming to these (`canonical`), and says which it has (`ProviderInfo.gpu_names`).

`memory_gb` is `None` for a model sold in more than one size (an A100 has 40 or 80 GB): a job that needs memory says
so with `min_gpu_ram_gb`, and the provider filters on what each machine reports.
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
    memory_gb: int | None
    #: Other names for it that the normalization below doesn't already match.
    aliases: tuple[str, ...] = ()
    #: For a family name (`A100`, as SkyPilot's catalog uses it), the models it covers.
    variants: tuple[str, ...] = ()


MODELS: tuple[GpuModel, ...] = (
    GpuModel("RTX 3060", 12),
    GpuModel("RTX 3070", 8),
    GpuModel("RTX 3080", 10),
    GpuModel("RTX 3090", 24),
    GpuModel("RTX 4060", 8),
    GpuModel("RTX 4060 Ti", None),
    GpuModel("RTX 4070", 12),
    GpuModel("RTX 4080", 16),
    GpuModel("RTX 4090", 24),
    GpuModel("RTX 5060 Ti", None),
    GpuModel("RTX 5070", 12),
    GpuModel("RTX 5070 Ti", 16),
    GpuModel("RTX 5080", 16),
    GpuModel("RTX 5090", 32),
    GpuModel("RTX A4000", 16),
    GpuModel("RTX A5000", 24),
    GpuModel("RTX A6000", 48),
    GpuModel("RTX 5880Ada", 48),
    GpuModel("RTX 6000Ada", 48),
    GpuModel("RTX PRO 6000 WS", 96),
    GpuModel("Tesla T4", 16, aliases=("T4",)),
    GpuModel("Tesla V100", None, aliases=("V100",)),
    GpuModel("A10", 24),
    GpuModel("L4", 24),
    GpuModel("L40", 48),
    GpuModel("L40S", 48),
    GpuModel("A100 PCIE", None),
    GpuModel("A100 SXM4", None),
    GpuModel("A100", None, variants=("A100 PCIE", "A100 SXM4")),
    GpuModel("H100 PCIE", 80),
    GpuModel("H100 SXM", 80),
    GpuModel("H100 NVL", 94),
    GpuModel("H100", 80, variants=("H100 PCIE", "H100 SXM", "H100 NVL")),
    GpuModel("H200", 141),
    GpuModel("B200", 180),
    GpuModel("B300", 288),
    GpuModel("Q RTX 6000", 24, aliases=("Quadro RTX 6000",)),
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
