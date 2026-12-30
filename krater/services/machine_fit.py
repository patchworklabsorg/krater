"""How many machines can run a job, before it is queued and while it waits for its files (`krater.partner.fit`).

Only for a provider whose machines Krater knows one by one (`ProviderInfo.clusters`): a marketplace has no such count.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import offers, sif
from krater.config import get_settings
from krater.models import (
    ComputeCluster,
    ComputeClusterState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ImageImport,
    Project,
)
from krater.models.compute_cluster import ACTIVE_CLUSTER_STATES
from krater.partner import fit
from krater.partner.fit import Fit
from krater.partner.sites import SitesError, current
from krater.providers.types import SEARCH_RESULT_CAP, OfferQuery
from krater.services import compute_settings, provider_settings
from krater.services.job_models import GB, SPARE_DISK_GB

logger = logging.getLogger(__name__)

#: The smallest disk that a job may ask for.
SMALLEST_DISK_GB = 8


def of_spec(
    session: Session,
    project: Project,
    spec,
    *,
    own: sif.OwnSif | None,
    digest: str | None,
    image_bytes: int | None,
    files_bytes: int,
    jobs: int = 1,
    now: datetime,
) -> Fit | None:
    """For a prepared `spec` (`compute_jobs.prepare`). `own`: the team's SIF that it runs. `digest`: its image's, else.
    `image_bytes`: that image's size, which the disk that it asks for must exceed (`services.image_checks`).
    `files_bytes`: the model, inputs and checkpoints that it gets. `jobs`: how many of a sweep are queued."""
    if own is None and digest is not None:
        own = session.scalar(
            sa.select(ImageImport).where(ImageImport.project_id == project.id, ImageImport.source_digest == digest)
        )
    image = own if own is not None and own.ready else None
    return _check(
        session, project, spec, image=image, image_bytes=image_bytes, files_bytes=files_bytes, jobs=jobs, now=now
    )


def of_waiting(session: Session, job: ComputeJob, *, now: datetime) -> Fit | None:
    """For a job in the queue that waits for its model or its image. Once those are there, its reason to wait says how
    many machines lack the disk."""
    waits = (
        job.cluster.state is ComputeClusterState.QUEUED
        if job.cluster is not None
        else job.state is ComputeJobState.QUEUED
    )
    source = sif.source(job)
    comes = (job.model is not None and not job.model.ready) or (source is not None and not source.ready)
    if not (waits and comes):
        return None
    image = source if source is not None and source.ready else None
    sizes = dict(image_bytes=job.image_bytes, files_bytes=job.inputs_bytes or 0)
    return _check(session, job.project, job, image=image, **sizes, now=now)


def _check(
    session: Session,
    project: Project,
    job,
    *,
    image,
    image_bytes: int | None,
    files_bytes: int,
    jobs: int = 1,
    now: datetime,
) -> Fit | None:
    """`job`: a `ComputeJob`, or a spec of one: they name these fields the same."""
    from krater.compute.scheduler import bad_machines

    settings = get_settings()
    info = providers.info(job.provider or "")
    if info is None or not info.clusters or not settings.partner_sites_file:
        return None
    if job.kind is ComputeJobKind.BOX or job.num_gpus < 1:
        return None
    try:
        sites = current(settings.partner_sites_file)
    except SitesError as exc:
        logger.error("krater.services.machine_fit: %s", exc)
        return None
    least = max(SMALLEST_DISK_GB, math.ceil(files_bytes / GB) + SPARE_DISK_GB if files_bytes else 0)
    least = max(least, *(math.ceil(size / GB) for size in (image_bytes or 0, image.sif_bytes if image else 0)))
    return fit.check(
        session,
        sites,
        _query(session, project, job, image),
        machines=job.machines,
        jobs=jobs,
        most_at_once=_places_left(session, project, info.name, cluster=job.machines > 1) if jobs > 1 else None,
        least_disk_gb=least,
        failed_on=bad_machines(session, info, now=now).keys(),
        now=now,
    )


def _query(session: Session, project: Project, job, image) -> OfferQuery:
    """The search that the scheduler makes for it (`Scheduler._query_for`)."""
    policy = compute_settings.effective_policy(session, project)
    query = offers.shape_query(
        rental_type="bid",
        gpu_names=tuple(job.gpu_names),
        min_gpu_ram_gb=job.min_gpu_ram_gb,
        num_gpus=job.num_gpus,
        disk_gb=job.disk_gb,
        box=False,
        reliability_floor=policy.reliability_floor,
        transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
        limit=SEARCH_RESULT_CAP,
        min_cuda_major=job.min_cuda_major,
        min_cpu_cores=job.cpu_cores,
        min_memory_gb=job.memory_gb,
    )
    return sif.with_image(query, project.id, image)


def _places_left(session: Session, project: Project, provider: str, *, cluster: bool) -> int:
    """How many more jobs the project's limits let it run now. On several machines (`cluster`): one at a time."""
    from krater.services import compute_jobs

    if cluster:
        active = ComputeCluster.state.in_(ACTIVE_CLUSTER_STATES)
        left = (
            0
            if session.scalar(sa.select(ComputeCluster.id).where(ComputeCluster.project_id == project.id, active))
            else 1
        )
    else:
        policy = compute_settings.effective_policy(session, project)
        left = policy.max_machines - compute_jobs.machines_in_use(session, project)
    most = provider_settings.get(session, provider).max_concurrent_per_project
    if most is not None:
        left = min(left, most - compute_jobs.jobs_at_once(session, project.id, provider))
    return max(left, 0)


__all__ = ["Fit", "of_spec", "of_waiting"]
