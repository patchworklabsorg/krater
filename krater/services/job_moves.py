"""Asking for a running job to move to another machine, and stopping that (docs/compute/scheduler.md, "Moving a job by
hand"). The scheduler does the move (`krater.compute.moves`).

Who may cancel a job may move it. An admin who isn't on the team gives a reason, which the team reads. Only an admin may
name the machine: members never see a partner's machines, so nothing here writes a machine's name anywhere but in the
audit event and the move's own row."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import moves, preparing
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeMove,
    PartnerMachine,
)
from krater.models.compute_move import MOVE_SWITCHING, MOVE_WAITING
from krater.partner.room import could_run
from krater.services import compute_files, compute_halt, compute_jobs
from krater.services.actor import Actor
from krater.services.compute_files import JobFile
from krater.services.compute_jobs import can_launch_for
from krater.services.errors import ConfirmationRequired, InvalidState, NotAllowed, ValidationFailed
from krater.storage import ObjectStore, StorageError

#: Said with every move: Krater stores outputs only when the command ends, so no upload before a move has them.
OUTPUTS_NOTE = (
    "What it wrote to its outputs folder so far isn't stored yet and is lost: the command starts again on the other "
    "machine, from the newest checkpoint."
)


def may_move(actor: Actor, job: ComputeJob) -> bool:
    return actor.is_admin or can_launch_for(actor, job.project)


def why_not(job: ComputeJob) -> str | None:
    """Why `job` can't move now, or None. Nothing here changes by asking again later but its state."""
    if job.kind is not ComputeJobKind.JOB:
        return "Only a batch job moves while it runs."
    if job.cluster_id is not None:
        return (
            "A job on several machines can't be moved by hand: its machines work together. Krater replaces a machine "
            "that it loses."
        )
    provider = providers.info(job.provider)
    if provider is None or not provider.moves_jobs:
        title = provider.title if provider is not None else job.provider
        return f"Jobs on {title} can't be moved by hand: Krater can't hold another machine there before this one stops."
    if job.smoke_minutes:
        return "A smoke test is over in minutes: cancel it and run it again instead."
    if job.state is not ComputeJobState.RUNNING:
        return f"Only a running job can be moved, and this one is {job.state.value}."
    row = _machine(job)
    if row is None or row.state is not ComputeInstanceState.RUNNING or row.runner_starts < 1:
        return "Its machine is still starting. Move it once its command runs."
    phase = (row.last_heartbeat or {}).get("phase")
    if phase == "saving":
        return "Its command has ended and its results are being stored."
    if phase is None or preparing.command_since(job) is None:
        return "It still gets its files. Move it once its command runs."
    if row.destroy_requested_at is not None or row.make_room_at is not None or row.stop_requested_at is not None:
        return "Its machine is about to stop already. The job goes on elsewhere by itself."
    return None


def _machine(job: ComputeJob) -> ComputeInstance | None:
    live = [row for row in job.instances if row.is_live]
    return live[-1] if live else None


def stored_files(store: ObjectStore, actor: Actor, job: ComputeJob) -> list[JobFile] | None:
    """What `loss` asks for. None when the storage doesn't answer, and for someone who may not read the files (nor
    move the job, which `move` tells them)."""
    try:
        return compute_files.list_files(store, actor, job=job)
    except (StorageError, NotAllowed):
        return None


def loss(
    job: ComputeJob, files: list[JobFile] | None, *, now: datetime, gap_minutes: float | None = None
) -> str | None:
    """What a move now could cost beside a few minutes, in words, or None when a recent checkpoint is stored. `files`:
    the job's stored files; None when the storage didn't say. `gap_minutes`: the job's own usual gap between saves
    (`krater.compute.save_rhythm`)."""
    if files is None:
        return "Krater couldn't look at the job's stored checkpoints, so it can't say what a move would lose."
    fresh = compute_files.checkpoint_freshness(
        files,
        every_minutes=job.checkpoint_upload_minutes or compute_jobs.DEFAULT_CHECKPOINT_UPLOAD_MINUTES,
        running_since=preparing.command_since(job),
        now=now,
        gap_minutes=gap_minutes,
    )
    if fresh["newest"] is None:
        return (
            "This job has never stored a checkpoint. If it doesn't write one before it moves, it starts again from the "
            "beginning and all its work so far is lost."
        )
    if fresh["overdue"]:
        return (
            f"This job's last stored checkpoint is {_ago(fresh['minutes_ago'])} old. If it hasn't written a newer one, "
            "all its work since then is lost."
        )
    return None


def _ago(minutes: int) -> str:
    if minutes < 120:
        return f"{minutes} minutes"
    return f"{minutes // 60} hours" if minutes < 48 * 60 else f"{minutes // (24 * 60)} days"


def machines(session: Session, job: ComputeJob) -> list[str]:
    """The machines that an admin can choose from: those that could run the job if they were free. For admins only."""
    if job.provider != "partner":
        return []
    here = _machine(job)
    stmt = sa.select(PartnerMachine).where(PartnerMachine.available, PartnerMachine.trusted)
    return sorted(
        machine.name
        for machine in session.scalars(stmt)
        if (here is None or machine.name != here.provider_machine_id) and could_run(machine, job)
    )


def move(
    session: Session,
    actor: Actor,
    *,
    job: ComputeJob,
    files: list[JobFile] | None,
    now: datetime,
    reason: str | None = None,
    wait: bool = False,
    machine: str | None = None,
    confirm_loss: bool = False,
) -> ComputeMove:
    """Ask for `job` to move. With `wait` it moves once a machine is free; without, only if one is free now."""
    if not may_move(actor, job):
        raise NotAllowed("Only the project's team or an admin can move this job.")
    machine = (machine or "").strip() or None
    if machine is not None and not actor.is_admin:
        raise NotAllowed("Only an admin can choose the machine.")
    reason = compute_jobs.override_reason(actor, job, reason)
    compute_jobs._lock_job(session, job)
    session.expire(job, ["instances"])
    if moves.of_job(session, job.id) is not None:
        raise InvalidState("The job is already moving.")
    refused = why_not(job)
    if refused is not None:
        raise InvalidState(refused)
    compute_halt.require_running(session)
    if machine is not None and machine not in machines(session, job):
        raise ValidationFailed({"machine": "The job can't run on that machine, or it isn't in use now."})
    lost = loss(job, files, now=now)
    if lost is not None and not confirm_loss:
        raise ConfirmationRequired(f"{lost} {OUTPUTS_NOTE}")
    row = _machine(job)
    found = ComputeMove(
        job_id=job.id,
        from_instance_id=row.id,
        requested_by_id=actor.user.id,
        requested_at=now,
        by_admin=actor.is_admin,
        waits=wait,
        state=MOVE_WAITING,
        chosen_machine=machine,
    )
    session.add(found)
    session.flush()
    job.state_reason = moves.LOOKING_WORDS
    because = f" Reason: {reason}" if reason else ""
    when = ", once one is free" if wait else ""
    session.add(
        ComputeEvent(
            job_id=job.id,
            instance_id=row.id,
            kind="move_requested",
            message=f"Move to another machine{when}: asked by {compute_jobs._who(actor, job)}.{because}",
            payload={"by": str(actor.user.id), "move_id": str(found.id)},
            at=now,
        )
    )
    compute_jobs._record_override(session, actor, job, "move", reason, machine=machine, wait=wait)
    session.flush()
    return found


def stop(session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str | None = None) -> None:
    """Take a move back while the job still runs on its old machine."""
    if not may_move(actor, job):
        raise NotAllowed("Only the project's team or an admin can stop this move.")
    reason = compute_jobs.override_reason(actor, job, reason)
    compute_jobs._lock_job(session, job)  # the scheduler takes the same lock before each step
    found = moves.of_job(session, job.id)
    if found is None:
        raise InvalidState("The job isn't moving.")
    session.refresh(found)
    session.refresh(found.from_instance)
    if found.state == MOVE_SWITCHING:
        raise InvalidState("The job has left its machine already. It goes on from its checkpoints on another one.")
    because = f", with the reason: {reason}" if reason else ""
    by = compute_jobs._who(actor, job)
    moves.call_off(session, found, f"stopped by {by}{because}", now=now, by=str(actor.user.id))
    compute_jobs._record_override(session, actor, job, "stay", reason)
    session.flush()


__all__ = ["OUTPUTS_NOTE", "loss", "machines", "may_move", "move", "stop", "stored_files", "why_not"]
