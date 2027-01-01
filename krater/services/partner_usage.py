"""Partner compute's use and its notional value, for project pages, admin pages and grant reports
(docs/compute/partner.md "Usage").

Read from Krater's own rental records (`compute_instances` of the provider `partner`): GPU-hours are the time each
machine ran times the GPUs its job had, and the notional value is what the rental accrued at its notional rate
(`gpu_microusd`, stored when it was rented). A rental that ran past a month's end counts in each month it ran in
(`Rental.within`), here and in the partners' reports. Members and the public see only "Partner compute"; admins also
see each site's `PTN-` code, from the instance's machine id (`PTN-1234/<machine key>`), and on the admin page the name
an admin gave the partner.
"""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import machine_use, sif
from krater.models import (
    ComputeInstance,
    ComputeJob,
    PartnerAssignment,
    PartnerMachine,
    PartnerMachineMetric,
    PartnerName,
    Project,
)
from krater.partner.agent import AGENT_FRESH, polling
from krater.partner.machine_tokens import fingerprint
from krater.partner.room import Need, Room, could_run, short_of_disk
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.partner_silence import jobs_at_last_poll

logger = logging.getLogger(__name__)

AUDIT_CLEARED = "partner_machine_cleared"
PROVIDER = "partner"
MICROUSD_PER_CENT = 10_000
NAME_MAX = 80
AUDIT_NAMED = "partner_named"
#: A machine's newest reading counts as "now" for this long.
USE_FRESH = timedelta(minutes=5)
#: How far back a machine's page charts its use.
USE_HOURS = 24
_MB = 1024**2


@dataclass(frozen=True)
class Usage:
    gpu_seconds: int = 0
    notional_microusd: int = 0

    @property
    def gpu_hours(self) -> Decimal:
        return (Decimal(self.gpu_seconds) / 3600).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)

    @property
    def notional_cents(self) -> int:
        return -(-self.notional_microusd // MICROUSD_PER_CENT)

    @property
    def used(self) -> bool:
        return self.gpu_seconds > 0 or self.notional_microusd > 0

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.gpu_seconds + other.gpu_seconds, self.notional_microusd + other.notional_microusd)


def site_code(machine_id: str | None) -> str:
    """The site code in a partner machine id, `PTN-1234/m-7f3a` -> `PTN-1234`."""
    return (machine_id or "").partition("/")[0] or "unknown"


def codes_for_job(job: ComputeJob) -> dict[uuid.UUID, str]:
    """The site code of each partner machine `job` had, by its instance, in the order Krater rented them. For admins
    only: a page members can open must not get this for them."""
    return {
        row.id: site_code(row.provider_machine_id)
        for row in job.instances
        if row.provider == PROVIDER and row.provider_machine_id
    }


#: When a rental began to run. The rare one that Krater never saw running has only its start.
_BEGAN = sa.func.coalesce(ComputeInstance.running_since, ComputeInstance.created_at)


@dataclass(frozen=True)
class Rental:
    """One partner machine that one job had. It ran in one piece from `began`: a partner's machine is never paused."""

    project_id: uuid.UUID
    #: The job as people count them: the same for all the machines of a cluster.
    job: uuid.UUID
    site: str
    gpu_name: str
    gpus: int
    began: datetime
    run_seconds: int
    notional_microusd: int

    def _until(self, at: datetime) -> tuple[int, int]:
        """What it had run by `at`, in seconds, and what that was worth."""
        ran = min(max(int((at - self.began).total_seconds()), 0), self.run_seconds)
        if ran == self.run_seconds:
            return ran, self.notional_microusd if at > self.began else 0
        return ran, self.notional_microusd * ran // self.run_seconds

    def within(self, start: datetime, end: datetime) -> tuple[int, Usage]:
        """The seconds it ran from `start` to `end`, and that use. Over periods that follow each other these add up to
        exactly the whole rental."""
        (ran_before, worth_before), (ran, worth) = self._until(start), self._until(end)
        seconds = ran - ran_before
        return seconds, Usage(gpu_seconds=seconds * self.gpus, notional_microusd=worth - worth_before)

    @property
    def usage(self) -> Usage:
        return Usage(gpu_seconds=self.run_seconds * self.gpus, notional_microusd=self.notional_microusd)


def rentals(session: Session, *where, start: datetime | None = None, end: datetime | None = None) -> list[Rental]:
    """The rentals that match `where`, and that ran after `start` and before `end` when given."""
    if start is not None:
        ran = sa.func.make_interval(0, 0, 0, 0, 0, 0, ComputeInstance.run_seconds)
        where = (*where, _BEGAN + ran > start)
    if end is not None:
        where = (*where, end > _BEGAN)
    # The GPUs it had, not the ones its job has now: a cluster gets whole machines, and the next may have more.
    gpus = sa.func.coalesce(sa.func.jsonb_array_length(PartnerAssignment.gpu_indexes), ComputeJob.num_gpus)
    rows = session.execute(
        sa.select(
            ComputeJob.project_id,
            sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id),
            ComputeInstance.provider_machine_id,
            ComputeInstance.gpu_name,
            gpus,
            _BEGAN,
            ComputeInstance.run_seconds,
            ComputeInstance.accrued_microusd,
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .outerjoin(PartnerAssignment, PartnerAssignment.label == ComputeInstance.label)
        .where(ComputeInstance.provider == PROVIDER, *where)
        .order_by(_BEGAN, ComputeInstance.id)
    )
    return [Rental(project, job, site_code(machine), *rest) for project, job, machine, *rest in rows]


def for_project(session: Session, project: Project | uuid.UUID) -> Usage:
    """Everything `project` used of partner compute."""
    project_id = project.id if isinstance(project, Project) else project
    return sum((each.usage for each in rentals(session, ComputeJob.project_id == project_id)), Usage())


@dataclass(frozen=True)
class Period:
    month: date  # its first day
    total: Usage
    by_site: dict[str, Usage]


def by_month(session: Session) -> list[Period]:
    """Partner compute's use per calendar month (UTC), newest first, in total and by site code. A rental that ran past
    a month's end counts in each month it ran in."""
    months: dict[date, dict[str, Usage]] = defaultdict(lambda: defaultdict(Usage))
    for rental in rentals(session):
        start = rental.began.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        last = rental.began + timedelta(seconds=rental.run_seconds)
        while True:
            end = (start + timedelta(days=32)).replace(day=1)
            _, usage = rental.within(start, end)
            if usage.used:
                months[start.date()][rental.site] += usage
            if end >= last:
                break
            start = end
    periods = []
    for month in sorted(months, reverse=True):
        sites = dict(sorted(months[month].items()))
        periods.append(Period(month=month, total=sum(sites.values(), Usage()), by_site=sites))
    return periods


@dataclass(frozen=True)
class MachineLine:
    machine: PartnerMachine
    jobs: int
    gpus_in_use: int
    #: Whether its agent reported so lately that the scheduler gives it new jobs.
    polling: bool
    #: Whether it has had a job: `krater.partner.machine_tokens.remove` keeps such a machine.
    had_jobs: bool
    #: Its newest use in one short line; None without a reading from now.
    use: str | None = None
    #: Until when no job starts on it, because one failed to start there (`krater.compute.scheduler.bad_machines`).
    kept_out_until: datetime | None = None
    #: The most disk (GB) that a new job on all its free GPUs may ask for, and one on a single GPU. None: no GPU is
    #: free, it gets no jobs, or it doesn't say. 0: it has none, or takes no new jobs for now.
    disk_gb: int | None = None
    disk_one_gb: int | None = None
    #: It gave a job back lately because it had no room for that much disk.
    refused_gb: int | None = None
    #: For one that doesn't poll: how many jobs it had at its last poll.
    last_jobs: int = 0

    @property
    def free_gpus(self) -> int:
        return self.machine.num_gpus - self.gpus_in_use

    @property
    def fingerprint(self) -> str | None:
        """Of the token it asks for, for the admin who compares it with the machine's journal."""
        return fingerprint(self.machine.asked_sha256) if self.machine.asked_sha256 is not None else None


def fresh(machine: PartnerMachine, now: datetime) -> bool:
    """Whether `machine`'s newest reading says how it is now."""
    return machine.available and machine.use_at is not None and now - machine.use_at <= USE_FRESH


def gpu_util(gpus: list) -> float | None:
    """The mean use of the GPUs that said one."""
    known = [gpu["util"] for gpu in gpus if "util" in gpu]
    return sum(known) / len(known) if known else None


def _use_line(use: dict) -> str | None:
    parts = []
    if "cpu_percent" in use:
        parts.append(f"CPU {use['cpu_percent']:.0f}%")
    util = gpu_util(use.get("gpus") or [])
    if util is not None:
        parts.append(f"GPU {util:.0f}%")
    if "net_in_bps" in use:
        parts.append(f"network {use['net_in_bps'] / _MB:.0f} MB/s in")
    return ", ".join(parts) or None


def machines(session: Session, *, now: datetime) -> list[MachineLine]:
    """Every partner machine whose agent has ever polled, by site and machine key, with its live jobs."""
    live = {
        machine_id: (count, gpus)
        for machine_id, count, gpus in session.execute(
            sa.select(
                PartnerAssignment.machine_id,
                sa.func.count(),
                sa.func.coalesce(sa.func.sum(sa.func.jsonb_array_length(PartnerAssignment.gpu_indexes)), 0),
            )
            .where(PartnerAssignment.ended_at.is_(None))
            .group_by(PartnerAssignment.machine_id)
        )
    }
    rows = session.scalars(
        sa.select(PartnerMachine).order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
    ).all()
    used = set(session.scalars(sa.select(PartnerAssignment.machine_id).distinct()))
    room = Room(session, rows, now=now)
    kept_out = _kept_out(session, now)
    last_jobs = jobs_at_last_poll(session, [row.id for row in rows if not polling(row, now)])
    lines = []
    for row in rows:
        jobs, in_use = live.get(row.id, (0, 0))
        free = row.num_gpus - in_use
        gets_jobs = polling(row, now) and row.trusted and row.available and row.lend_kind is None and free > 0
        lines.append(
            MachineLine(
                row,
                jobs,
                in_use,
                polling(row, now),
                row.id in used,
                _use_line(row.use) if row.use and fresh(row, now) else None,
                kept_out_until=kept_out.get(row.name),
                disk_gb=room.disk_gb(row, free) if gets_jobs else None,
                disk_one_gb=room.disk_gb(row, 1) if gets_jobs else None,
                refused_gb=room.refused.get(row.id),
                last_jobs=last_jobs.get(row.id, 0),
            )
        )
    return lines


def without_disk(session: Session, job: ComputeJob, *, now: datetime) -> list[tuple[PartnerMachine, int]]:
    """The machines that `job`, which waits, could have but for their disk, and the disk that each has for it. For
    admins only: it names machines."""
    machines = session.scalars(
        sa.select(PartnerMachine)
        .where(
            PartnerMachine.available,
            PartnerMachine.lend_kind.is_(None),
            PartnerMachine.trusted,
            PartnerMachine.last_seen_at >= now - AGENT_FRESH,
        )
        .order_by(PartnerMachine.site_code, PartnerMachine.machine_key)
    )
    cluster = job.cluster_id is not None
    fits = [each for each in machines if could_run(each, job) and not (cluster and each.cluster_benched_at)]
    image = sif.for_job(job)
    need = Need(job.disk_gb, str(job.project_id), image and image.sha256, image and image.bytes)
    return short_of_disk(session, fits, num_gpus=job.num_gpus, job=need, cluster=cluster, now=now)


@dataclass(frozen=True)
class MachineUse:
    machine: PartnerMachine
    polling: bool
    #: The newest reading, None while the partner uses the machine and for one that never sent any.
    latest: dict | None
    fresh: bool
    #: The last USE_HOURS, oldest first. It has no times when the partner used the machine.
    rows: list[PartnerMachineMetric]
    #: How many jobs it had at its last poll.
    last_jobs: int = 0


def use_of(session: Session, machine_id: uuid.UUID, *, now: datetime) -> MachineUse:
    """What a partner machine's page shows of its use."""
    machine = session.get(PartnerMachine, machine_id)
    if machine is None:
        raise NotFound("No such machine.")
    return MachineUse(
        machine=machine,
        polling=polling(machine, now),
        latest=machine.use if machine.available else None,
        fresh=fresh(machine, now),
        rows=machine_use.history(session, machine, since=now - timedelta(hours=USE_HOURS)),
        last_jobs=jobs_at_last_poll(session, [machine.id]).get(machine.id, 0),
    )


def kept_from_clusters(session: Session, job: ComputeJob, *, now: datetime) -> int:
    """How many machines that `job`'s cluster could use, and that are there, get no cluster work until an admin says so
    (`PartnerMachine.cluster_benched_at`): a cluster that waits may wait for them."""
    fits = [
        PartnerMachine.cluster_benched_at.is_not(None),
        PartnerMachine.trusted,
        PartnerMachine.available,
        PartnerMachine.last_seen_at >= now - AGENT_FRESH,
        PartnerMachine.num_gpus >= job.num_gpus,
    ]
    if job.gpu_names:
        fits.append(PartnerMachine.gpu_name.in_(job.gpu_names))
    if job.min_gpu_ram_gb is not None:
        fits.append(PartnerMachine.gpu_ram_mb >= job.min_gpu_ram_gb * 1000)
    return session.scalar(sa.select(sa.func.count()).select_from(PartnerMachine).where(*fits)) or 0


def _kept_out(session: Session, now: datetime) -> dict[str, datetime]:
    from krater.compute.scheduler import bad_machines

    return bad_machines(session, providers.registered()[PROVIDER], now=now)


def clear(session: Session, actor: Actor, machine_id: uuid.UUID, *, reason: str, now: datetime) -> PartnerMachine:
    """Let jobs use a machine again that Krater keeps them from: one failed to start there, or clusters lost it too
    often. What happened before `now` no longer counts. What the machine itself says still does: its disk, its GPUs,
    and whether the partner lets Krater use it."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may clear a machine.")
    if not reason.strip():
        raise ValidationFailed({"reason": "A reason is required."})
    machine = session.get(PartnerMachine, machine_id, with_for_update=True)
    if machine is None:
        raise NotFound("No such machine.")
    benched, kept_out = machine.cluster_benched_at, _kept_out(session, now).get(machine.name)
    if benched is None and kept_out is None:
        raise InvalidState("Jobs may use this machine already.")
    payload = {
        "machine": machine.name,
        "benched_at": benched.isoformat() if benched is not None else None,
        "kept_out_until": kept_out.isoformat() if kept_out is not None else None,
    }
    machine.cluster_benched_at, machine.cluster_cleared_at = None, now
    audit.record(session, actor, AUDIT_CLEARED, payload=payload, reason=reason.strip())
    session.flush()
    return machine


def gpu_models(session: Session) -> list[str]:
    """The GPU models of the machines whose agents have ever polled, for the job form."""
    return list(session.scalars(sa.select(PartnerMachine.gpu_name).distinct().order_by(PartnerMachine.gpu_name)))


@dataclass(frozen=True)
class SiteLine:
    """One partner: its `PTN-` code and all its machines."""

    code: str
    machines: list[MachineLine]

    @property
    def approved(self) -> list[MachineLine]:
        """The machines Krater gives jobs. The totals below count only these: whoever has the site's token can ask for
        a machine to join, with any GPUs."""
        return [line for line in self.machines if line.machine.trusted]

    @property
    def gpus(self) -> int:
        return sum(line.machine.num_gpus for line in self.approved)

    @property
    def gpus_in_use(self) -> int:
        return sum(line.gpus_in_use for line in self.approved)

    @property
    def not_approved(self) -> int:
        return len(self.machines) - len(self.approved)

    @property
    def not_polling(self) -> int:
        return sum(not line.polling for line in self.approved)


def sites(session: Session, *, now: datetime) -> list[SiteLine]:
    """The machines of `machines`, grouped by the partner they belong to."""
    by_code: dict[str, list[MachineLine]] = defaultdict(list)
    for line in machines(session, now=now):
        by_code[line.machine.site_code].append(line)
    return [SiteLine(code, lines) for code, lines in by_code.items()]


def names(session: Session) -> dict[str, str]:
    """What admins call each partner, by site code. For admins only."""
    return dict(session.execute(sa.select(PartnerName.site_code, PartnerName.name)).tuples().all())


def set_name(session: Session, actor: Actor, code: str, name: str) -> None:
    """Name the partner with the site code `code`, or take its name away with a blank one. Admin only. The audit entry
    has the code and not the name, which stays on the one page that needs it."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may name a partner.")
    if not session.scalar(sa.select(sa.exists().where(PartnerMachine.site_code == code))):
        raise NotFound("No machine of this partner has polled Krater.")
    name = " ".join(name.split())
    if len(name) > NAME_MAX:
        raise ValidationFailed({"name": f"Use at most {NAME_MAX} characters."})
    if names(session).get(code, "") == name:
        return
    if name:
        write = insert(PartnerName).values(site_code=code, name=name)
        write = write.on_conflict_do_update(index_elements=[PartnerName.site_code], set_={"name": name})
    else:
        write = sa.delete(PartnerName).where(PartnerName.site_code == code)
    try:
        session.execute(write)
    except SQLAlchemyError as exc:
        # Its type only: its text has the statement's values, so the name would go to the log.
        logger.warning("couldn't save the name of %s: %s", code, type(getattr(exc, "orig", None) or exc).__name__)
        raise InvalidState("Krater couldn't save the name. Try again.") from None
    audit.record(session, actor, AUDIT_NAMED, payload={"site": code, "named": bool(name)})


__all__ = [
    "AUDIT_NAMED",
    "NAME_MAX",
    "PROVIDER",
    "USE_HOURS",
    "MachineLine",
    "MachineUse",
    "Period",
    "Rental",
    "SiteLine",
    "Usage",
    "by_month",
    "clear",
    "codes_for_job",
    "for_project",
    "fresh",
    "gpu_models",
    "gpu_util",
    "machines",
    "names",
    "rentals",
    "set_name",
    "site_code",
    "sites",
    "use_of",
]
