"""A waiting job's model comes to a partner machine before the job does (docs/compute/models.md, "While a job waits").

One machine gets it, not each that the job could run on: a model is large, and all machines share one way to the
storage. That is the machine with free GPUs first, going by the longest that its jobs may still run. The scheduler then
prefers it (`job_models.machines_that_kept`), but no job waits for it.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import ComputeInstance, ComputeJob, ComputeJobState, PartnerAssignment, PartnerMachine
from krater.models.stored_model import MODEL_READY, StoredModel
from krater.partner import model_sharing
from krater.partner.client import AGENT_FRESH, could_run
from krater.services import job_models, provider_settings, queue_priority, smoke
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
    for job in session.scalars(waiting):
        if job.model.in_parts and not in_parts:
            continue
        if not could_run(machine, job) or not provider_settings.allows(session, job.project, info):
            continue
        if not _is_for(session, job, machine, now):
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


def _is_for(session: Session, job: ComputeJob, machine: PartnerMachine, now: datetime) -> bool:
    if job.model_ahead_on == machine.name:
        return True
    machines = [
        each
        for each in session.scalars(
            sa.select(PartnerMachine).where(
                PartnerMachine.available,
                PartnerMachine.lend_kind.is_(None),
                PartnerMachine.trusted,
                PartnerMachine.last_seen_at >= now - AGENT_FRESH,
            )
        )
        if could_run(each, job)
    ]
    names = {each.name for each in machines}
    if job.model_ahead_on in names or names & job_models.machines_that_kept(session, job, now=now):
        return False
    ends = _ends(session, [each.id for each in machines], now)
    first = min(machines, key=lambda each: (_free_at(each, job.num_gpus, ends.get(each.id, []), now), each.name))
    if first.id != machine.id:
        return False
    # Never waits for a lock: a pass that holds the job may be waiting for this machine's row.
    free = sa.select(ComputeJob.id).where(ComputeJob.id == job.id).with_for_update(skip_locked=True)
    if session.scalar(free) is None:
        return False
    job.model_ahead_on = machine.name
    return True


def _ends(session: Session, machine_ids: list[uuid.UUID], now: datetime) -> dict[uuid.UUID, list[tuple[datetime, int]]]:
    """When the jobs on the machines end at the latest, and how many GPUs each has."""
    rows = session.execute(
        sa.select(PartnerAssignment.machine_id, PartnerAssignment.gpu_indexes, ComputeInstance)
        .outerjoin(ComputeInstance, ComputeInstance.label == PartnerAssignment.label)
        .where(PartnerAssignment.machine_id.in_(machine_ids), PartnerAssignment.released_at.is_(None))
    )
    found: dict[uuid.UUID, list[tuple[datetime, int]]] = {}
    for machine_id, indexes, instance in rows:
        left = timedelta()
        if instance is not None:
            left = timedelta(minutes=smoke.runtime_cap_minutes(instance.job), seconds=-instance.run_seconds)
        found.setdefault(machine_id, []).append((now + max(left, timedelta()), len(indexes or ())))
    return found


def _free_at(machine: PartnerMachine, gpus: int, ends: list[tuple[datetime, int]], now: datetime) -> datetime:
    free, at = machine.num_gpus - sum(count for _, count in ends), now
    for end, count in sorted(ends):
        if free >= gpus:
            break
        free, at = free + count, end
    return at


__all__ = ["for_machine"]
