"""An admin's changed copy of a team's job: the way to help a team whose job is stuck, without joining the team.

A job that asks for more machines than there are, or too much disk, waits for ever, and nobody can change it in place.
An admin queues a copy of it that asks for something else, and the old one is cancelled in the same transaction if it
still waits. If the copy is refused, the old job stays as it was.

- **Who.** An admin who isn't on the team or invited to it (`teams.has_conflict`): they start a job like any member. It
  doesn't make the admin a conflicted reviewer: it is the team's own work, on the team's budget. Reviewers can't.
- **What may change.** The number of machines, the disk, the max runtime and the commands. The rest is the old job's,
  also what it runs in. The copy gets the project's secrets, as every job of the project does.
- **What still holds.** All that `compute_jobs.queue_jobs` checks: budget, caps, funding holds, verification, provider
  permissions, file approval. An admin's copy only skips the question of who asks.
- **Whose job it is.** The one's who queued the old one (or the lead's, if they left the team), so that Krater's notices
  about it reach the team. The history and the audit event name the admin.
- **What the team sees.** The reason, in both jobs' history and in the project's channel (the routers post it). They can
  cancel the copy like any job of theirs.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy.orm import Session

from krater.models import (
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
)
from krater.registry import Registry
from krater.services import audit, compute_jobs, provider_settings, sweeps, teams
from krater.services.actor import Actor
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ConfirmationRequired, InvalidState, NotAllowed, ValidationFailed
from krater.storage import ObjectStore
from krater.weave import WeaveClient

AUDIT_COPY = "compute_job_copy"
#: The event on the copy, and the one on the job it replaces.
COPIED, REPLACED = "copied_by_admin", "replaced_by_admin"
MAX_REASON = 1000
#: What a job can be copied from: the names are the same for a cluster.
SOURCE_STATES = frozenset({"queued", "failed", "cancelled"})


class RestartRequired(ConfirmationRequired):
    """The old job ran before, and the copy would do its work again from the start."""


@dataclass(frozen=True)
class Changes:
    """What the copy asks for instead. `None`: as the old job."""

    machines: int | None = None
    disk_gb: int | None = None
    max_runtime_minutes: int | None = None
    command: str | None = None
    # Every machine with a command of its own, by number; empty for none.
    machine_commands: Mapping[int, str] | None = None
    # Start from the old job's checkpoints. Only for a job on one machine that has ended.
    from_checkpoints: bool = False


@dataclass(frozen=True)
class Copied:
    job: ComputeJob
    source: ComputeJob
    changed: list[str] = field(default_factory=list)
    replaced: bool = False

    @property
    def summary(self) -> str:
        """For the project's channel."""
        what = "; ".join(self.changed) or "nothing changed"
        ended = " The old job was cancelled." if self.replaced else ""
        return f"Queued a copy of {self.source.whole.name}: {what}.{ended}"


def can_copy(actor: Actor, job: ComputeJob) -> bool:
    """Whether to offer it on the job's page."""
    try:
        check(actor, job)
    except (NotAllowed, InvalidState):
        return False
    return True


def check(actor: Actor, job: ComputeJob) -> None:
    """Raise `NotAllowed` or `InvalidState` when `actor` can't copy `job` now, whatever the changes."""
    if (why := _refused(actor, job)) is not None:
        raise NotAllowed(why)
    _check_source(job)


def _refused(actor: Actor, job: ComputeJob) -> str | None:
    if not actor.is_admin:
        return "Only an admin can start a job for a team."
    if job.project.admin_test:
        return "An admin's test project runs only its own admin's jobs."
    if teams.has_conflict(job.project, actor.user.id):
        return (
            "You are on this project's team or invited to it, so this isn't yours to override: start the job as a "
            "member of the team, or ask another admin."
        )
    return None


def needs_store(job: ComputeJob, changes: Changes) -> bool:
    """Whether checking the copy takes a look at the project's stored files."""
    return bool(job.input_names or job.model_name or job.checkpoints_from or changes.from_checkpoints)


def ran_before(job: ComputeJob) -> bool:
    """Whether a command of the job may have run already, on any of its machines. A queued one may have: Krater stops
    jobs and queues them again (the stop switch, making room for a cluster)."""
    rows = job.cluster.members if job.cluster is not None else [job]
    return any(instance.runner_starts > 0 for row in rows for instance in row.instances)


def spec_of(session: Session, job: ComputeJob) -> JobSpec:
    """What `job` was queued with. Where the price is fixed, the copy pays today's."""
    command, own_commands = compute_jobs.cluster_commands(job)
    fixed = provider_settings.machine_rate(session, job.provider) is not None
    return JobSpec(
        name=job.whole.name,
        image=job.image,
        command=command,
        kind=job.kind,
        gpu_names=tuple(job.gpu_names),
        min_gpu_ram_gb=job.min_gpu_ram_gb,
        num_gpus=job.num_gpus,
        cpu_cores=job.cpu_cores,
        memory_gb=job.memory_gb,
        disk_gb=job.disk_gb,
        target_microusd=0 if fixed else job.target_microusd,
        max_microusd=0 if fixed else job.max_microusd,
        interruptible=job.interruptible,
        max_wait_minutes=job.max_wait_minutes,
        on_max_wait=job.on_max_wait,
        max_runtime_minutes=job.max_runtime_minutes,
        on_outbid=job.on_outbid,
        data_in_gb=job.data_in_gb,
        data_out_gb=job.data_out_gb,
        inputs=tuple(job.input_names or ()),
        checkpoints_from=job.checkpoints_from,
        model=job.model_name,
        split_model=job.model_split,
        smoke_minutes=job.smoke_minutes,
        checkpoint_upload_minutes=job.checkpoint_upload_minutes,
        max_spend_cents=job.whole.max_spend_cents,
        provider=job.provider,
        definition_id=job.definition_build.definition_id if job.definition_build is not None else None,
        sif_id=job.sif_upload_id,
        machines=job.machines,
        machine_commands=own_commands,
    )


def _apply(old: JobSpec, changes: Changes, source: ComputeJob) -> tuple[JobSpec, list[str]]:
    """The copy's spec, and what is different, in words. A command's text isn't among them: the jobs' pages show it."""
    machines = old.machines if changes.machines is None else changes.machines
    own = dict(old.machine_commands if changes.machine_commands is None else changes.machine_commands)
    gone = sorted(number for number in own if number > machines)
    if changes.machine_commands is None and gone:
        raise ValidationFailed(
            {
                "machine_commands": f"Machine {gone[0]} has a command of its own, and the copy has {machines} "
                f"machine{'' if machines == 1 else 's'}. Say which machines have one."
            }
        )
    if changes.machine_commands is not None and changes.command is None and source.cluster is not None:
        # Which command was the common one is a guess where no command runs on more machines than each other one.
        common = [count for _, count in Counter(row.command for row in source.cluster.members).most_common(2)]
        if len(common) == 2 and common[0] == common[1]:
            raise ValidationFailed(
                {"command": "The old job's machines ran different commands: give the one of all the others too."}
            )
    command = old.command if changes.command is None else changes.command
    own = {number: text for number, text in own.items() if text != command}
    spec = replace(
        old,
        machines=machines,
        machine_commands=own,
        command=command,
        disk_gb=old.disk_gb if changes.disk_gb is None else changes.disk_gb,
        max_runtime_minutes=old.max_runtime_minutes
        if changes.max_runtime_minutes is None
        else changes.max_runtime_minutes,
        checkpoints_from=str(source.id) if changes.from_checkpoints else old.checkpoints_from,
    )
    changed = []
    if spec.machines != old.machines:
        changed.append(f"machines {old.machines} → {spec.machines}")
    if spec.disk_gb != old.disk_gb:
        changed.append(f"disk {old.disk_gb} → {spec.disk_gb} GB")
    if spec.max_runtime_minutes != old.max_runtime_minutes:
        changed.append(f"max runtime {old.max_runtime_minutes} → {spec.max_runtime_minutes} minutes")
    if spec.command != old.command or dict(spec.machine_commands) != dict(old.machine_commands):
        changed.append("another command")
    if changes.from_checkpoints:
        changed.append("starts from the old job's checkpoints")
    return spec, changed


def _submitter(job: ComputeJob) -> uuid.UUID:
    return job.submitter_id if teams.on_team(job.project, job.submitter_id) else job.project.submitter_id


def _check_source(job: ComputeJob) -> None:
    if job.kind is ComputeJobKind.BOX:
        raise InvalidState("A box can't be copied, only a job.")
    if job.whole.state.value not in SOURCE_STATES:
        raise InvalidState(
            f"The job is {job.whole.state.value}: only one that is queued, failed or cancelled can be copied."
        )


def copy(
    session: Session,
    actor: Actor,
    *,
    job: ComputeJob,
    changes: Changes,
    reason: str,
    cap_cents: int,
    now: datetime,
    weave_client: WeaveClient,
    confirm_restart: bool = False,
    confirm_transfer_cost: bool = False,
    store: ObjectStore | None = None,
    registry: Registry | None = None,
) -> Copied:
    """Queue a copy of `job` with `changes`, and cancel `job` if it still waits. `job` may be any machine's row of a
    cluster. The caller commits, and rolls back on any error, which leaves the old job as it was. Raises
    `RestartRequired` when `job` ran before and the copy would start over, unless `confirm_restart`."""
    check(actor, job)
    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed({"reason": "A reason is required."})
    if len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON:,} characters."})
    was_queued = job.whole.state.value == "queued"
    spec, changed = _apply(spec_of(session, job), changes, job)
    if was_queued and not changed:
        raise InvalidState("Nothing to change: the job is in the queue as it is.")
    if ran_before(job) and not changes.from_checkpoints and not confirm_restart:
        raise RestartRequired(
            "The old job ran before. The copy starts from the beginning, not from the old job's checkpoints."
        )
    # Before any lock: it asks Weave and the image's registry, which can take a while.
    [copied] = compute_jobs.queue_jobs(
        session,
        actor,
        submitter_id=_submitter(job),
        project=job.project,
        spec=spec,
        sweep=sweeps.Sweep(),
        cap_cents=cap_cents,
        now=now,
        weave_client=weave_client,
        confirm_transfer_cost=confirm_transfer_cost,
        store=store,
        registry=registry,
    )
    rows = copied.cluster.members if copied.cluster is not None else [copied]
    if was_queued:
        place = _cancel_queued(session, actor, job, now=now)
        # The old job's place in the queue. The max wait is counted from there too, so not where its end would cancel
        # the copy: a stuck job has often waited for most of it.
        if spec.on_max_wait is not ComputeEscalation.CANCEL:
            for row in rows:
                row.queued_at, row.made_room_at, row.held_since = place
    for row in rows:
        row.queue_priority = job.queue_priority

    what = "; ".join(changed) or "nothing changed"
    ids = {"by": str(actor.user.id), "from": str(job.id), "to": str(copied.id)}
    message = f"Queued by an admin, as a copy of job {str(job.id)[:8]} ({what}). Reason: {reason}"
    session.add(ComputeEvent(job_id=copied.id, kind=COPIED, message=message, payload=ids, at=now))
    message = f"An admin queued a copy of it, job {str(copied.id)[:8]} ({what}). Reason: {reason}"
    page = job.cluster.members[0] if job.cluster is not None else job  # whose history is the whole job's
    session.add(ComputeEvent(job_id=page.id, kind=REPLACED, message=message, payload=ids, at=now))
    payload = {"job_id": str(copied.id), "copy_of": str(job.id), "changed": changed, "replaced": was_queued}
    audit.record(session, actor, AUDIT_COPY, project=job.project, payload=payload, reason=reason)
    session.flush()
    return Copied(job=copied, source=job, changed=changed, replaced=was_queued)


def _cancel_queued(session: Session, actor: Actor, job: ComputeJob, *, now: datetime) -> tuple:
    """Cancel the old job, unless it got a machine since it was read. Returns its place in the queue: `queued_at`,
    `made_room_at` and `held_since`."""
    if job.cluster_id is not None:
        from krater.compute import clusters

        whole = clusters.lock(session, job.cluster_id)
        waits = whole.state is ComputeClusterState.QUEUED
        first = clusters.members_of(session, whole)[0]
    else:
        session.flush()  # the re-read would drop what isn't written yet
        session.refresh(job, with_for_update=True)
        whole = first = job
        waits = job.state is ComputeJobState.QUEUED
    if not waits:
        raise InvalidState("The job isn't queued any more, so nothing was changed. Look at it again.")
    place = first.queued_at, first.made_room_at, first.held_since
    compute_jobs.cancel_job(session, actor, job=job, now=now)
    # The channel hears of the copy, which says so: no second notice that a job was cancelled.
    whole.end_notified_at = now
    return place
