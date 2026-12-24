"""Partner compute's use and its notional value, for project pages, admin pages and grant reports
(docs/compute/partner.md "Usage").

Read from Krater's own rental records (`compute_instances` of the provider `partner`): GPU-hours are the time each
machine ran times the GPUs its job had, and the notional value is what the rental accrued at its notional rate
(`gpu_microusd`, stored when it was rented). Members and the public see only "Partner compute"; admins also see each
site's `PTN-` code, from the instance's machine id (`PTN-1234/<machine key>`).
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeInstance, ComputeJob, PartnerAssignment, PartnerMachine, Project
from krater.partner.agent import polling
from krater.partner.machine_tokens import fingerprint
from krater.partner.notional import rate_microusd

PROVIDER = "partner"
TITLE = "Partner compute"
MICROUSD_PER_CENT = 10_000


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


def _rows(session: Session, *where):
    return session.execute(
        sa.select(
            ComputeInstance.created_at,
            ComputeInstance.provider_machine_id,
            ComputeInstance.run_seconds,
            ComputeInstance.accrued_microusd,
            ComputeJob.num_gpus,
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeInstance.provider == PROVIDER, *where)
    )


def _usage(run_seconds: int, accrued_microusd: int, num_gpus: int) -> Usage:
    return Usage(gpu_seconds=(run_seconds or 0) * max(num_gpus or 0, 1), notional_microusd=accrued_microusd or 0)


def for_project(session: Session, project: Project | uuid.UUID) -> Usage:
    """Everything `project` used of partner compute."""
    project_id = project.id if isinstance(project, Project) else project
    total = Usage()
    for _, _, run_seconds, accrued, num_gpus in _rows(session, ComputeJob.project_id == project_id):
        total += _usage(run_seconds, accrued, num_gpus)
    return total


@dataclass(frozen=True)
class Period:
    month: date  # its first day
    total: Usage
    by_site: dict[str, Usage]


def by_month(session: Session, *, since: datetime | None = None) -> list[Period]:
    """Partner compute's use per calendar month (UTC), newest first, in total and by site code. A rental counts in the
    month it started, all of it: at a site that is always open, one long rental can cross a month's end."""
    where = [ComputeInstance.created_at >= since] if since is not None else []
    months: dict[date, dict[str, Usage]] = defaultdict(lambda: defaultdict(Usage))
    for created_at, machine_id, run_seconds, accrued, num_gpus in _rows(session, *where):
        month = created_at.astimezone(UTC).date().replace(day=1)
        months[month][site_code(machine_id)] += _usage(run_seconds, accrued, num_gpus)
    periods = []
    for month in sorted(months, reverse=True):
        sites = dict(sorted(months[month].items()))
        total = Usage()
        for usage in sites.values():
            total += usage
        periods.append(Period(month=month, total=total, by_site=sites))
    return periods


@dataclass(frozen=True)
class MachineLine:
    machine: PartnerMachine
    jobs: int
    gpus_in_use: int
    #: The notional rate of one of its GPUs now, or `None` when the price history has none: it gets no work then.
    rate_microusd: int | None
    #: Whether its agent reported so lately that the scheduler gives it new jobs.
    polling: bool
    #: Whether it has had a job: `krater.partner.machine_tokens.remove` keeps such a machine.
    had_jobs: bool

    @property
    def fingerprint(self) -> str | None:
        """Of the token it asks for, for the admin who compares it with the machine's journal."""
        return fingerprint(self.machine.asked_sha256) if self.machine.asked_sha256 is not None else None


def machines(session: Session, *, now: datetime) -> list[MachineLine]:
    """Every partner machine whose agent has ever polled, by site and machine key, with its live jobs and its GPU's
    notional rate."""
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
    rates = {name: rate_microusd(session, name, now) for name in {row.gpu_name for row in rows}}
    return [
        MachineLine(row, *live.get(row.id, (0, 0)), rates[row.gpu_name], polling(row, now), row.id in used)
        for row in rows
    ]


__all__ = [
    "PROVIDER",
    "TITLE",
    "MachineLine",
    "Period",
    "Usage",
    "by_month",
    "codes_for_job",
    "for_project",
    "machines",
    "site_code",
]
