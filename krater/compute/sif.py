"""Which SIF file a job runs, on a provider that runs SIF files (`ProviderInfo.runs_sif`), and what a project's SIFs
take in storage."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeJob, DefinitionBuild, DefinitionFile, ImageImport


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


def stored(session: Session, project_id: uuid.UUID) -> list[int]:
    """The size of each SIF of the project in storage, with uploads that are still coming. They are under `images/`, so
    the listing of the project's files (`stored_usage`) doesn't have them, and its storage quota adds them."""
    size = sa.func.coalesce(DefinitionBuild.sif_bytes, DefinitionBuild.upload_bytes)
    builds = sa.select(size).join(DefinitionFile).where(DefinitionFile.project_id == project_id, size.is_not(None))
    imports = sa.select(ImageImport.sif_bytes).where(
        ImageImport.project_id == project_id, ImageImport.sif_bytes.is_not(None)
    )
    return [int(each) for each in session.scalars(sa.union_all(builds, imports))]
