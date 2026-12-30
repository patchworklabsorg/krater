"""A waiting job's model comes to a partner machine before the job does (docs/compute/models.md, "While a job waits").

One machine gets it (`krater.partner.ahead`), and the scheduler then prefers that one (`job_models.machines_that_kept`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from functools import partial
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import ComputeJob, ComputeJobState, PartnerMachine
from krater.models.stored_model import MODEL_READY, StoredModel
from krater.partner import model_sharing
from krater.partner.ahead import Machines, note
from krater.partner.client import could_run
from krater.services import job_models, provider_settings, queue_priority
from krater.storage import ObjectStore

logger = logging.getLogger(__name__)

#: How many of the next jobs in line are looked at.
JOBS = 10


def for_machine(
    session: Session, store: ObjectStore, machine: PartnerMachine, *, now: datetime, in_parts: bool = True
) -> dict[str, Any] | None:
    """The model that `machine` should download now, with addresses that last an hour. Notes on the job that this
    machine gets it. `in_parts`: its agent can get a model that is stored in parts."""
    waiting = (
        sa.select(ComputeJob)
        .join(StoredModel, StoredModel.id == ComputeJob.model_id)
        .where(
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.provider == "partner",
            ComputeJob.num_gpus <= machine.num_gpus,
            # Which layers a machine gets isn't known before the cluster has its machines. The others of a cluster get
            # the whole model from its first machine.
            ComputeJob.model_split.is_(False),
            sa.func.coalesce(ComputeJob.cluster_number, 1) == 1,
            StoredModel.state == MODEL_READY,
        )
        .order_by(*queue_priority.order())
        .limit(JOBS)
    )
    info = providers.registered()["partner"]
    machines = Machines(session, now=now)
    for job in session.scalars(waiting):
        if job.model.in_parts and not in_parts:
            continue
        if not could_run(machine, job) or not provider_settings.allows(session, job.project, info):
            continue
        kept = partial(job_models.machines_that_kept, session, job, now=now)
        if not machines.model_goes_to(job, machine, kept=kept) or not note(session, job, "model_ahead_on", machine):
            continue
        try:
            links = job_models.links(store, job.model)
        except Exception as exc:  # noqa: BLE001 - the poll also says what to stop: storage must not break it
            logger.error("krater.partner: %s: no links to a model in advance (%s)", machine.name, type(exc).__name__)
            return None
        return {
            "id": str(job.model_id),
            "project": str(job.project_id),
            "shares": model_sharing.shares(session, machine, job.model),
            "public": job.model.repo is not None,
            **links,
        }
    return None


__all__ = ["for_machine"]
