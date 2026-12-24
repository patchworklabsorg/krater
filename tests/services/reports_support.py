"""A program in January 2027 for the monthly report tests. Every date is set by hand, so no test depends on today."""

from __future__ import annotations

import itertools
from datetime import UTC, date, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    BudgetEntry,
    BudgetEntryKind,
    ComputeCluster,
    ComputeClusterState,
    ComputeEscalation,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    OspoolGrant,
    OspoolUsageDay,
    Project,
    ProjectMember,
    ProjectRevision,
    ProjectStatus,
    ProjectUpdate,
    Review,
    SpendSnapshot,
    SpendSource,
    User,
)
from krater.services.report_blocks import Month

JANUARY = Month.parse("2027-01")
#: Reports for January are going out: February 1, 10:05 Eastern.
SENDING = datetime(2027, 2, 1, 15, 5, tzinfo=UTC)
BASE_URL = "https://krater.test"
_labels = itertools.count()


def at(day: int, month: int = 1, year: int = 2027) -> datetime:
    return datetime(year, month, day, 12, tzinfo=UTC)


def age(session: Session, project: Project, when: datetime = datetime(2026, 11, 3, 12, tzinfo=UTC)) -> Project:
    """Move everything about the project so far to `when`, before the month the tests report on."""
    session.flush()
    session.execute(sa.update(Project).where(Project.id == project.id).values(created_at=when))
    of = ProjectRevision.project_id == project.id
    session.execute(sa.update(ProjectRevision).where(of).values(created_at=when, edited_at=when))
    submitted = sa.and_(of, ProjectRevision.submitted_at.is_not(None))
    session.execute(sa.update(ProjectRevision).where(submitted).values(submitted_at=when))
    session.execute(sa.update(BudgetEntry).where(BudgetEntry.project_id == project.id).values(created_at=when))
    session.execute(sa.update(ProjectMember).where(ProjectMember.project_id == project.id).values(accepted_at=when))
    revisions = sa.select(ProjectRevision.id).where(of)
    session.execute(sa.update(Review).where(Review.revision_id.in_(revisions)).values(created_at=when))
    session.expire_all()
    return project


def update(session: Session, project: Project, author: User, body: str, when: datetime) -> ProjectUpdate:
    row = ProjectUpdate(
        project_id=project.id, author_id=author.id, body=body, ceiling_cents=0, spent_cents=0, created_at=when
    )
    session.add(row)
    session.flush()
    return row


def spent(session: Session, project: Project, cents: int, when: datetime) -> None:
    session.add(
        SpendSnapshot(
            project_id=project.id, estimated_spend_cents=cents, source=SpendSource.VAST_ESTIMATE, taken_at=when
        )
    )
    session.flush()


def rental(
    session: Session,
    project: Project,
    when: datetime,
    *,
    provider: str = "vast",
    machine: str | None = None,
    hours: float = 1,
    gpus: int = 1,
    cents: int = 100,
    gpu: str = "RTX 4090",
    state: ComputeJobState = ComputeJobState.SUCCEEDED,
) -> ComputeJob:
    job = ComputeJob(
        project_id=project.id,
        submitter_id=project.submitter_id,
        kind=ComputeJobKind.JOB,
        name="train",
        provider=provider,
        image="ghcr.io/example/train:1",
        num_gpus=gpus,
        disk_gb=10,
        target_microusd=1_000,
        max_microusd=1_000,
        max_wait_minutes=60,
        on_max_wait=ComputeEscalation.CANCEL,
        max_runtime_minutes=60,
        state=state,
        queued_at=when,
        created_at=when,
    )
    session.add(job)
    session.flush()
    session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label=f"report-{next(_labels)}",
            provider=provider,
            provider_offer_id="1",
            provider_machine_id=machine,
            state=ComputeInstanceState.DESTROYED,
            gpu_name=gpu,
            interruptible=True,
            gpu_microusd=1_000,
            disk_microusd=0,
            run_seconds=int(hours * 3600),
            accrued_microusd=cents * 10_000,
            created_at=when,
        )
    )
    session.flush()
    return job


def together(session: Session, *jobs: ComputeJob) -> None:
    """Make `jobs` one cluster job: the first is its machine 1."""
    cluster = ComputeCluster(
        project_id=jobs[0].project_id,
        submitter_id=jobs[0].submitter_id,
        provider=jobs[0].provider,
        name="train",
        machines=len(jobs),
        state=ComputeClusterState(jobs[0].state.value),
    )
    session.add(cluster)
    session.flush()
    for number, job in enumerate(jobs, start=1):
        job.cluster_id, job.cluster_number = cluster.id, number
    session.flush()


def admins_tests(session: Session, admin: User) -> Project:
    """The admin's project for test runs (`krater.services.admin_tests`), with its budget since November."""
    since = datetime(2026, 11, 3, 12, tzinfo=UTC)
    project = Project(
        title="Admin test runs",
        submitter_id=admin.id,
        status=ProjectStatus.APPROVED,
        admin_test=True,
        created_at=since,
    )
    session.add(project)
    session.flush()
    session.add(
        BudgetEntry(
            project_id=project.id,
            kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
            amount_cents=2_000,
            actor_id=admin.id,
            created_at=since,
        )
    )
    session.flush()
    session.refresh(project)
    return project


def ospool_use(session: Session, project: Project, actor: User, days: dict[date, tuple[int, int]]) -> OspoolGrant:
    """An OSPool grant whose days used (GPU-hours, core-hours)."""
    grant = OspoolGrant(
        project_id=project.id,
        ospool_project_name=f"Ganymede{next(_labels)}",
        counted_from=date(2026, 11, 1),
        gpu_name="RTX4090",
        actor_id=actor.id,
        reason="Granted.",
    )
    session.add(grant)
    session.flush()
    for day, (gpu, core) in days.items():
        session.add(
            OspoolUsageDay(
                grant_id=grant.id,
                day=day,
                gpu_hours=Decimal(gpu),
                core_hours=Decimal(core),
                jobs=2,
                imported_at=at(2, 2),
            )
        )
    session.flush()
    return grant


def complete(session: Session, project: Project, when: datetime) -> Project:
    project.status, project.finished_at = ProjectStatus.COMPLETED, when
    session.flush()
    return project


def words(blocks: list[dict]) -> str:
    """Everything the blocks say, one piece per line."""
    out = []
    for block in blocks:
        out += [block[key] for key in ("text", "by", "url") if key in block]
        for item in block.get("items", ()):
            out.append(item if isinstance(item, str) else f"{item['label']}: {item['value']}")
    return "\n".join(out)
