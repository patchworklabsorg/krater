"""Which machines a cluster gets, which are kept free for it, and which jobs make room (docs/compute/clusters.md
"The queue"). Nothing here reads the database or a clock, so tests can try thousands of cases.

- A cluster starts on all its machines at once, in one site, or not at all.
- **Kept free.** When it can't start yet, the machines that come free first are held for it. What runs on them runs to
  its end. A short job may still use a held machine (`may_use_held`), if it is sure to end before the cluster can start.
  A cluster that lost several machines waits for as many others, and keeps those that there are meanwhile.
- **Making room.** Jobs are stopped only when that gives the cluster all it needs, never one with a higher priority
  than the cluster's, and never a machine of another cluster. Those that lose the least work go first.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

#: The longest job that may use a machine held for a cluster. A longer one could keep it past an earlier end of the
#: jobs that the cluster waits for.
SHORT_JOB = timedelta(hours=1)
#: What a machine needs after a job on it ended, or was told to, until the next one can have it.
CLEARING = timedelta(minutes=10)


@dataclass(frozen=True)
class Work:
    """A job on a machine."""

    job_id: uuid.UUID
    priority: int
    running_since: datetime
    #: When its max runtime ends it, at the latest.
    ends_by: datetime
    #: It may be stopped for a cluster at all: a normal job, not one of another cluster's machines.
    may_stop: bool = True


@dataclass(frozen=True)
class Machine:
    id: str
    site: str
    work: tuple[Work, ...] = ()
    #: It has no work any more, or its jobs were told to make room, but it isn't free yet.
    clearing: bool = False
    #: Of machines that do as well, those with a lower one go first: they have files that the cluster needs.
    rank: int = 0

    @property
    def free(self) -> bool:
        return not self.work and not self.clearing


@dataclass(frozen=True)
class Need:
    """What one cluster is short of: all its machines, or those it lost."""

    machines: int
    priority: int
    #: The site of the machines it still has. `None`: any one site.
    site: str | None = None
    #: Jobs may be stopped for it, and only those that have run this long.
    stop_jobs: bool = False
    stop_after: timedelta = timedelta(0)
    #: Jobs that were stopped too often lately.
    spare: frozenset[uuid.UUID] = frozenset()
    #: With fewer machines than it needs, keep those that there are. Else none is held until there are enough.
    keep_some: bool = False


@dataclass(frozen=True)
class Placement:
    #: Start on these now: as many as it needs, or none.
    start: tuple[str, ...] = ()
    #: Keep these free for it: also as many as it needs, or none (fewer with `Need.keep_some`).
    hold: tuple[str, ...] = ()
    #: Stop these jobs, whose machines are among those held.
    stop: tuple[uuid.UUID, ...] = ()
    #: When it can start at the latest. `None`: nobody knows.
    starts_by: datetime | None = None
    #: How many machines it could get at best, whatever is on them: fewer than it needs means it can't start.
    possible: int = 0
    #: How many of those are free now.
    ready: int = 0


def place(machines: Iterable[Machine], need: Need, *, now: datetime) -> Placement:
    sites: dict[str, list[Machine]] = {}
    for machine in machines:
        if need.site is None or machine.site == need.site:
            sites.setdefault(machine.site, []).append(machine)
    plans = [_at_site(found, need, now) for _, found in sorted(sites.items())]
    if not plans:
        return Placement()
    never = datetime.max.replace(tzinfo=now.tzinfo)
    # A site where it starts now, else the one where it can start first, else the one with the most machines.
    return min(plans, key=lambda plan: (not plan.start, plan.starts_by or never, -plan.possible))


def _at_site(machines: list[Machine], need: Need, now: datetime) -> Placement:
    free = [machine.id for machine in sorted(machines, key=lambda m: (m.rank, m.id)) if machine.free]
    if len(free) >= need.machines:
        chosen = tuple(free[: need.machines])
        return Placement(start=chosen, starts_by=now, possible=len(machines), ready=len(free))
    if len(machines) < need.machines:
        kept = tuple(sorted(machine.id for machine in machines)) if need.keep_some else ()
        return Placement(hold=kept, possible=len(machines), ready=len(free))

    def frees_by(machine: Machine) -> datetime:
        if machine.free:
            return now
        ends = [now if machine.clearing and not machine.work else max(work.ends_by, now) for work in machine.work]
        return max(ends, default=now) + CLEARING

    by_end = sorted(machines, key=lambda machine: (frees_by(machine), machine.rank, machine.id))
    held = by_end[: need.machines]
    stop: list[uuid.UUID] = []
    if need.stop_jobs:
        leaving = [machine for machine in machines if not machine.work]  # free, or soon
        short = need.machines - len(leaving)
        could = sorted(
            (machine for machine in machines if machine.work and _may_clear(machine, need, now)),
            key=lambda machine: (
                max(work.priority for work in machine.work),
                sum((now - work.running_since for work in machine.work), timedelta()),
                machine.rank,
                machine.id,
            ),
        )
        if 0 < short <= len(could):
            held = leaving + could[:short]
            stop = [work.job_id for machine in could[:short] for work in machine.work]
        elif short <= 0:
            held = sorted(leaving, key=lambda machine: (not machine.free, machine.rank, machine.id))[: need.machines]
    stopped = set(stop)
    starts_by = max(
        now + CLEARING if any(work.job_id in stopped for work in machine.work) else frees_by(machine)
        for machine in held
    )
    return Placement(
        hold=tuple(sorted(machine.id for machine in held)),
        stop=tuple(stop),
        starts_by=starts_by,
        possible=len(machines),
        ready=len(free),
    )


def _may_clear(machine: Machine, need: Need, now: datetime) -> bool:
    """Every job on it counts: one that must stay keeps the machine."""
    return all(
        work.may_stop
        and work.priority <= need.priority
        and now - work.running_since >= need.stop_after
        and work.job_id not in need.spare
        for work in machine.work
    )


def may_use_held(runtime: timedelta, starts_by: datetime | None, *, now: datetime) -> bool:
    """Whether a job of at most `runtime` may run on a machine that is held for a cluster."""
    return starts_by is not None and runtime <= SHORT_JOB and now + runtime + CLEARING <= starts_by


__all__ = ["CLEARING", "SHORT_JOB", "Machine", "Need", "Placement", "Work", "may_use_held", "place"]
