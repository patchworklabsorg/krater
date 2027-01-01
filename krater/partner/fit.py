"""How many of the partners' machines can run a job, and what keeps the others out, before the job is queued
(docs/compute/partner.md "Before a job is queued").

Which machines can take it now is what the scheduler's own searches say (`PartnerClient.search_offers` and
`cluster_machines`), so this check can't promise a machine that the scheduler then refuses. This module only says why
each of the others isn't among them.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import PartnerMachine
from krater.partner import agent
from krater.partner.client import AGENT_FRESH, PartnerClient
from krater.partner.room import Need, Room, fits_shape, gpus_in_use, short_of_disk
from krater.partner.sites import BusyTimes, Sites
from krater.providers.types import OfferQuery

#: A machine that has been silent for longer than this isn't "offline": it's gone, and nobody waits for it.
GONE_AFTER = timedelta(days=7)
#: A suggested disk is a multiple of this where it can be: free disk changes a little while a job waits.
DISK_STEP_GB = 8

# Where each machine stands. The first three can run the job as it is, now or later.
READY = "ready"
#: Its GPUs are taken, or other jobs there have the disk, or it is on its way back from a loan.
BUSY = "busy"
#: Not open to jobs for now: its partner uses it, its hours are over, or a job failed there a while ago.
RESTING = "resting"
#: Nothing runs there, and its disk is too small.
DISK = "disk"
#: It says that it takes no new jobs, or an admin has to look at it first.
CLOSED = "closed"
OFFLINE = "offline"
#: It hasn't the GPUs, their memory or the CUDA version.
UNSUITED = "unsuited"
WHERE = (READY, BUSY, RESTING, DISK, CLOSED, OFFLINE, UNSUITED)
CAN_RUN = (READY, BUSY, RESTING)


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


@dataclass(frozen=True)
class Fit:
    """Counts for the team. `names` is for admins only: a machine's name has its site in it."""

    #: The machines that one job asks for, and how many jobs there are (a sweep's).
    machines: int
    jobs: int
    disk_gb: int
    counts: dict[str, int]
    #: How many of a sweep's jobs could start now.
    at_once: int
    #: A smaller disk that certainly helps, and how many machines the job could have with it.
    smaller_disk_gb: int | None = None
    with_smaller: int = 0
    names: dict[str, tuple[str, ...]] = field(default_factory=dict, repr=False)

    @property
    def possible(self) -> int:
        """The machines that can run it as it is, now or once they are free."""
        return sum(self.counts[each] for each in CAN_RUN)

    @property
    def short(self) -> bool:
        """It can't start as it is, however long it waits, unless machines come back or get more free disk."""
        return self.possible < self.machines

    @property
    def text(self) -> str:
        return " ".join([self._now(), *self._others(), *self._advice()])

    @property
    def warning(self) -> str | None:
        """What the team should know before it queues the job, if anything."""
        return self.text if self.short else None

    def as_json(self) -> dict:
        found = {
            "machines_needed": self.machines,
            **self.counts,
            "possible": self.possible,
            "can_start": not self.short,
            "smaller_disk_gb": self.smaller_disk_gb,
            "text": self.text,
        }
        return {**found, "jobs_at_once": self.at_once} if self.jobs > 1 else found

    def _now(self) -> str:
        ready = self.counts[READY]
        said = f"{_n(ready, 'machine', 'machines')} can take this job now" if ready else "No machine is free for it now"
        if self.machines > 1:
            said += f", and it needs {self.machines}" if ready >= self.machines else f", but it needs {self.machines}"
        if self.jobs > 1:
            said += f". Of the {self.jobs} jobs, {self.at_once or 'none'} can run at once now"
        return said + "."

    def _others(self) -> Iterator[str]:
        more = " more" if self.counts[READY] else ""
        if n := self.counts[BUSY]:
            yield f"{n}{more} {'is' if n == 1 else 'are'} busy now and can take it later."
        if n := self.counts[RESTING]:
            yield f"{n}{more} {'is' if n == 1 else 'are'} not open to jobs right now and can take it later."
        if n := self.counts[DISK]:
            yield f"{n}{more} {'has' if n == 1 else 'have'} too little free disk for {self.disk_gb} GB."
        if n := self.counts[CLOSED]:
            yield f"{n}{more} {'takes' if n == 1 else 'take'} no such jobs for now."
        if n := self.counts[OFFLINE]:
            yield f"{n} {'is' if n == 1 else 'are'} offline."
        if self.short and (n := self.counts[UNSUITED]):
            yield f"{n} {'does' if n == 1 else 'do'}n't have the GPUs that it asks for."

    def _advice(self) -> Iterator[str]:
        if self.short:
            most = self.possible
            yield (
                "As it is, no machine can run it."
                if not most
                else f"As it is, at most {_n(most, 'machine', 'machines')} can run it, so it can't start."
            )
        if self.smaller_disk_gb is not None:
            yield f"With {self.smaller_disk_gb} GB of disk, {self.with_smaller} could."


def check(
    session: Session,
    sites: Sites,
    query: OfferQuery,
    *,
    machines: int = 1,
    jobs: int = 1,
    most_at_once: int | None = None,
    least_disk_gb: int,
    failed_on: Collection[str] = (),
    now: datetime | None = None,
    busy: BusyTimes | None = None,
) -> Fit | None:
    """`query`: the search that the scheduler makes for the job. `failed_on`: the machines that it leaves out for now
    because a job failed on them. `most_at_once`: the project's own limit on its jobs. `least_disk_gb`: the smallest
    disk that holds the job's files. `None`: no machine is known, so there is nothing to say. Reads only."""

    @contextmanager
    def same() -> Iterator[Session]:
        yield session  # the caller's, which nothing here may commit

    at = now or datetime.now(UTC)
    # What the job pays doesn't keep it out here: the price is fixed, and checked elsewhere.
    query = replace(query, rental_type="bid", max_price_microusd=None)
    client = PartnerClient(sites, sessions=same, busy=busy or agent.busy_times(), clock=lambda: at)
    known = _known(session, sites, at)
    if not known:
        return None
    look = _Look(session, client, known, frozenset(failed_on), at)

    where = look.at(query, machines)
    counts = _count(where)
    if machines > 1:  # a project runs one cluster at a time
        at_once = int(counts[READY] >= machines)
    else:
        at_once = look.places(query, [m for m in known if where.get(m.name) == READY])
    at_once = min(jobs, at_once, *([] if most_at_once is None else [max(most_at_once, 0)]))
    fit = Fit(
        machines=machines,
        jobs=jobs,
        disk_gb=query.disk_gb,
        counts=counts,
        at_once=at_once,
        names={each: tuple(sorted(n for n, was in where.items() if was == each)) for each in WHERE},
    )
    smaller, count = look.smaller_disk(query, fit, least_disk_gb)
    return replace(fit, smaller_disk_gb=smaller, with_smaller=count)


def _known(session: Session, sites: Sites, now: datetime) -> list[PartnerMachine]:
    rows = session.scalars(
        sa.select(PartnerMachine)
        .where(PartnerMachine.trusted, PartnerMachine.last_seen_at >= now - GONE_AFTER)
        .order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
    )
    return [m for m in rows if (site := sites.get(m.site_code)) is not None and not site.ended]


def _count(where: dict[str, str]) -> dict[str, int]:
    return {each: sum(was == each for was in where.values()) for each in WHERE}


@dataclass(frozen=True)
class _Look:
    session: Session
    client: PartnerClient
    known: list[PartnerMachine]
    failed_on: frozenset[str]
    now: datetime

    def at(self, query: OfferQuery, machines: int) -> dict[str, str]:
        """Where each machine stands, by name. For a job on several machines, those of the one site that serves it best:
        it never runs across sites (`krater.compute.cluster_plan.place`)."""
        cluster = machines > 1
        if cluster:
            could = self.client.cluster_machines(query)
            found = {
                each.offer.machine_id: BUSY if each.labels or each.clearing or each.lent else READY for each in could
            }
        else:
            offers = self.client.search_offers(query)
            found = {offer.machine_id: READY for offer in offers}
        open_now = self.client._usable(self.session, query)
        away = {m.id for m in self.client._usable(self.session, query, away=True)}
        short = {
            machine.id: CLOSED if machine.disk is None and machine.disk_free_gb == 0 else DISK
            for machine, _ in self._short(query, open_now, cluster)
        }
        opened, in_use = {m.id for m in open_now}, gpus_in_use(self.session, [m.id for m in open_now])

        def why(m: PartnerMachine) -> str:
            if m.num_gpus < query.num_gpus or not fits_shape(m, query.gpu_names, query.min_gpu_ram_gb, query.min_cuda):
                return UNSUITED
            if m.last_seen_at < self.now - AGENT_FRESH:
                return OFFLINE
            if cluster and m.cluster_benched_at is not None:
                return CLOSED
            if m.name in found:
                return RESTING if m.name in self.failed_on else found[m.name]
            if m.id in short:
                return BUSY if in_use.get(m.id) else short[m.id]  # the jobs on it give their disk back
            if m.id in away:
                return BUSY
            if m.id in opened:
                return CLOSED if cluster else BUSY  # for a cluster: something on it doesn't end
            return RESTING

        by_site: dict[str, dict[str, str]] = {}
        for m in self.known:
            by_site.setdefault(m.site_code, {})[m.name] = why(m)
        if not cluster:
            return {name: was for site in by_site.values() for name, was in site.items()}

        def serves(site: dict[str, str]) -> tuple:
            counts = _count(site)
            possible = sum(counts[each] for each in CAN_RUN)
            return counts[READY] >= machines, possible >= machines, possible, counts[READY]

        return max(by_site.values(), key=serves)

    def _short(self, query: OfferQuery, machines: list[PartnerMachine], cluster: bool):
        return short_of_disk(
            self.session, machines, num_gpus=query.num_gpus, job=Need.of(query), cluster=cluster, now=self.now
        )

    def places(self, query: OfferQuery, machines: list[PartnerMachine]) -> int:
        """How many such jobs, each on one machine, these have room for together."""
        used = gpus_in_use(self.session, [m.id for m in machines])
        room, need, total = Room(self.session, machines, now=self.now), Need.of(query), 0
        for machine in machines:
            here: list[Need] = []
            free = machine.num_gpus - len(used.get(machine.id, ()))
            while free >= query.num_gpus and room.fits(machine, query.num_gpus, need, beside=here):
                here.append(need)
                free -= query.num_gpus
            total += len(here)
        return total

    def smaller_disk(self, query: OfferQuery, fit: Fit, least_gb: int) -> tuple[int | None, int]:
        """The largest smaller disk with which more machines could take the job now, and how many those are. For a job
        on several machines, only one with which there are enough: those that are free now, or if it can't start as it
        is, those that can run it at all."""
        cluster = fit.machines > 1
        wanted = fit.machines if cluster else fit.jobs
        counted = CAN_RUN if cluster and fit.short else (READY,)
        before = sum(fit.counts[each] for each in counted)
        if before >= wanted:
            return None, 0
        room = Room(self.session, self.known, now=self.now)
        sizes = set()
        for machine, usable in self._short(query, self.client._usable(self.session, query), cluster):
            # A machine that had no room lately says only that: how much would do isn't known.
            if machine.id in room.refused or not least_gb <= usable < query.disk_gb:
                continue
            sizes.add(max(usable // DISK_STEP_GB * DISK_STEP_GB, least_gb))
        best, most = None, max(before, fit.machines - 1)
        for size in sorted(sizes, reverse=True):
            counts = _count(self.at(replace(query, disk_gb=size), fit.machines))
            count = sum(counts[each] for each in counted)
            if count > most:
                best, most = size, count
            if most >= wanted:
                break
        return best, most if best is not None else 0


__all__ = ["CAN_RUN", "Fit", "WHERE", "check"]
