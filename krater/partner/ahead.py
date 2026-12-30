"""Which partner machine gets the files of a waiting job before the job does (docs/compute/models.md, "While a job
waits").

One machine gets them, not each that the job could run on: images and models are large, and all machines share one way
to the storage. That is the machine with free GPUs first, going by the longest that its jobs may still run. A job's
image and its model go to the same one. The scheduler then prefers it, but no job waits for it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable
from datetime import datetime, timedelta
from functools import cached_property

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeInstance, ComputeJob, PartnerAssignment, PartnerMachine
from krater.partner.client import AGENT_FRESH, could_run
from krater.services import smoke

#: What an agent can download in advance (`PartnerMachine.gets_ahead`).
IMAGE, MODEL = "image", "model"


class Machines:
    """The machines that can get files in advance, as one poll sees them."""

    def __init__(self, session: Session, *, now: datetime) -> None:
        self.session, self.now = session, now

    @cached_property
    def _all(self) -> list[PartnerMachine]:
        self.session.flush()
        found = self.session.scalars(
            sa.select(PartnerMachine)
            .where(
                PartnerMachine.available,
                PartnerMachine.lend_kind.is_(None),
                PartnerMachine.trusted,
                PartnerMachine.last_seen_at >= self.now - AGENT_FRESH,
            )
            # As the database has them now: another machine's poll may have changed one that this session read earlier.
            .execution_options(populate_existing=True)
        )
        return list(found)

    @cached_property
    def _work(self) -> dict[uuid.UUID, list[tuple[datetime, int, str | None]]]:
        """When the jobs on the machines end at the latest, how many GPUs each has, and its image's sha256."""
        rows = self.session.execute(
            sa.select(
                PartnerAssignment.machine_id,
                PartnerAssignment.gpu_indexes,
                PartnerAssignment.ended_at,
                PartnerAssignment.launch["sif_sha256"].astext,
                ComputeInstance,
            )
            .outerjoin(ComputeInstance, ComputeInstance.label == PartnerAssignment.label)
            .where(
                PartnerAssignment.machine_id.in_([each.id for each in self._all]),
                PartnerAssignment.released_at.is_(None),
            )
        )
        found: dict[uuid.UUID, list[tuple[datetime, int, str | None]]] = {}
        for machine_id, indexes, ended_at, image, instance in rows:
            left = timedelta()
            if instance is not None:
                left = timedelta(minutes=smoke.runtime_cap_minutes(instance.job), seconds=-instance.run_seconds)
            work = (self.now + max(left, timedelta()), len(indexes or ()), image if ended_at is None else None)
            found.setdefault(machine_id, []).append(work)
        return found

    def able(self, job: ComputeJob, kind: str) -> dict[str, PartnerMachine]:
        """Those that `job` could run on and that can get this kind of file, by name. One that hasn't polled since
        Krater notes that (`gets_ahead`) counts."""
        return {
            each.name: each
            for each in self._all
            if could_run(each, job)
            and (each.gets_ahead is None or kind in each.gets_ahead)
            and not (job.cluster_id is not None and each.cluster_benched_at is not None)
        }

    def with_image(self, sha256: str) -> set[str]:
        """The machines that say they have the image, and those that get it for a job of their own."""
        return {
            each.name
            for each in self._all
            if sha256 in each.images or any(image == sha256 for _, _, image in self._work.get(each.id, ()))
        }

    def image_goes_to(
        self, job: ComputeJob, machine: PartnerMachine, *, coming: Collection[str], kept: Callable[[], set[str]]
    ) -> bool:
        """Whether `machine` is the one that gets `job`'s image. `coming`: where the same image goes for other jobs.
        `kept`: the machines that probably have the job's model or inputs."""
        able = self.able(job, IMAGE)
        if job.image_ahead_on in able:
            return job.image_ahead_on == machine.name
        if shared := able.keys() & set(coming):
            return machine.name in shared
        near = {job.model_ahead_on} & able.keys() or kept() & able.keys()
        if not near and job.model_id is not None and not job.model_split:  # its model follows it
            near = able.keys() & self.able(job, MODEL).keys()
        return self._first(job, [able[name] for name in near or able]) == machine.name

    def model_goes_to(self, job: ComputeJob, machine: PartnerMachine, *, kept: Callable[[], set[str]]) -> bool:
        """Whether `machine` is the one that gets `job`'s model."""
        if job.model_ahead_on == machine.name:
            return True
        able = self.able(job, MODEL)
        if job.model_ahead_on in able or kept() & able.keys():
            return False
        if job.image_ahead_on in able:
            return job.image_ahead_on == machine.name
        return self._first(job, able.values()) == machine.name

    def _first(self, job: ComputeJob, machines: Iterable[PartnerMachine]) -> str | None:
        def rank(each: PartnerMachine) -> tuple[datetime, str]:
            gpus = job.num_gpus if job.cluster_id is None else each.num_gpus  # a cluster's job gets all of them
            return self._free_at(each, gpus), each.name

        return min(map(rank, machines), default=(None, None))[1]

    def _free_at(self, machine: PartnerMachine, gpus: int) -> datetime:
        work = self._work.get(machine.id, [])
        free, at = machine.num_gpus - sum(count for _, count, _ in work), self.now
        for end, count, _ in sorted(work, key=lambda each: each[0]):
            if free >= gpus:
                break
            free, at = free + count, end
        return at


def note(session: Session, job: ComputeJob, column: str, machine: PartnerMachine) -> bool:
    """Write on the job that this machine gets its image or its model (`column`). False when another machine's poll or a
    pass has the job now: the next poll looks again."""
    if getattr(job, column) == machine.name:
        return True
    # Never waits for a lock: a pass that holds the job may be waiting for this machine's row.
    locked = sa.select(getattr(ComputeJob, column)).where(ComputeJob.id == job.id).with_for_update(skip_locked=True)
    row = session.execute(locked).first()
    if row is None or row[0] != getattr(job, column):
        return False
    setattr(job, column, machine.name)
    return True


__all__ = ["IMAGE", "MODEL", "Machines", "note"]
