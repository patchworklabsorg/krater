"""What room a partner's machine has for one more job: its free GPUs and its disk (docs/compute/partner.md "Disk").

The search for machines, why a job waits, and the admin pages all go by this.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeJob, PartnerAssignment, PartnerMachine

#: The room (GB) that the agent keeps for an image on each free GPU (`biggestImage` in runner/agent.go).
IMAGE_ROOM_GB = 30
#: What the agent says when it gives back a job that its disk has no room for (runner/agentjob.go, runner/images.go).
NO_DISK = ("the machine's disk is almost full", "no room on the disk for the image")
#: How long a machine that said so gets no job that needs as much disk. Else it could get the same one every minute.
NO_DISK_FOR = timedelta(minutes=10)


def usable_disk_gb(machine: PartnerMachine, gpus: int) -> int | None:
    """The disk that a job on `gpus` of the machine's GPUs can have there, by the agent's last report. `None`: it didn't
    say.

    The agent takes room for an image off its free disk for each free GPU, or half of the disk where that is less, since
    each may get a job of its own (`Agent.request` in runner/agent.go). A job on several GPUs has one image, so the room
    for the others is its own. Never more than the agent then accepts: how many GPUs were free isn't in the report, and
    to count all of them only makes the result smaller. 0 stays 0: with that the agent takes no job at all."""
    said = machine.disk_free_gb
    if said is None:
        return None
    others = machine.num_gpus - gpus
    return max(said, min(said + IMAGE_ROOM_GB * (gpus - 1), 2 * said - IMAGE_ROOM_GB * (others + 1)))


class Room:
    """What disk these machines have for one more job now."""

    def __init__(self, session: Session, machines: Sequence[PartnerMachine], *, now: datetime) -> None:
        ids = [machine.id for machine in machines]
        #: The agent's free disk doesn't count yet the jobs that it hasn't picked up.
        self._staging = _disk_staging(session, ids)
        #: The smallest disk that a machine had no room for lately.
        self.refused = _disk_refused(session, ids, now)

    def disk_gb(self, machine: PartnerMachine, gpus: int) -> int | None:
        """The most that a job on `gpus` of its GPUs may ask for. `None`: the machine doesn't say."""
        usable = usable_disk_gb(machine, gpus)
        if usable is not None:
            usable = max(usable - self._staging.get(machine.id, 0), 0)
        if (refused := self.refused.get(machine.id)) is not None:
            usable = refused - 1 if usable is None else min(usable, refused - 1)
        return usable

    def fits(self, machine: PartnerMachine, gpus: int, disk_gb: int) -> bool:
        usable = self.disk_gb(machine, gpus)
        return usable is None or usable >= disk_gb


def short_of_disk(
    session: Session, machines: Sequence[PartnerMachine], *, num_gpus: int, disk_gb: int, cluster: bool, now: datetime
) -> list[tuple[PartnerMachine, int]]:
    """Of these machines, those that have the GPUs free for a job and lack only the disk, with the disk that it could
    have there. A cluster's job needs the whole machine."""
    used, room = gpus_in_use(session, [m.id for m in machines]), Room(session, machines, now=now)
    short = []
    for machine in machines:
        taken = len(used.get(machine.id, ()))
        wanted = machine.num_gpus if cluster else num_gpus
        if machine.num_gpus < num_gpus or machine.num_gpus - taken < wanted:
            continue
        if not room.fits(machine, wanted, disk_gb):
            short.append((machine, room.disk_gb(machine, wanted) or 0))
    return short


def no_disk(assignment: PartnerAssignment) -> bool:
    """Whether the machine gave the job back before it ran because its disk has no room for it."""
    return (
        assignment.agent_phase == "interrupted" and assignment.running_at is None and assignment.agent_detail in NO_DISK
    )


def _disk_refused(session: Session, machine_ids: list[uuid.UUID], now: datetime) -> dict[uuid.UUID, int]:
    """The smallest disk that each machine had no room for lately."""
    rows = session.execute(
        sa.select(PartnerAssignment.machine_id, sa.func.min(PartnerAssignment.disk_gb))
        .where(
            PartnerAssignment.machine_id.in_(machine_ids),
            PartnerAssignment.agent_phase == "interrupted",
            PartnerAssignment.running_at.is_(None),
            PartnerAssignment.agent_detail.in_(NO_DISK),
            PartnerAssignment.agent_seen_at > now - NO_DISK_FOR,
        )
        .group_by(PartnerAssignment.machine_id)
    )
    return dict(rows.all())


def _disk_staging(session: Session, machine_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    """The disk of live assignments the agent hasn't reported yet, by machine: its free disk doesn't count them."""
    if not machine_ids:
        return {}
    return dict(
        session.execute(
            sa.select(PartnerAssignment.machine_id, sa.func.sum(PartnerAssignment.disk_gb))
            .where(
                PartnerAssignment.machine_id.in_(machine_ids),
                PartnerAssignment.ended_at.is_(None),
                PartnerAssignment.agent_seen_at.is_(None),
            )
            .group_by(PartnerAssignment.machine_id)
        ).all()
    )


def gpus_in_use(session: Session, machine_ids: list[uuid.UUID]) -> dict[uuid.UUID, set[int]]:
    """The GPU indexes assignments hold, by machine: live ones, and ended ones the agent may still be stopping (until
    its poll no longer reports them; a machine whose agent went quiet gets no offers anyway)."""
    used: dict[uuid.UUID, set[int]] = {}
    if not machine_ids:
        return used
    rows = session.execute(
        sa.select(PartnerAssignment.machine_id, PartnerAssignment.gpu_indexes).where(
            PartnerAssignment.machine_id.in_(machine_ids),
            PartnerAssignment.released_at.is_(None),
        )
    )
    for machine_id, indexes in rows:
        used.setdefault(machine_id, set()).update(indexes or ())
    return used


def fits_shape(
    machine: PartnerMachine, gpu_names: Sequence[str], min_gpu_ram_gb: int | None, min_cuda: float | None
) -> bool:
    if gpu_names and machine.gpu_name not in gpu_names:
        return False
    if min_gpu_ram_gb is not None and (machine.gpu_ram_mb or 0) < min_gpu_ram_gb * 1000:
        return False
    return min_cuda is None or _cuda_at_least(machine.cuda, min_cuda)


def could_run(machine: PartnerMachine, job: ComputeJob) -> bool:
    """Whether `machine` is one that `job` asks for, whatever is on it now."""
    cuda = float(job.min_cuda_major) if job.min_cuda_major and job.num_gpus > 0 else None
    return machine.num_gpus >= job.num_gpus and fits_shape(machine, job.gpu_names, job.min_gpu_ram_gb, cuda)


def _cuda_at_least(reported: str | None, wanted: float) -> bool:
    """Whether the machine's CUDA (`"12.4"`) is at least `wanted`. An unknown version passes: the job's image check
    already names what it needs, and refusing every machine whose agent doesn't say would leave the site idle."""
    if not reported:
        return True
    try:
        major, _, minor = reported.partition(".")
        return (int(major), int(minor or 0)) >= (int(wanted), round((wanted - int(wanted)) * 10))
    except ValueError:
        return True
