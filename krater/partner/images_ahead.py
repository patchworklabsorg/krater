"""A waiting job's image comes to a partner machine before the job does (docs/compute/clusters.md, "The image in
advance"). One machine gets it (`krater.partner.ahead`), also for a cluster, and none when one that could run the job
has it.
"""

from __future__ import annotations

from datetime import datetime
from functools import partial

import sqlalchemy as sa
from sqlalchemy.orm import Session, selectinload

from krater import providers
from krater.compute import sif
from krater.models import ComputeJob, ComputeJobState, PartnerMachine
from krater.partner import ahead
from krater.partner.client import could_run
from krater.services import job_models, provider_settings, queue_priority

#: Of the queue, a machine looks at the first jobs, and at the images of this many that it could run.
IMAGES = 2
JOBS = 50


def for_machine(session: Session, machine: PartnerMachine, *, now: datetime) -> list[sif.Sif]:
    """The images that `machine` should download now, first in line first. A job that waits for something else than a
    machine, such as budget, counts too: that may end sooner than a download. Notes on the jobs that this machine gets
    them."""
    waiting = (
        sa.select(ComputeJob)
        .where(
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.provider == "partner",
            # One for each cluster. A machine that replaces a lost one is among the cluster's spares.
            sa.func.coalesce(ComputeJob.cluster_number, 1) == 1,
        )
        .order_by(*queue_priority.order())
        .limit(JOBS)
        # Not joined: the jobs keep these options, and a later refresh of one can't lock a row with an outer join.
        .options(
            selectinload(ComputeJob.definition_build),
            selectinload(ComputeJob.sif_upload),
            selectinload(ComputeJob.image_import),
        )
    )
    info = providers.registered()["partner"]
    images: dict[str, sif.Sif] = {}
    mine: dict[str, list[ComputeJob]] = {}  # the jobs with the image that could run here
    coming: dict[str, set[str]] = {}  # where the image goes for some job
    for job in session.scalars(waiting):
        image = sif.for_job(job)
        if image is None:
            continue
        if job.image_ahead_on is not None:
            coming.setdefault(image.sha256, set()).add(job.image_ahead_on)
        if image.sha256 not in mine and len(mine) == IMAGES:
            continue
        if not could_run(machine, job) or not provider_settings.allows(session, job.project, info):
            continue
        if not _clusters_off(session, job):
            images[image.sha256] = image
            mine.setdefault(image.sha256, []).append(job)
    machines = ahead.Machines(session, now=now)
    found = []
    for sha256, jobs in mine.items():
        if sha256 in machine.images:
            continue
        having = machines.with_image(sha256)
        for job in jobs:
            if having & machines.able(job, ahead.IMAGE).keys():
                continue
            kept = partial(job_models.machines_that_kept, session, job, now=now)
            if machines.image_goes_to(job, machine, coming=coming.get(sha256, ()), kept=kept):
                if ahead.note(session, job, "image_ahead_on", machine):
                    found.append(images[sha256])
                break
    return found


def _clusters_off(session: Session, job: ComputeJob) -> bool:
    if job.cluster is None:
        return False
    most = provider_settings.max_cluster_machines(session, job.provider)
    return most is None or job.cluster.machines > most


__all__ = ["for_machine"]
