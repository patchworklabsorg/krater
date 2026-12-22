"""Which SIF file a job runs, on a provider that runs SIF files (`ProviderInfo.runs_sif`), and what a project's SIFs
take in storage."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeJob, DefinitionBuild, DefinitionFile, ImageCopy, ImageImport


@dataclass(frozen=True)
class Sif:
    """A SIF in the store for job images, and the sha256 and size of exactly that file."""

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


def built(session: Session, project_id: uuid.UUID) -> list[int]:
    """The size of each SIF in storage that was built from a definition file of the project, with uploads that are still
    coming. They are under `images/`, so the listing of the project's files (`stored_usage`) doesn't have them. They
    count when somebody chooses to store more: a new build, or a member's upload. A running job's uploads never fail
    because of them (`runner_api._QuotaUsage`)."""
    # A file that was deleted keeps its size, and not its key (`krater.compute.image_cleanup`).
    size = sa.case(
        (DefinitionBuild.sif_key.is_not(None), DefinitionBuild.sif_bytes), else_=DefinitionBuild.upload_bytes
    )
    found = sa.select(size).join(DefinitionFile).where(DefinitionFile.project_id == project_id, size.is_not(None))
    return [int(each) for each in session.scalars(found)]


def imported(session: Session, project_id: uuid.UUID) -> list[int]:
    """The size of each SIF and each private copy (`krater.compute.image_copy`) that Krater made from an image of the
    project's jobs. In no quota: the team doesn't choose them. Copies share layers, so a layer counts once."""
    found = sa.select(ImageImport.sif_bytes).where(
        ImageImport.project_id == project_id, ImageImport.sif_key.is_not(None)
    )
    sizes = [int(each) for each in session.scalars(found)]
    seen: set[str] = set()
    copies = sa.select(ImageCopy).where(ImageCopy.project_id == project_id).order_by(ImageCopy.created_at)
    for copy in session.scalars(copies):
        if copy.ready:
            sizes.append(sum(size for digest, size in (copy.blobs or {}).items() if digest not in seen))
            seen.update(copy.blobs or {})
    return sizes
