"""Which queued job gets a machine first. Admins manage it, on `/admin/compute/queue` and on a project's compute page.

A job has its own priority when an admin gave it one, else its project's, else Normal. The scheduler starts queued jobs
by priority, then by how long they have waited. A job that can't start doesn't hold up the ones behind it. The priority
is read when it is needed and never copied, so a change also counts for jobs that are already queued. It stops nothing:
a running job keeps its machine whatever waits behind it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    ComputeCluster,
    ComputeEvent,
    ComputeJob,
    ComputeJobState,
    Project,
    ProjectComputeSettings,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_JOB = "compute_job_priority"
AUDIT_PROJECT = "compute_project_priority"

NORMAL = 3
#: Highest first, as pages list them.
LEVELS = {5: "Highest", 4: "High", NORMAL: "Normal", 2: "Low", 1: "Lowest"}


def expression() -> sa.ColumnElement[int]:
    """A job's priority, in a query that selects `ComputeJob`."""
    project = (
        sa.select(ProjectComputeSettings.queue_priority)
        .where(ProjectComputeSettings.project_id == ComputeJob.project_id)
        .correlate(ComputeJob)
        .scalar_subquery()
    )
    return sa.func.coalesce(ComputeJob.queue_priority, project, NORMAL)


def order() -> tuple[sa.ColumnElement, ...]:
    """The queue's order. First a cluster that lost a machine, since its other machines wait for it. Then by priority.
    With the same priority, first the jobs that Krater stopped to make room for a cluster, then the longest wait."""
    degraded = (
        sa.select(ComputeCluster.degraded_at)
        .where(ComputeCluster.id == ComputeJob.cluster_id)
        .correlate(ComputeJob)
        .scalar_subquery()
    )
    return (
        degraded.nulls_last(),
        expression().desc(),
        ComputeJob.made_room_at.nulls_last(),
        ComputeJob.queued_at,
        ComputeJob.created_at,
        ComputeJob.cluster_number,
    )


def of_project(session: Session, project: Project) -> int:
    row = session.get(ProjectComputeSettings, project.id)
    return row.queue_priority if row is not None and row.queue_priority is not None else NORMAL


def of_job(session: Session, job: ComputeJob) -> int:
    return job.queue_priority if job.queue_priority is not None else of_project(session, job.project)


def queue(session: Session) -> list[tuple[ComputeJob, int]]:
    """Every queued job with its priority, provider by provider (each has a queue of its own), first in line first. A
    cluster is one job here, by the row of its first machine that waits."""
    stmt = (
        sa.select(ComputeJob, expression())
        .where(ComputeJob.state == ComputeJobState.QUEUED)
        .order_by(ComputeJob.provider, *order())
    )
    found = {}
    for job, priority in session.execute(stmt):
        found.setdefault(job.cluster_id or job.id, (job, priority))
    return list(found.values())


def parse(raw: str) -> int | None:
    """A form's priority. Blank is `None`: no priority of its own."""
    text = raw.strip()
    if not text:
        return None
    if not text.isdecimal() or int(text) not in LEVELS:
        raise ValidationFailed({"priority": "Choose one of the priorities."})
    return int(text)


def _check(actor: Actor, priority: int | None, reason: str) -> str:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change a priority.")
    if priority is not None and priority not in LEVELS:
        raise ValidationFailed({"priority": "Choose one of the priorities."})
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    return reason.strip()


def set_for_job(session: Session, actor: Actor, job: ComputeJob, priority: int | None, *, reason: str) -> bool:
    """Give `job` a priority of its own, or (`None`) its project's again. All machines of a cluster have the same one.
    Returns whether that changed anything."""
    reason = _check(actor, priority, reason)
    if job.cluster_id is not None:
        from krater.compute import clusters

        cluster = clusters.lock(session, job.cluster_id)
        over, rows = cluster.is_final, clusters.members_of(session, cluster)
    else:
        session.refresh(job, with_for_update=True)
        over, rows = job.state in FINISHED_JOB_STATES, [job]
    if over:
        raise InvalidState(f"The job is already {job.whole.state.value}.")
    before = job.queue_priority
    if before == priority:
        return False
    was = LEVELS[of_job(session, job)]
    for row in rows:
        row.queue_priority = priority
    # Where the job's page has its history: a cluster's is its first machine's.
    message = f"Its priority was changed by an admin: {was} → {LEVELS[of_job(session, job)]}. Reason: {reason}"
    session.add(
        ComputeEvent(
            job_id=rows[0].id,
            kind="priority_changed",
            message=message,
            payload={"by": str(actor.user.id)},
            at=datetime.now(UTC),
        )
    )
    payload = {"job_id": str(job.id), "before": before, "after": priority}
    audit.record(session, actor, AUDIT_JOB, project=job.project, payload=payload, reason=reason)
    session.flush()
    return True


def set_for_project(session: Session, actor: Actor, project: Project, priority: int, *, reason: str) -> bool:
    """Set the priority of `project`'s jobs that have none of their own. Returns whether that changed anything."""
    reason = _check(actor, priority, reason)
    before = of_project(session, project)
    if before == priority:
        return False
    row = session.get(ProjectComputeSettings, project.id)
    if row is None:
        row = ProjectComputeSettings(project_id=project.id)
        session.add(row)
    row.queue_priority = priority
    row.updated_by_id = actor.user.id
    payload = {"before": before, "after": priority}
    audit.record(session, actor, AUDIT_PROJECT, project=project, payload=payload, reason=reason)
    session.flush()
    return True
