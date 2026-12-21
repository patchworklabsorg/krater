"""Which SIF file a job runs, on a provider that runs SIF files (`ProviderInfo.runs_sif`)."""

from __future__ import annotations

from dataclasses import dataclass

from krater.models import ComputeJob


@dataclass(frozen=True)
class Sif:
    """A SIF in the compute bucket, and the sha256 and size of exactly that file."""

    key: str
    sha256: str
    bytes: int


def for_job(job: ComputeJob) -> Sif | None:
    """`job`'s ready SIF: built from the team's definition file (`krater.compute.definition_build`) or from its image
    (`krater.compute.image_import`). None for a job that runs its image as named, or while the SIF isn't ready."""
    source = job.definition_build or job.image_import
    if source is None or not source.ready:
        return None
    return Sif(key=source.sif_key, sha256=source.sif_sha256, bytes=source.sif_bytes)
