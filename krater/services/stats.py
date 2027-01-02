"""Krater's totals over a period, for `/admin/stats`, and the one that anyone may read: the accelerator hours of all
time (docs/SPEC.md "Statistics").

Everything is read from records Krater already keeps, when somebody asks. Periods are whole UTC days. Admins' test
projects (`Project.admin_test`) are in no figure.

**Accelerator hours** are the time that machines ran times the GPUs the job had, and the GPU-hours that OSG reports for
projects it funds. `ComputeInstance.run_seconds` can't say them alone: it starts again at 0 when a stopped box is
resumed. So a machine's time is rebuilt from its events (`_ran`), which the scheduler writes in the same pass, and with
the same time, as each change of its state. A partner's machine is never paused, so `partner_usage` has its hours.

**Money.** Granted is the ledger without the reclaims: netting those would shrink what was granted each time a project
ends. Spending is how much each project's `SpendSnapshot` moved, also down, so that periods add up to the whole. Cash is
apart from what credits and partners gave, which is an estimate of its worth. A snapshot doesn't say which provider was
paid: `ProviderLine.cost_microusd` shares out each machine's own cost over the time it ran, and may differ a little.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import (
    BudgetEntry,
    BudgetEntryKind,
    ComputeCluster,
    ComputeEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobKind,
    HeldGrant,
    OspoolGrant,
    OspoolUsageDay,
    PastProject,
    Project,
    ProjectMember,
    ProjectRevision,
    ProjectStatus,
    ProjectUpdate,
    Review,
    RevisionKind,
    RevisionOutcome,
    SpendSnapshot,
)
from krater.models.compute_job import one_row_each
from krater.models.compute_market import ComputeWaitSample
from krater.services import partner_usage
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, ValidationFailed

MICROUSD_PER_CENT = 10_000
#: What the OSPool's hours are listed under, among the providers' names.
OSPOOL = "ospool"
#: A period of up to this many days is charted by day, a longer one by month.
DAILY_UP_TO = 92
TOP_PROJECTS = 10

#: The events after which a machine runs, and after which it doesn't (`krater.compute.scheduler`).
_STARTS = ("running", "resumed")
_STOPS = ("paused", "self_stopped", "stopped")

_REAL = Project.admin_test.is_(False)


# -- Periods -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Period:
    """Whole UTC days, both ends included."""

    first: date
    last: date

    @property
    def start(self) -> datetime:
        return datetime.combine(self.first, time(), tzinfo=UTC)

    @property
    def end(self) -> datetime:
        """The first moment after it."""
        return datetime.combine(self.last + timedelta(days=1), time(), tzinfo=UTC)

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1

    @property
    def before(self) -> Period:
        """As many days, right before it."""
        return Period(self.first - timedelta(days=self.days), self.first - timedelta(days=1))

    @property
    def by_day(self) -> bool:
        return self.days <= DAILY_UP_TO

    def buckets(self) -> list[Period]:
        """Its days, or its calendar months when it is long. The first and last month may be partial."""
        found, at = [], self.first
        while at <= self.last:
            last = at if self.by_day else (at.replace(day=1) + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            found.append(Period(at, min(last, self.last)))
            at = last + timedelta(days=1)
        return found

    def has(self, at: datetime | date | None) -> bool:
        if at is None:
            return False
        on = at.astimezone(UTC).date() if isinstance(at, datetime) else at
        return self.first <= on <= self.last


#: The choices of the page's time frame, in its order.
RANGES = {
    "7d": "7 days",
    "30d": "30 days",
    "90d": "90 days",
    "12m": "12 months",
    "all": "All time",
    "custom": "Your own dates",
}
DEFAULT_RANGE = "30d"


def first_day(session: Session, *, now: datetime) -> date:
    """The day of Krater's first record, which "All time" starts at."""
    project = session.scalar(sa.select(sa.func.min(Project.created_at)).where(_REAL))
    days = [
        project.astimezone(UTC).date() if project is not None else None,
        session.scalar(sa.select(sa.func.min(OspoolUsageDay.day))),
    ]
    return min((each for each in days if each is not None), default=now.astimezone(UTC).date())


def period(choice: str, *, began: date, now: datetime, first: str = "", last: str = "") -> Period:
    """The period that `choice` (a key of `RANGES`) names today. `began` is `first_day`; `first` and `last` are the
    dates typed for `custom`, which are cut to the days from then to today."""
    today = now.astimezone(UTC).date()
    if choice == "custom":
        try:
            start = date.fromisoformat(first) if first else began
            end = date.fromisoformat(last) if last else today
        except ValueError:
            raise ValidationFailed({"dates": "Give both dates as year-month-day."}) from None
        if start > end:
            raise ValidationFailed({"dates": "The first day is after the last one."})
        if start > today:
            raise ValidationFailed({"dates": "The first day hasn't come yet."})
        end = max(min(end, today), min(began, today))
        return Period(min(max(start, began), end), end)
    if choice == "all":
        return Period(min(began, today), today)
    if choice == "12m":
        return Period(date(today.year - (today.month < 12), today.month % 12 + 1, 1), today)
    days = {"7d": 7, "90d": 90}.get(choice, 30)
    return Period(today - timedelta(days=days - 1), today)


# -- Machines ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Machine:
    """One machine that one job had, when it ran, and what it cost."""

    project_id: uuid.UUID
    #: The job as people count them: the same for all the machines of a cluster.
    job: uuid.UUID
    provider: str
    #: A partner's `PTN-` code, else None.
    site: str | None
    gpu_name: str
    #: 0 for a job with no GPU, which has `cores`.
    gpus: int
    cores: int
    #: When it ran, oldest first.
    ran: tuple[tuple[datetime, datetime], ...]
    cost_microusd: int
    #: When it was rented: one that never ran may have cost something all the same.
    rented: datetime

    @property
    def total_seconds(self) -> int:
        return sum(int((end - start).total_seconds()) for start, end in self.ran)

    def _seconds_until(self, at: datetime) -> int:
        return sum(int((min(end, at) - start).total_seconds()) for start, end in self.ran if start < at)

    def _cost_until(self, at: datetime) -> int:
        total = self.total_seconds
        if not total:
            return self.cost_microusd if self.rented < at else 0
        return self.cost_microusd * self._seconds_until(at) // total

    def seconds(self, within: Period) -> int:
        if not self.ran or self.ran[-1][1] <= within.start or self.ran[0][0] >= within.end:
            return 0
        return self._seconds_until(within.end) - self._seconds_until(within.start)

    def cost(self, within: Period) -> int:
        """Its cost's share for the time it ran in `within`. Over periods that follow each other these add up to
        exactly the whole."""
        return self._cost_until(within.end) - self._cost_until(within.start)


def _ran(row, events: list[tuple[str, datetime]], now: datetime) -> tuple[tuple[datetime, datetime], ...]:
    """When a machine ran, from the events of its changes, oldest first."""
    info = providers.info(row.provider)
    gone = row.destroyed_at or now
    if info is not None and info.bills_up_to_terminate and row.destroy_requested_at is not None:
        gone = min(gone, row.destroy_requested_at)  # as `spend.accrue` counts it
    if not events:
        if row.run_seconds:
            began = row.running_since or row.created_at
            return ((began, began + timedelta(seconds=row.run_seconds)),)
        # It ended before a pass saw it running, but its runner had started, so it was up.
        began = row.runner_started_at
        return ((began, gone),) if began is not None and began < gone else ()
    ran, since = [], None
    for kind, at in events:
        if kind in _STARTS and since is None:
            since = at
        elif kind in _STOPS and since is not None:
            ran.append((since, at))
            since = None
    if since is not None:
        ran.append((since, gone))
    return tuple((start, end) for start, end in ran if end > start)


def machines(session: Session, *, now: datetime, within: Period | None = None) -> list[Machine]:
    """Every machine that Krater rented, or those that it had at some time `within`. Not the OSPool's: Krater rents
    none there."""
    where = [_REAL, ComputeInstance.provider != partner_usage.PROVIDER]
    if within is not None:
        where += [
            ComputeInstance.created_at < within.end,
            sa.or_(ComputeInstance.destroyed_at.is_(None), ComputeInstance.destroyed_at > within.start),
        ]
    joined = (
        sa.select(ComputeInstance.id)
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .join(Project, Project.id == ComputeJob.project_id)
        .where(*where)
    )
    events: dict[uuid.UUID, list[tuple[str, datetime]]] = defaultdict(list)
    for instance_id, kind, at in session.execute(
        sa.select(ComputeEvent.instance_id, ComputeEvent.kind, ComputeEvent.at)
        .where(ComputeEvent.instance_id.in_(joined), ComputeEvent.kind.in_((*_STARTS, *_STOPS)))
        .order_by(ComputeEvent.seq)
    ):
        events[instance_id].append((kind, at))
    rows = session.execute(
        joined.with_only_columns(
            ComputeInstance.id,
            ComputeJob.project_id,
            sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id).label("job"),
            ComputeInstance.provider,
            ComputeInstance.gpu_name,
            ComputeJob.num_gpus,
            ComputeJob.cpu_cores,
            ComputeInstance.created_at,
            ComputeInstance.running_since,
            ComputeInstance.runner_started_at,
            ComputeInstance.run_seconds,
            ComputeInstance.destroy_requested_at,
            ComputeInstance.destroyed_at,
            ComputeInstance.accrued_microusd,
        ).order_by(ComputeInstance.created_at, ComputeInstance.id)
    )
    found = [
        Machine(
            project_id=row.project_id,
            job=row.job,
            provider=row.provider,
            site=None,
            gpu_name=row.gpu_name,
            gpus=row.num_gpus,
            cores=row.cpu_cores or 0,
            ran=_ran(row, events[row.id], now),
            cost_microusd=row.accrued_microusd,
            rented=row.created_at,
        )
        for row in rows
    ]
    lent = partner_usage.rentals(
        session,
        ComputeJob.project_id.in_(sa.select(Project.id).where(_REAL)),
        start=within.start if within is not None else None,
        end=within.end if within is not None else None,
    )
    for each in lent:
        ended = each.began + timedelta(seconds=each.run_seconds)
        found.append(
            Machine(
                project_id=each.project_id,
                job=each.job,
                provider=partner_usage.PROVIDER,
                site=each.site,
                gpu_name=each.gpu_name,
                gpus=each.gpus,
                cores=0,
                ran=((each.began, ended),) if each.run_seconds else (),
                cost_microusd=each.notional_microusd,
                rented=each.began,
            )
        )
    return found


@dataclass(frozen=True)
class OspoolDay:
    project_id: uuid.UUID
    day: date
    gpu_hours: Decimal
    cpu_core_hours: Decimal
    worth_cents: int
    jobs: int


def _ospool_days(session: Session, within: Period | None = None) -> list[OspoolDay]:
    query = (
        sa.select(OspoolUsageDay, OspoolGrant.project_id)
        .join(OspoolGrant, OspoolGrant.id == OspoolUsageDay.grant_id)
        .join(Project, Project.id == OspoolGrant.project_id)
        .where(_REAL)
    )
    if within is not None:
        query = query.where(OspoolUsageDay.day.between(within.first, within.last))
    return [
        OspoolDay(project_id, row.day, row.gpu_hours, row.cpu_core_hours or Decimal(0), row.worth_cents or 0, row.jobs)
        for row, project_id in session.execute(query)
    ]


def _tenth(hours: Decimal) -> Decimal:
    return hours.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _hours(seconds: int) -> Decimal:
    return Decimal(seconds) / 3600


def total_accelerator_hours(session: Session, *, now: datetime) -> Decimal:
    """The accelerator hours of all time, to a tenth: the one figure here that is public. It names nobody and nothing,
    and says no more than this one number."""
    seconds = sum(each.total_seconds * each.gpus for each in machines(session, now=now))
    return _tenth(_hours(seconds) + sum((day.gpu_hours for day in _ospool_days(session)), Decimal(0)))


# -- The page ----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Move:
    """What a project's spend moved by on one UTC day, in cents."""

    project_id: uuid.UUID
    day: date
    cash: int
    other: int


def _spend_moves(session: Session, within: Period) -> list[Move]:
    cash = sa.func.coalesce(SpendSnapshot.cash_spend_cents, SpendSnapshot.estimated_spend_cents)
    order = {"partition_by": SpendSnapshot.project_id, "order_by": (SpendSnapshot.taken_at, SpendSnapshot.id)}
    moved = (
        sa.select(
            SpendSnapshot.project_id,
            sa.cast(sa.func.timezone("UTC", SpendSnapshot.taken_at), sa.Date).label("day"),
            (
                SpendSnapshot.estimated_spend_cents
                - sa.func.coalesce(sa.func.lag(SpendSnapshot.estimated_spend_cents).over(**order), 0)
            ).label("total"),
            (cash - sa.func.coalesce(sa.func.lag(cash).over(**order), 0)).label("cash"),
        )
        .join(Project, Project.id == SpendSnapshot.project_id)
        .where(_REAL, SpendSnapshot.taken_at < within.end)
        .subquery()
    )
    rows = session.execute(
        sa.select(moved.c.project_id, moved.c.day, sa.func.sum(moved.c.total), sa.func.sum(moved.c.cash))
        .where(moved.c.day >= within.first)
        .group_by(moved.c.project_id, moved.c.day)
    )
    return [Move(project_id, day, int(paid), int(total) - int(paid)) for project_id, day, total, paid in rows]


@dataclass(frozen=True)
class Figures:
    """One period's headline numbers."""

    accelerator_hours: Decimal = Decimal(0)
    core_hours: Decimal = Decimal(0)
    granted_cents: int = 0
    returned_cents: int = 0
    cash_cents: int = 0
    #: What credits, partners and the OSPool gave, as Krater values it.
    donated_cents: int = 0
    active_projects: int = 0
    people: int = 0
    jobs: int = 0
    boxes: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    wait_seconds: int | None = None
    submitted: int = 0
    approved: int = 0
    completed: int = 0
    #: Projects from before Krater, which have no grants or hours here.
    past_completed: int = 0
    decision_seconds: int | None = None
    average_grant_cents: int | None = None

    @property
    def success_percent(self) -> int | None:
        """Of the jobs that ended by themselves. A cancelled one did neither."""
        ended = self.succeeded + self.failed
        return round(100 * self.succeeded / ended) if ended else None


@dataclass(frozen=True)
class Bucket:
    period: Period
    accelerator_hours: Decimal
    granted_cents: int
    cash_cents: int
    donated_cents: int


@dataclass
class Line:
    """A row of a table: a GPU model, a provider or a partner site."""

    name: str
    gpu_hours: Decimal = Decimal(0)
    core_hours: Decimal = Decimal(0)
    cost_microusd: int = 0
    jobs: set = field(default_factory=set)
    #: Jobs that Krater knows only the number of.
    more_jobs: int = 0

    @property
    def job_count(self) -> int:
        return len(self.jobs) + self.more_jobs

    @property
    def cost_cents(self) -> int:
        return int((Decimal(self.cost_microusd) / MICROUSD_PER_CENT).quantize(Decimal(1), rounding=ROUND_HALF_UP))


@dataclass
class ProjectLine:
    project_id: uuid.UUID
    title: str = ""
    gpu_hours: Decimal = Decimal(0)
    cash_cents: int = 0
    donated_cents: int = 0

    @property
    def spend_cents(self) -> int:
        return self.cash_cents + self.donated_cents


@dataclass(frozen=True)
class Stats:
    period: Period
    now: Figures
    #: The same number of days before it; None when Krater has no records of all of them.
    before: Figures | None
    buckets: list[Bucket]
    gpus: list[Line]
    providers: list[Line]
    sites: list[Line]
    top_by_hours: list[ProjectLine]
    top_by_spend: list[ProjectLine]
    #: Approved budget that waits for a hold to clear, now and not in the period.
    held_cents: int


@dataclass(frozen=True)
class _Records:
    """What the figures of any period in the window are counted from."""

    machines: list[Machine]
    ospool: list[OspoolDay]
    moves: list[Move]
    #: Kind, signed cents, when.
    ledger: list[tuple[BudgetEntryKind, int, datetime]]
    #: Kind, its state's name, when it started and ended.
    jobs: list[tuple[ComputeJobKind, str, datetime | None, datetime | None]]
    #: When it ended, and how long it was.
    waits: list[tuple[datetime, int]]
    #: Project, when: what its team submitted or posted.
    activity: list[tuple[uuid.UUID, datetime]]
    teams: dict[uuid.UUID, set[uuid.UUID]]
    submitted: list[datetime]
    approved: list[datetime]
    completed: list[datetime]
    past: list[date | None]
    #: When it was decided, and how long after the submission.
    decisions: list[tuple[datetime, int]]


def _read(session: Session, window: Period, *, now: datetime) -> _Records:
    def in_window(column) -> sa.ColumnElement[bool]:
        return sa.and_(column >= window.start, column < window.end)

    jobs = session.execute(
        sa.select(
            ComputeJob.kind,
            sa.func.coalesce(sa.cast(ComputeCluster.state, sa.Text), sa.cast(ComputeJob.state, sa.Text)),
            sa.func.coalesce(ComputeCluster.started_at, ComputeJob.started_at),
            sa.func.coalesce(ComputeCluster.ended_at, ComputeJob.ended_at),
        )
        .join(Project, Project.id == ComputeJob.project_id)
        .outerjoin(ComputeCluster, ComputeCluster.id == ComputeJob.cluster_id)
        .where(_REAL, one_row_each())
    )
    waits = session.execute(
        sa.select(ComputeWaitSample.ended_at, ComputeWaitSample.waited_seconds)
        .join(ComputeJob, ComputeJob.id == ComputeWaitSample.job_id)
        .join(Project, Project.id == ComputeJob.project_id)
        .where(_REAL, one_row_each(), ComputeWaitSample.outcome == "rented", in_window(ComputeWaitSample.ended_at))
    )
    submissions = (
        sa.select(ProjectRevision.project_id, ProjectRevision.submitted_at)
        .join(Project, Project.id == ProjectRevision.project_id)
        .where(_REAL, in_window(ProjectRevision.submitted_at))
    )
    updates = (
        sa.select(ProjectUpdate.project_id, ProjectUpdate.created_at)
        .join(Project, Project.id == ProjectUpdate.project_id)
        .where(_REAL, in_window(ProjectUpdate.created_at))
    )
    teams: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    for project_id, user_id in session.execute(sa.select(Project.id, Project.submitter_id).where(_REAL)):
        teams[project_id].add(user_id)
    for project_id, user_id in session.execute(
        sa.select(ProjectMember.project_id, ProjectMember.user_id).where(ProjectMember.accepted_at.is_not(None))
    ):
        if project_id in teams:
            teams[project_id].add(user_id)

    # Revisions from before `decided_at` have their last review's time.
    reviewed = (
        sa.select(sa.func.max(Review.created_at)).where(Review.revision_id == ProjectRevision.id).scalar_subquery()
    )
    submitted: dict[uuid.UUID, datetime] = {}
    approved: dict[uuid.UUID, datetime] = {}
    finished: dict[uuid.UUID, datetime] = {}
    decisions = []
    for project_id, kind, outcome, sent, decided in session.execute(
        sa.select(
            ProjectRevision.project_id,
            ProjectRevision.kind,
            ProjectRevision.outcome,
            ProjectRevision.submitted_at,
            sa.func.coalesce(ProjectRevision.decided_at, reviewed),
        )
        .join(Project, Project.id == ProjectRevision.project_id)
        .where(_REAL, ProjectRevision.submitted_at.is_not(None))
        .order_by(ProjectRevision.submitted_at)
    ):
        if outcome in (RevisionOutcome.APPROVED, RevisionOutcome.REJECTED) and decided is not None:
            decisions.append((decided, max(int((decided - sent).total_seconds()), 0)))
        if kind is RevisionKind.PROPOSAL:
            submitted.setdefault(project_id, sent)
            if outcome is RevisionOutcome.APPROVED:
                approved.setdefault(project_id, decided or sent)
        elif kind is RevisionKind.COMPLETION and outcome is RevisionOutcome.APPROVED:
            finished[project_id] = decided or sent
    completed = [
        ended or finished.get(project_id) or updated
        for project_id, ended, updated in session.execute(
            sa.select(Project.id, Project.finished_at, Project.updated_at).where(
                _REAL, Project.status == ProjectStatus.COMPLETED
            )
        )
    ]
    return _Records(
        machines=machines(session, now=now, within=window),
        ospool=_ospool_days(session, window),
        moves=_spend_moves(session, window),
        ledger=[
            tuple(row)
            for row in session.execute(
                sa.select(BudgetEntry.kind, BudgetEntry.amount_cents, BudgetEntry.created_at)
                .join(Project, Project.id == BudgetEntry.project_id)
                .where(_REAL, in_window(BudgetEntry.created_at))
            )
        ],
        jobs=[tuple(row) for row in jobs],
        waits=[tuple(row) for row in waits],
        activity=[tuple(row) for query in (submissions, updates) for row in session.execute(query)],
        teams=teams,
        submitted=list(submitted.values()),
        approved=list(approved.values()),
        completed=completed,
        past=list(session.scalars(sa.select(PastProject.finished_on).where(PastProject.published_at.is_not(None)))),
        decisions=decisions,
    )


def _typical(values: Iterable[int]) -> int | None:
    found = list(values)
    return int(median(found)) if found else None


def _accelerator_hours(records: _Records, within: Period) -> Decimal:
    seconds = sum(each.seconds(within) * each.gpus for each in records.machines)
    return _tenth(_hours(seconds) + sum((d.gpu_hours for d in records.ospool if within.has(d.day)), Decimal(0)))


def _money(records: _Records, within: Period) -> tuple[int, int, int]:
    """Granted, cash spent, and the worth of what was given, in cents."""
    granted = sum(c for kind, c, at in records.ledger if kind is not BudgetEntryKind.RECLAIM and within.has(at))
    moves = [each for each in records.moves if within.has(each.day)]
    given = sum(each.worth_cents for each in records.ospool if within.has(each.day))
    return granted, sum(each.cash for each in moves), sum(each.other for each in moves) + given


def _figures(records: _Records, within: Period, *, all_time: bool) -> Figures:
    granted, cash, donated = _money(records, within)
    days = [each for each in records.ospool if within.has(each.day)]
    cores = sum(each.seconds(within) * each.cores for each in records.machines if not each.gpus)
    active = {each.project_id for each in records.machines if each.seconds(within)}
    active |= {each.project_id for each in days if each.gpu_hours or each.cpu_core_hours}
    active |= {project_id for project_id, at in records.activity if within.has(at)}
    started = [kind for kind, _, at, _ in records.jobs if within.has(at)]
    ended = [state for kind, state, _, at in records.jobs if kind is ComputeJobKind.JOB and within.has(at)]
    first_grants = [c for kind, c, at in records.ledger if kind is BudgetEntryKind.INITIAL_APPROVAL and within.has(at)]
    return Figures(
        accelerator_hours=_accelerator_hours(records, within),
        core_hours=_tenth(_hours(cores) + sum((each.cpu_core_hours for each in days), Decimal(0))),
        granted_cents=granted,
        returned_cents=-sum(c for kind, c, at in records.ledger if kind is BudgetEntryKind.RECLAIM and within.has(at)),
        cash_cents=cash,
        donated_cents=donated,
        active_projects=len(active),
        people=len(set().union(*(records.teams[project_id] for project_id in active))),
        jobs=started.count(ComputeJobKind.JOB),
        boxes=started.count(ComputeJobKind.BOX),
        succeeded=ended.count("succeeded"),
        failed=ended.count("failed"),
        cancelled=ended.count("cancelled"),
        wait_seconds=_typical(waited for at, waited in records.waits if within.has(at)),
        submitted=sum(within.has(at) for at in records.submitted),
        approved=sum(within.has(at) for at in records.approved),
        completed=sum(within.has(at) for at in records.completed),
        # One with no known month is in no period but all of them.
        past_completed=len(records.past) if all_time else sum(within.has(at) for at in records.past),
        decision_seconds=_typical(took for at, took in records.decisions if within.has(at)),
        average_grant_cents=round(sum(first_grants) / len(first_grants)) if first_grants else None,
    )


def _provider_title(name: str) -> str:
    info = providers.info(name)
    return info.title if info is not None else name


def _lines(records: _Records, within: Period) -> tuple[list[Line], list[Line], list[Line]]:
    """The hours and cost in `within` by GPU model, by provider and by partner site, most hours first."""
    by_gpu: dict[str, Line] = {}
    by_provider: dict[str, Line] = {}
    by_site: dict[str, Line] = {}
    for each in records.machines:
        seconds, cost = each.seconds(within), each.cost(within)
        if not seconds and not cost:
            continue
        lines = [by_provider.setdefault(each.provider, Line(_provider_title(each.provider)))]
        if each.gpus:
            lines.append(by_gpu.setdefault(each.gpu_name, Line(each.gpu_name)))
        if each.site is not None:
            lines.append(by_site.setdefault(each.site, Line(each.site)))
        for line in lines:
            line.gpu_hours += _hours(seconds * each.gpus)
            line.core_hours += _hours(seconds * each.cores) if not each.gpus else 0
            line.cost_microusd += cost
            if seconds:
                line.jobs.add(each.job)
    for day in records.ospool:
        if not within.has(day.day):
            continue
        lines = [by_provider.setdefault(OSPOOL, Line("OSPool"))]
        if day.gpu_hours:
            lines.append(by_gpu.setdefault(OSPOOL, Line("Model not reported (OSPool)")))
        for line in lines:
            line.gpu_hours += day.gpu_hours
        lines[0].core_hours += day.cpu_core_hours
        lines[0].cost_microusd += day.worth_cents * MICROUSD_PER_CENT
        lines[0].more_jobs += day.jobs
    return tuple(
        sorted(found.values(), key=lambda line: (-line.gpu_hours, -line.core_hours, line.name))
        for found in (by_gpu, by_provider, by_site)
    )


def _top(session: Session, records: _Records, within: Period) -> tuple[list[ProjectLine], list[ProjectLine]]:
    """The projects with the most accelerator hours in `within`, and those that used the most money or its worth."""
    found: dict[uuid.UUID, ProjectLine] = {}

    def line(project_id: uuid.UUID) -> ProjectLine:
        return found.setdefault(project_id, ProjectLine(project_id))

    for each in records.machines:
        line(each.project_id).gpu_hours += _hours(each.seconds(within) * each.gpus)
    for day in records.ospool:
        if within.has(day.day):
            line(day.project_id).gpu_hours += day.gpu_hours
            line(day.project_id).donated_cents += day.worth_cents
    for move in records.moves:
        if within.has(move.day):
            line(move.project_id).cash_cents += move.cash
            line(move.project_id).donated_cents += move.other
    by_hours = sorted((x for x in found.values() if x.gpu_hours > 0), key=lambda x: (-x.gpu_hours, str(x.project_id)))
    by_spend = sorted(
        (x for x in found.values() if x.spend_cents > 0), key=lambda x: (-x.spend_cents, str(x.project_id))
    )
    by_hours, by_spend = by_hours[:TOP_PROJECTS], by_spend[:TOP_PROJECTS]
    shown = {each.project_id for each in (*by_hours, *by_spend)}
    titles = dict(session.execute(sa.select(Project.id, Project.title).where(Project.id.in_(shown))).all())
    for each in (*by_hours, *by_spend):
        each.title = titles[each.project_id]
    return by_hours, by_spend


def read(
    session: Session, actor: Actor, chosen: Period, *, began: date, now: datetime, all_time: bool = False
) -> Stats:
    """The statistics of `chosen`. Admins only: they name projects, partner sites and the OSPool."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may see Krater's statistics.")
    before = chosen.before if not all_time and chosen.before.first >= began else None
    records = _read(session, Period(before.first if before is not None else chosen.first, chosen.last), now=now)
    buckets = [Bucket(each, _accelerator_hours(records, each), *_money(records, each)) for each in chosen.buckets()]
    gpus, by_provider, sites = _lines(records, chosen)
    by_hours, by_spend = _top(session, records, chosen)
    held = session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(HeldGrant.amount_cents), 0))
        .join(Project, Project.id == HeldGrant.project_id)
        .where(_REAL, HeldGrant.released_at.is_(None), HeldGrant.cancelled_at.is_(None))
    )
    return Stats(
        period=chosen,
        now=_figures(records, chosen, all_time=all_time),
        before=_figures(records, before, all_time=False) if before is not None else None,
        buckets=buckets,
        gpus=gpus,
        providers=by_provider,
        sites=sites,
        top_by_hours=by_hours,
        top_by_spend=by_spend,
        held_cents=int(held or 0),
    )


__all__ = [
    "DEFAULT_RANGE",
    "RANGES",
    "Bucket",
    "Figures",
    "Line",
    "Machine",
    "Period",
    "ProjectLine",
    "Stats",
    "first_day",
    "machines",
    "period",
    "read",
    "total_accelerator_hours",
]
