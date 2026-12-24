"""What the monthly reports say (docs/SPEC.md "Monthly reports"): to members, to the parents and guardians of members
under 18, and to reviewers and admins. The partners' reports are in `krater.services.partner_reports`.

Reads Krater's own records and returns text. It names no member: Krater stores no names, and a report is kept as it was
written. Progress updates are quoted as the team wrote them, so they may name a teammate."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.models import (
    BudgetEntry,
    BudgetEntryKind,
    ComputeInstance,
    ComputeJob,
    ComputeJobState,
    OspoolGrant,
    OspoolUsageDay,
    Project,
    ProjectRevision,
    ProjectStatus,
    ProjectUpdate,
    Review,
    RevisionKind,
    RevisionOutcome,
    SpendSnapshot,
    User,
)
from krater.services import grants, ops_alerts, projects
from krater.services.actor import Actor
from krater.services.report_blocks import Month, Report, count, day, dollars, line

MICROUSD_PER_CENT = 10_000
#: Updates quoted per project, newest first.
UPDATES_SHOWN = 10
UNTITLED = "Untitled proposal"
FINISHED = (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)

#: A project's status, for someone who doesn't use Krater.
STATUS_TEXT = {
    ProjectStatus.DRAFT: "Being written, not submitted yet",
    ProjectStatus.PENDING_REVIEW: "Waiting for review",
    ProjectStatus.CHANGES_REQUESTED: "Reviewers asked for changes",
    ProjectStatus.APPROVED: "Approved",
    ProjectStatus.PENDING_COMPLETION_REVIEW: "Finished, waiting for the final review",
    ProjectStatus.COMPLETION_CHANGES_REQUESTED: "Finished, reviewers asked for changes to the write-up",
    ProjectStatus.COMPLETED: "Completed",
    ProjectStatus.WITHDRAWN: "Withdrawn",
}
_SUBMITTED = {
    RevisionKind.PROPOSAL: "Proposal submitted for review",
    RevisionKind.AMENDMENT: "Change to the project submitted for review",
    RevisionKind.COMPLETION: "Finished project submitted for review",
}

#: Admins' own test projects (`krater.services.admin_tests`): no report names or counts them. Only what their machines
#: cost is in the admins' spending by provider, because it is real money.
ADMIN_TESTS = sa.select(Project.id).where(Project.admin_test.is_(True))
#: What counts as one job: a cluster job has a `ComputeJob` row for each of its machines.
ONE_JOB = sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id)


def summary_of(project: Project) -> str:
    """The team's one-paragraph summary: the approved one, else the newest."""
    revision = project.approved_revision or project.current_revision
    return revision.summary if revision is not None else ""


def spend_at(session: Session, project_id: uuid.UUID, at: datetime) -> int:
    """What the project had spent by `at`, in cents."""
    spent = session.scalar(
        sa.select(SpendSnapshot.estimated_spend_cents)
        .where(SpendSnapshot.project_id == project_id, SpendSnapshot.taken_at < at)
        .order_by(SpendSnapshot.taken_at.desc())
        .limit(1)
    )
    return int(spent or 0)


def _budget_at(session: Session, project_id: uuid.UUID, at: datetime) -> int:
    total = session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(BudgetEntry.amount_cents), 0)).where(
            BudgetEntry.project_id == project_id, BudgetEntry.created_at < at
        )
    )
    return int(total or 0)


def in_month(column, month: Month):
    return sa.and_(column >= month.start, column < month.end)


@dataclass(frozen=True)
class ProjectMonth:
    """One project's month."""

    project: Project
    updates: list[ProjectUpdate]
    submitted: list[ProjectRevision]
    jobs: int
    spent_cents: int
    spent_so_far_cents: int
    budget_cents: int
    #: Hours on a partner's own system, outside Krater (an OSPool grant). `None` without a grant.
    grant_gpu_hours: Decimal | None
    grant_core_hours: Decimal
    touched: bool

    @property
    def active(self) -> bool:
        """Whether anything happened on it in the month."""
        return bool(
            self.updates
            or self.submitted
            or self.jobs
            or self.spent_cents > 0
            or self.grant_gpu_hours
            or self.grant_core_hours
            or self.touched
        )


def project_month(session: Session, project: Project, month: Month) -> ProjectMonth:
    updates = session.scalars(
        sa.select(ProjectUpdate)
        .where(ProjectUpdate.project_id == project.id, in_month(ProjectUpdate.created_at, month))
        .order_by(ProjectUpdate.created_at.desc())
    ).all()
    submitted = session.scalars(
        sa.select(ProjectRevision)
        .where(ProjectRevision.project_id == project.id, in_month(ProjectRevision.submitted_at, month))
        .order_by(ProjectRevision.submitted_at)
    ).all()
    edited = session.scalar(
        sa.select(
            sa.exists().where(ProjectRevision.project_id == project.id, in_month(ProjectRevision.edited_at, month))
        )
    )
    jobs = session.scalar(
        sa.select(sa.func.count(sa.distinct(ONE_JOB))).where(
            ComputeJob.project_id == project.id, in_month(ComputeJob.created_at, month)
        )
    )
    grant_id = session.scalar(sa.select(OspoolGrant.id).where(OspoolGrant.project_id == project.id))
    gpu_hours, core_hours = None, Decimal(0)
    if grant_id is not None:
        gpu_hours, core_hours = session.execute(
            sa.select(
                sa.func.coalesce(sa.func.sum(OspoolUsageDay.gpu_hours), 0),
                sa.func.coalesce(sa.func.sum(OspoolUsageDay.core_hours), 0),
            ).where(
                OspoolUsageDay.grant_id == grant_id,
                OspoolUsageDay.day >= month.first,
                OspoolUsageDay.day <= month.last_day,
            )
        ).one()
    before, after = spend_at(session, project.id, month.start), spend_at(session, project.id, month.end)
    return ProjectMonth(
        project=project,
        updates=list(updates),
        submitted=list(submitted),
        jobs=int(jobs or 0),
        spent_cents=max(after - before, 0),
        spent_so_far_cents=after,
        budget_cents=_budget_at(session, project.id, month.end),
        grant_gpu_hours=gpu_hours,
        grant_core_hours=Decimal(core_hours),
        touched=bool(edited)
        or month.start <= project.created_at < month.end
        or (project.finished_at is not None and month.start <= project.finished_at < month.end),
    )


def member_months(session: Session, user: User, month: Month) -> list[ProjectMonth]:
    """The member's projects as they went in the month, or nothing when nobody touched any of them. A project that
    ended before the month, or that they joined after it, is left out."""
    rows = []
    for project in projects.list_projects_for_user(session, user_id=user.id):
        joined = next((row.accepted_at for row in project.members if row.user_id == user.id), None)
        if (joined or project.created_at) >= month.end:
            continue
        row = project_month(session, project, month)
        if row.active or project.status not in FINISHED:
            rows.append(row)
    if not any(row.active for row in rows):
        return []
    # What moved comes first, then the rest, each in the order the member's own page has.
    return sorted(rows, key=lambda row: not row.active)


def _hours(hours: Decimal) -> str:
    return f"{hours:,.1f}"


def _budget_facts(session: Session, row: ProjectMonth) -> list[tuple[str, str]]:
    if not row.budget_cents and not row.spent_so_far_cents:
        # A partner's grant has no dollars, and a project still in review has no budget to speak of.
        return []
    return [
        ("Budget used this month", dollars(row.spent_cents)),
        ("Budget used so far", f"{dollars(row.spent_so_far_cents)} of {dollars(row.budget_cents)}"),
    ]


def _project_section(session: Session, report: Report, row: ProjectMonth, *, for_member: bool) -> None:
    project = row.project
    report.heading(project.title or UNTITLED)
    report.text(summary_of(project))
    facts = [("Status", STATUS_TEXT[project.status])]
    facts += [(_SUBMITTED[revision.kind], day(revision.submitted_at)) for revision in row.submitted]
    facts += _budget_facts(session, row)
    if row.jobs:
        facts.append(("Compute", f"{count(row.jobs, 'job')} started"))
    if row.grant_gpu_hours or row.grant_core_hours:
        # The team knows who gives its grant; a parent reads "partner" (docs/SPEC.md "OSPool grants").
        name = "OSPool" if for_member else "a partner's compute"
        used = [f"{_hours(row.grant_gpu_hours)} GPU-hours"] if row.grant_gpu_hours else []
        used += [f"{_hours(row.grant_core_hours)} CPU core-hours"] if row.grant_core_hours else []
        facts.append((f"Used on {name}", " and ".join(used)))
    if not row.active:
        facts.append(("This month", "No activity"))
    report.facts(facts)
    for update in row.updates[:UPDATES_SHOWN]:
        report.quote(update.body, f"Progress update from the team, {day(update.created_at)}")
    if len(row.updates) > UPDATES_SHOWN:
        report.text(f"And {count(len(row.updates) - UPDATES_SHOWN, 'earlier update')}.")


def member_report(session: Session, user: User, month: Month, *, base_url: str) -> Report | None:
    """The member's month, or `None` when nothing happened on any of their projects."""
    rows = member_months(session, user, month)
    if not rows:
        return None
    report = Report(f"Your Ganymede projects in {month.label}")
    report.text(f"This is what happened on your projects in {month.label}.")
    for row in rows:
        _project_section(session, report, row, for_member=True)
    report.link("Open Krater", base_url.rstrip("/") + "/")
    return report


def guardian_report(session: Session, user: User, month: Month) -> Report | None:
    """The same month, for the member's parents or guardians. No link: they have no Krater account."""
    rows = member_months(session, user, month)
    if not rows:
        return None
    report = Report(f"Project Ganymede in {month.label}: monthly report")
    report.text(
        "Project Ganymede gives young people the computing power to build their own projects. Teams apply, reviewers "
        f"approve a budget, and the budget pays for rented computers. This is what happened in {month.label}."
    )
    for row in rows:
        _project_section(session, report, row, for_member=False)
    report.text("Teams write the summaries and progress updates themselves. The member can read this report in Krater.")
    return report


# -- Reviewers and admins ----------------------------------------------------------------------------------------


def _count(session: Session, column, *where) -> int:
    return int(session.scalar(sa.select(sa.func.count(sa.distinct(column))).where(*where)) or 0)


def _program_section(session: Session, report: Report, month: Month) -> None:
    before = (
        sa.select(SpendSnapshot.project_id)
        .where(in_month(SpendSnapshot.taken_at, month), SpendSnapshot.project_id.not_in(ADMIN_TESTS))
        .distinct()
    )
    spent = 0
    for project_id in session.scalars(before):
        spent += max(spend_at(session, project_id, month.end) - spend_at(session, project_id, month.start), 0)
    granted = session.scalar(
        sa.select(sa.func.coalesce(sa.func.sum(BudgetEntry.amount_cents), 0)).where(
            in_month(BudgetEntry.created_at, month), BudgetEntry.project_id.not_in(ADMIN_TESTS)
        )
    )
    running = _count(session, Project.id, Project.status == ProjectStatus.APPROVED, Project.admin_test.is_(False))
    report.heading("The program")
    report.facts(
        [
            ("Approved projects running now", f"{running:,}"),
            (
                "Proposals submitted",
                f"{_count(session, ProjectRevision.project_id, ProjectRevision.kind == RevisionKind.PROPOSAL, in_month(ProjectRevision.submitted_at, month)):,}",  # noqa: E501
            ),
            (
                "Projects given their first budget",
                f"{_count(session, BudgetEntry.project_id, BudgetEntry.kind == BudgetEntryKind.INITIAL_APPROVAL, in_month(BudgetEntry.created_at, month)):,}",  # noqa: E501
            ),
            (
                "Projects completed",
                f"{_count(session, Project.id, Project.status == ProjectStatus.COMPLETED, in_month(Project.finished_at, month)):,}",  # noqa: E501
            ),
            ("Reviews written", f"{_count(session, Review.id, in_month(Review.created_at, month)):,}"),
            ("Budget added, less budget taken back", dollars(int(granted or 0))),
            ("Budget used", dollars(spent)),
        ]
    )


def _waiting_since(revision: ProjectRevision, now: datetime) -> str:
    days = (now - revision.submitted_at).days
    return "since today" if days < 1 else f"for {count(days, 'day')}"


def _queue_section(session: Session, report: Report, actor: Actor, *, base_url: str, now: datetime) -> None:
    report.heading("Waiting for your review" if actor.is_reviewer else "Waiting for review")
    if actor.is_reviewer:
        # Never a project the reviewer is on, or one they already decided (`projects.review_queue`).
        queue = projects.review_queue(session, actor)
    else:
        queue = session.scalars(
            sa.select(ProjectRevision)
            .join(Project, Project.current_revision_id == ProjectRevision.id)
            .where(
                ProjectRevision.submitted_at.is_not(None),
                ProjectRevision.outcome == RevisionOutcome.PENDING,
                Project.status.not_in(FINISHED),
            )
            .order_by(ProjectRevision.submitted_at)
        ).all()
    if not queue:
        report.text("Nothing is waiting.")
        return
    report.list(
        [
            f"{line(revision.project.title or UNTITLED, 200)} ({revision.kind.value}), {_waiting_since(revision, now)}"
            for revision in queue
        ]
    )
    if actor.is_reviewer:
        report.link("Open the review queue", base_url.rstrip("/") + "/reviews")


def stalled(session: Session, month: Month) -> list[Project]:
    """Approved projects with budget left that nobody touched in the month: no job, update, submission or spend. One
    that got its budget during the month, or whose funding is on hold, isn't stalled."""
    candidates = session.scalars(
        sa.select(Project)
        .where(
            Project.status == ProjectStatus.APPROVED,
            Project.funding_hold.is_(None),
            Project.admin_test.is_(False),
        )
        .order_by(Project.title)
    ).all()
    rows = []
    for project in candidates:
        row = project_month(session, project, month)
        if row.active or grants.pending(session, project) is not None:
            continue
        if _budget_at(session, project.id, month.start) > row.spent_so_far_cents:
            rows.append(project)
    return rows


def _stalled_section(session: Session, report: Report, month: Month) -> None:
    report.heading("Approved projects with no activity")
    rows = stalled(session, month)
    if not rows:
        report.text(f"Every approved project with budget left was active in {month.label}.")
        return
    report.text(f"They have budget left, and ran nothing and posted nothing in {month.label}.")
    report.list([project.title or UNTITLED for project in rows])


def _provider_section(session: Session, report: Report, month: Month) -> None:
    """What the machines rented in the month cost, by provider. A rental counts in the month it started, all of it:
    a provider's charges come for a whole rental. Admins' test runs count too: they cost real money."""
    report.heading("Spending by provider")
    rows = session.execute(
        sa.select(
            ComputeInstance.provider,
            sa.func.count(sa.distinct(ONE_JOB)),
            sa.func.coalesce(sa.func.sum(ComputeInstance.accrued_microusd), 0),
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(in_month(ComputeInstance.created_at, month))
        .group_by(ComputeInstance.provider)
        .order_by(sa.func.sum(ComputeInstance.accrued_microusd).desc())
    ).all()
    if not rows:
        report.text("No machine was rented.")
        return
    not_cash = providers.not_cash()
    facts = []
    for provider, jobs, microusd in rows:
        cents = -(-int(microusd) // MICROUSD_PER_CENT)
        worth = f"worth {dollars(cents)}, not paid in cash" if provider in not_cash else dollars(cents)
        info = providers.info(provider)
        facts.append((info.title if info else provider, f"{worth} ({count(jobs, 'job')})"))
    report.facts(facts)
    report.text("Machines rented in the month, admins' test runs too. One that ran past its end counts here in full.")


def _problems_section(session: Session, report: Report, month: Month, *, base_url: str, now: datetime) -> None:
    report.heading("Problems")
    of_month = (in_month(ComputeJob.created_at, month), ComputeJob.project_id.not_in(ADMIN_TESTS))
    started = _count(session, ONE_JOB, *of_month)
    failed = _count(session, ONE_JOB, *of_month, ComputeJob.state == ComputeJobState.FAILED)
    held = sum(not hold.project.admin_test for hold in grants.all_pending(session))
    on_hold = _count(
        session,
        Project.id,
        Project.funding_hold.is_not(None),
        Project.status.not_in(FINISHED),
        Project.admin_test.is_(False),
    )
    report.facts(
        [
            ("Jobs that failed", f"{failed:,} of {started:,} started"),
            ("Budgets held until a team is verified", f"{held:,}"),
            ("Projects waiting for funding or a 3rd party review", f"{on_hold:,}"),
        ]
    )
    problems = ops_alerts.recent(session, now=now)
    if problems:
        report.text("Alerts that are open now, or came up in the last day:")
        report.list([f"{row.title}{' (open now)' if row.open else ''}" for row in problems])
    else:
        report.text("No alert is open.")
    report.link("Open the admin page", base_url.rstrip("/") + "/admin")


def staff_report(session: Session, actor: Actor, month: Month, *, base_url: str, now: datetime | None = None) -> Report:
    """A reviewer's month, or an admin's, which adds spending and problems. Someone who is both gets the admin's."""
    now = now or datetime.now(UTC)
    report = Report(f"Project Ganymede in {month.label}: {'admin' if actor.is_admin else 'reviewer'} report")
    _program_section(session, report, month)
    _queue_section(session, report, actor, base_url=base_url, now=now)
    _stalled_section(session, report, month)
    if actor.is_admin:
        _provider_section(session, report, month)
        _problems_section(session, report, month, base_url=base_url, now=now)
        # Imported here: that module builds on this one.
        from krater.services import partner_reports

        waiting = partner_reports.to_approve(session, month)
        if waiting:
            report.heading("Partner reports to approve")
            report.text(f"{count(len(waiting), 'group')} that lent compute can get a report once an admin approves it.")
            report.link("Open partner reports", base_url.rstrip("/") + "/admin/reports")
    return report
