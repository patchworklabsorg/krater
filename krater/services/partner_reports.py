"""The monthly reports to groups that lend compute (docs/SPEC.md "Monthly reports"): who gets each one, which projects
it names, and an admin's approval.

Each group reads only about the compute it lent. Nothing here says another group exists, what anything is worth in
dollars, or who is on a team. A project is named only when an admin ticks it. Admins' test runs on a group's machines
(`krater.services.admin_tests`) are left out, hours too, so a report is only about members' projects."""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from functools import reduce

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    ComputeInstance,
    ComputeJob,
    MonthlyReport,
    MonthlyReportKind,
    MonthlyReportState,
    OspoolGrant,
    OspoolUsageDay,
    PartnerContact,
    PartnerMachine,
    PartnerReport,
    PartnerReportState,
    Project,
    ProjectStatus,
)
from krater.services import audit, site_settings
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.partner_usage import PROVIDER, site_code
from krater.services.report_blocks import MAX_ITEMS, Month, Report, count, digest
from krater.services.report_writer import ADMIN_TESTS, ONE_JOB, UNTITLED, in_month, summary_of

AUDIT_CONTACT_ADD = "partner_contact_add"
AUDIT_CONTACT_REMOVE = "partner_contact_remove"
AUDIT_APPROVE = "partner_report_approve"
AUDIT_SEND_AGAIN = "partner_report_send_again"

#: The source of an OSPool grant's compute. Every other source is a partner site's `PTN-` code.
OSPOOL = "ospool"
SOURCE_RE = re.compile(r"ospool|PTN-\d{4}")
#: The first month there is a report for.
FIRST_MONTH = Month.parse("2027-01")
#: How many past months an admin may still approve.
MONTHS_BACK = 3
NOTE_MAX_CHARS = 2_000
CONTACTS_MAX = 10
_EMAIL_RE = re.compile(r"[^@\s<>,;\"]+@[^@\s<>,;\"]+\.[^@\s<>,;\".]+")


def label(source: str) -> str:
    """How an admin page names the group: Krater knows a site only by its code."""
    return "OSPool" if source == OSPOOL else source


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may manage partner reports.")


def _require_source(source: str) -> None:
    if not SOURCE_RE.fullmatch(source):
        raise NotFound("No such partner.")


def sources(session: Session, *, sites: set[str]) -> list[str]:
    """Every group that lends or lent compute: the sites in the partner file (`sites`), any site that ever polled or
    has contacts, and the OSPool once a project has a grant."""
    found = set(sites)
    found |= set(session.scalars(sa.select(PartnerMachine.site_code).distinct()))
    found |= set(session.scalars(sa.select(PartnerContact.source).distinct()))
    found = {source for source in found if SOURCE_RE.fullmatch(source)}
    if session.scalar(sa.select(sa.exists().where(OspoolGrant.id.is_not(None)))):
        found.add(OSPOOL)
    return sorted(found, key=lambda source: (source != OSPOOL, source))


# -- Contacts ----------------------------------------------------------------------------------------------------


def contacts(session: Session, source: str) -> list[PartnerContact]:
    return list(
        session.scalars(
            sa.select(PartnerContact).where(PartnerContact.source == source).order_by(PartnerContact.created_at)
        )
    )


def add_contact(session: Session, actor: Actor, *, source: str, email: str) -> PartnerContact:
    _require_admin(actor)
    _require_source(source)
    email = email.strip().lower()
    if len(email) > 254 or not _EMAIL_RE.fullmatch(email):
        raise ValidationFailed({"email": "Enter an email address."})
    current = contacts(session, source)
    if any(contact.email == email for contact in current):
        raise ValidationFailed({"email": "That address already gets this report."})
    if len(current) >= CONTACTS_MAX:
        raise ValidationFailed({"email": f"A group can have {CONTACTS_MAX} contacts. Remove one first."})
    contact = PartnerContact(source=source, email=email, added_by_id=actor.user.id)
    session.add(contact)
    session.flush()
    # The audit log lists every payload, so it gets the contact's id and not the address.
    audit.record(session, actor, AUDIT_CONTACT_ADD, payload={"source": source, "contact_id": str(contact.id)})
    return contact


def remove_contact(session: Session, actor: Actor, *, contact_id: uuid.UUID) -> str:
    """Forget the address. A report still waiting to go to it isn't sent."""
    _require_admin(actor)
    contact = session.get(PartnerContact, contact_id)
    if contact is None:
        raise NotFound("That contact is gone already.")
    source = contact.source
    session.delete(contact)
    audit.record(session, actor, AUDIT_CONTACT_REMOVE, payload={"source": source, "contact_id": str(contact_id)})
    session.flush()
    return source


# -- What the group lent -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Use:
    """What one project (or several together) ran on one group's compute in a month."""

    gpu_hours: Decimal = Decimal(0)
    #: `None` where Krater doesn't count them (a partner site's machines).
    core_hours: Decimal | None = None
    #: The part of `core_hours` from jobs with no GPU, or `None` when the accounting didn't say.
    cpu_only_hours: Decimal | None = None
    jobs: int = 0
    #: GPU-hours by GPU model. Empty for the OSPool, whose accounting doesn't say which GPU a job had: the model on
    #: the grant only prices the hours, so it is never told as fact.
    gpus: dict[str, Decimal] = field(default_factory=dict)

    @property
    def used(self) -> bool:
        return bool(self.jobs or self.gpu_hours or self.core_hours)

    def __add__(self, other: Use) -> Use:
        return Use(
            gpu_hours=self.gpu_hours + other.gpu_hours,
            core_hours=_both(self.core_hours, other.core_hours),
            cpu_only_hours=_both(self.cpu_only_hours, other.cpu_only_hours),
            jobs=self.jobs + other.jobs,
            gpus={
                name: self.gpus.get(name, Decimal(0)) + other.gpus.get(name, Decimal(0))
                for name in {**self.gpus, **other.gpus}
            },
        )


def _both(one: Decimal | None, other: Decimal | None) -> Decimal | None:
    return None if one is None or other is None else one + other


def _sum(uses: Iterable[Use]) -> Use:
    uses = list(uses)
    return reduce(Use.__add__, uses) if uses else Use()


@dataclass(frozen=True)
class Lent:
    """What one group's compute did for Ganymede in a month."""

    total: Use
    #: The projects that used it in the month, by title, with what each used.
    by_project: tuple[tuple[Project, Use], ...]
    #: The projects that were completed in the month and used it at any time, by title. Each has a public gallery post.
    completed: tuple[Project, ...]

    @property
    def used(self) -> bool:
        return self.total.used

    @property
    def projects(self) -> tuple[Project, ...]:
        """Those an admin may name: every project that used it in the month or was completed in it."""
        return _by_title({project for project, _ in self.by_project} | set(self.completed))


def lent(session: Session, source: str, month: Month) -> Lent:
    uses = _ospool_uses(session, month) if source == OSPOOL else _site_uses(session, source, month)
    found = {project.id: project for project in _projects(session, Project.id.in_(uses))} if uses else {}
    projects = _by_title(found.values())
    return Lent(
        total=_sum(uses.values()),
        by_project=tuple((project, uses[project.id]) for project in projects),
        completed=_completed(session, source, month),
    )


def _projects(session: Session, *where) -> list[Project]:
    return list(session.scalars(sa.select(Project).where(*where)))


def _by_title(projects: Iterable[Project]) -> tuple[Project, ...]:
    return tuple(sorted(projects, key=lambda project: (project.title.lower(), str(project.id))))


def _completed(session: Session, source: str, month: Month) -> tuple[Project, ...]:
    done = _projects(session, Project.status == ProjectStatus.COMPLETED, in_month(Project.finished_at, month))
    if not done:
        return ()
    ids = {project.id for project in done}
    if source == OSPOOL:
        used = set(
            session.scalars(
                sa.select(OspoolGrant.project_id)
                .join(OspoolUsageDay, OspoolUsageDay.grant_id == OspoolGrant.id)
                .where(
                    OspoolGrant.project_id.in_(ids),
                    OspoolUsageDay.day <= month.last_day,
                    sa.or_(OspoolUsageDay.gpu_hours > 0, OspoolUsageDay.core_hours > 0, OspoolUsageDay.jobs > 0),
                )
            )
        )
    else:
        rows = _site_rentals(session, source, ComputeJob.project_id.in_(ids), ComputeInstance.created_at < month.end)
        used = {row.project_id for row in rows}
    return _by_title(project for project in done if project.id in used)


def _site_rentals(session: Session, source: str, *where) -> list:
    rows = session.execute(
        sa.select(
            ComputeInstance.provider_machine_id,
            ComputeInstance.run_seconds,
            ComputeInstance.gpu_name,
            ComputeJob.num_gpus,
            ONE_JOB.label("job"),
            ComputeJob.project_id,
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeInstance.provider == PROVIDER, ComputeJob.project_id.not_in(ADMIN_TESTS), *where)
    ).all()
    # Matched on the whole code, never on a prefix of the machine id: a group must not read another's hours. A machine
    # that never ran the job isn't use.
    return [row for row in rows if site_code(row.provider_machine_id) == source and row.run_seconds]


def _site_uses(session: Session, source: str, month: Month) -> dict[uuid.UUID, Use]:
    uses: dict[uuid.UUID, Use] = {}
    jobs: set[uuid.UUID] = set()
    for row in _site_rentals(session, source, in_month(ComputeInstance.created_at, month)):
        hours = Decimal(row.run_seconds * max(row.num_gpus or 0, 0)) / 3600
        # A job that moved between the group's machines, or ran on several of them together, is still one job.
        use = Use(gpu_hours=hours, jobs=int(row.job not in jobs), gpus={row.gpu_name: hours} if hours else {})
        jobs.add(row.job)
        uses[row.project_id] = uses[row.project_id] + use if row.project_id in uses else use
    return uses


def _ospool_uses(session: Session, month: Month) -> dict[uuid.UUID, Use]:
    rows = session.execute(
        sa.select(
            OspoolGrant.project_id,
            sa.func.sum(OspoolUsageDay.gpu_hours).label("gpu_hours"),
            sa.func.sum(OspoolUsageDay.core_hours).label("core_hours"),
            sa.func.sum(OspoolUsageDay.cpu_core_hours).label("cpu_only_hours"),
            sa.func.sum(OspoolUsageDay.jobs).label("jobs"),
            # Days imported before Krater read the CPU-only part: a sum without them would be too low.
            sa.func.bool_or(OspoolUsageDay.cpu_core_hours.is_(None)).label("unsplit"),
        )
        .join(OspoolUsageDay, OspoolUsageDay.grant_id == OspoolGrant.id)
        .where(
            OspoolUsageDay.day >= month.first,
            OspoolUsageDay.day <= month.last_day,
            OspoolGrant.project_id.not_in(ADMIN_TESTS),
        )
        .group_by(OspoolGrant.project_id)
    ).all()
    uses = {
        row.project_id: Use(
            gpu_hours=row.gpu_hours,
            core_hours=row.core_hours,
            cpu_only_hours=None if row.unsplit else row.cpu_only_hours,
            jobs=int(row.jobs),
        )
        for row in rows
    }
    return {project_id: use for project_id, use in uses.items() if use.used}


# -- The report --------------------------------------------------------------------------------------------------


def write(
    session: Session, source: str, month: Month, *, project_ids: set[uuid.UUID], note: str, base_url: str
) -> Report:
    """What the group reads. Hours only, never dollars (maintainer decision, Dec 15, 2026, for the OSPool packet)."""
    now, before = lent(session, source, month), lent(session, source, month.previous)
    report = Report(f"Your compute at Project Ganymede in {month.label}")
    report.text(
        "Project Ganymede gives young people the computing power to build their own projects. This is what they did "
        f"in {month.label} with the compute you lent."
    )
    report.text(note)
    report.heading("Use of your compute")
    if now.used:
        report.facts(_total_facts(now, before, month))
    else:
        report.text(f"No Ganymede project ran on your compute in {month.label}.")
    completed = [project for project in now.completed if project.id in project_ids]
    if completed:
        report.heading("Completed projects")
        report.text(f"These projects used your compute and were completed in {month.label}.")
        for project in completed:
            title = project.title or UNTITLED
            report.facts([(title, summary_of(project) or "No summary yet.")])
            report.link(f"See {title} in our gallery", f"{base_url.rstrip('/')}/gallery/{project.id}")
    if now.used:
        report.heading("Compute by project")
        report.facts(_project_facts(now, project_ids))
        if source == OSPOOL:
            report.text("OSPool's accounting doesn't say which GPU model a job used.")
    others = [project for project, _ in now.by_project if project.id in project_ids and project not in completed]
    if others:
        report.heading("About the projects")
        for project in others:
            report.facts([(project.title or UNTITLED, summary_of(project) or "No summary yet.")])
    report.text("Thank you for making this possible. To ask a question, reply to the email it came in.")
    return report


def _hours(hours: Decimal) -> str:
    # A few minutes on a machine is use, and "0.0" would read as none.
    return "under 0.1" if 0 < hours < Decimal("0.05") else f"{hours:,.1f}"


def _total_facts(now: Lent, before: Lent, month: Month) -> list[tuple[str, str]]:
    total = now.total
    facts = [("GPU-hours", _hours(total.gpu_hours))]
    if total.core_hours is not None:
        facts.append(("CPU core-hours", _hours(total.core_hours)))
    facts += [("Jobs", f"{total.jobs:,}"), ("Projects", f"{len(now.by_project):,}")]
    if before.used:
        last = f"{_hours(before.total.gpu_hours)} GPU-hours in {count(before.total.jobs, 'job')}"
        facts.append((f"In {month.previous.label}", last))
    return facts


def _project_facts(now: Lent, project_ids: set[uuid.UUID]) -> list[tuple[str, str]]:
    """Each ticked project's use, the most GPU-hours first, and the others together, so the lines add up."""
    named = [(project, use) for project, use in now.by_project if project.id in project_ids]
    named.sort(key=lambda each: (-each[1].gpu_hours, -(each[1].core_hours or 0)))
    # Room for the last line: a report's list of facts has a limit.
    named = named[: MAX_ITEMS - 1]
    listed = {project.id for project, _ in named}
    facts = [(project.title or UNTITLED, use_text(use)) for project, use in named]
    rest = [use for project, use in now.by_project if project.id not in listed]
    if rest:
        facts.append((count(len(rest), "other project" if named else "project"), use_text(_sum(rest))))
    return facts


def use_text(use: Use) -> str:
    """How much, on what kind of compute: `48.5 GPU-hours (42.0 on RTX 4090, 6.5 on A100), 3 jobs`."""
    parts = []
    if use.gpu_hours:
        text = f"{_hours(use.gpu_hours)} GPU-hours"
        models = sorted(use.gpus.items(), key=lambda each: (-each[1], each[0]))
        if len(models) == 1:
            text += f" on {models[0][0]}"
        elif models:
            text += " (" + ", ".join(f"{_hours(hours)} on {name}" for name, hours in models) + ")"
        parts.append(text)
    if use.core_hours:
        text = f"{_hours(use.core_hours)} CPU core-hours"
        if use.cpu_only_hours and use.gpu_hours:
            text += f" ({_hours(use.cpu_only_hours)} in jobs with no GPU)"
        parts.append(text)
    return ", ".join([*parts, count(use.jobs, "job")])


def saved(session: Session, source: str, month: Month) -> PartnerReport | None:
    return session.scalar(
        sa.select(PartnerReport).where(PartnerReport.source == source, PartnerReport.month == month.first)
    )


def open_months(now: datetime) -> list[Month]:
    """The months an admin may write a report for, newest first: over, and at most `MONTHS_BACK` old."""
    months, month = [], Month.of(now).previous
    while len(months) < MONTHS_BACK and month >= FIRST_MONTH:
        months.append(month)
        month = month.previous
    return months


def save(
    session: Session,
    actor: Actor,
    *,
    source: str,
    month: Month,
    project_ids: set[uuid.UUID],
    note: str,
    base_url: str,
    now: datetime,
) -> PartnerReport:
    """Write the group's report with the ticked projects and the admin's note, for them to read and approve.
    `base_url` is where the gallery is."""
    _require_admin(actor)
    _require_source(source)
    if month not in open_months(now):
        raise InvalidState(f"There is no report to write for {month.label}.")
    if len(note.strip()) > NOTE_MAX_CHARS:
        raise ValidationFailed({"note": f"Keep the note to {NOTE_MAX_CHARS:,} characters."})
    row = saved(session, source, month)
    if row is not None:
        session.refresh(row, with_for_update=True)
        if row.state is PartnerReportState.APPROVED:
            raise InvalidState("This report is approved already, so it can't change.")
    # Only projects that used this group's compute: ticking another one would tell it about work it had no part in.
    kept = {project.id for project in lent(session, source, month).projects} & project_ids
    report = write(session, source, month, project_ids=kept, note=note.strip(), base_url=base_url)
    if row is None:
        row = PartnerReport(source=source, month=month.first)
        session.add(row)
    row.state = PartnerReportState.DRAFT
    row.project_ids = sorted(str(project_id) for project_id in kept)
    row.note = note.strip()
    row.subject, row.blocks = report.subject, report.blocks
    row.saved_by_id = actor.user.id
    session.flush()
    return row


def approve(
    session: Session, actor: Actor, *, source: str, month: Month, read: str, now: datetime
) -> list[MonthlyReport]:
    """Approve the saved report and queue it for each contact. `read` is the digest of what the admin's page showed:
    a report another admin changed since then isn't approved."""
    _require_admin(actor)
    row = saved(session, source, month)
    if row is None:
        raise NotFound("Save the report first.")
    session.refresh(row, with_for_update=True)
    if row.state is PartnerReportState.APPROVED:
        raise InvalidState("This report is approved already.")
    if month not in open_months(now):
        raise InvalidState(f"It's too late to send the report for {month.label}.")
    if read != digest(row.subject, row.blocks):
        raise InvalidState("The report changed since you opened it. Read it again, then approve it.")
    if not site_settings.current(session).partner_reports_enabled:
        raise InvalidState("Turn on partner reports first, on the monthly reports page.")
    to = contacts(session, source)
    if not to:
        raise InvalidState("Add someone to send it to first.")
    row.state = PartnerReportState.APPROVED
    row.approved_by_id, row.approved_at = actor.user.id, now
    queued = _queue(session, row, to, now=now)
    audit.record(
        session,
        actor,
        AUDIT_APPROVE,
        payload={
            "source": source,
            "month": month.key,
            "recipients": len(queued),
            "projects": len(row.project_ids),
        },
    )
    session.flush()
    return queued


def _queue(session: Session, row: PartnerReport, to: list[PartnerContact], *, now: datetime) -> list[MonthlyReport]:
    queued = [
        MonthlyReport(
            month=row.month,
            kind=MonthlyReportKind.PARTNER,
            recipient=str(contact.id),
            state=MonthlyReportState.WAITING,
            subject=row.subject,
            blocks=row.blocks,
            partner_report_id=row.id,
            created_at=now,
        )
        for contact in to
    ]
    session.add_all(queued)
    return queued


def without_it(session: Session, row: PartnerReport) -> list[PartnerContact]:
    """The contacts an approved report never went to: added since, or it failed."""
    had = set(
        session.scalars(
            sa.select(MonthlyReport.recipient).where(
                MonthlyReport.partner_report_id == row.id, MonthlyReport.state != MonthlyReportState.FAILED
            )
        )
    )
    return [contact for contact in contacts(session, row.source) if str(contact.id) not in had]


def send_again(session: Session, actor: Actor, *, source: str, month: Month, now: datetime) -> list[MonthlyReport]:
    """Queue an approved report, as it was approved, for the contacts it never went to."""
    _require_admin(actor)
    row = saved(session, source, month)
    if row is None:
        raise NotFound("There is no report for that month.")
    session.refresh(row, with_for_update=True)
    if row.state is not PartnerReportState.APPROVED:
        raise InvalidState("Approve the report first.")
    if month not in open_months(now):
        raise InvalidState(f"It's too late to send the report for {month.label}.")
    if not site_settings.current(session).partner_reports_enabled:
        raise InvalidState("Turn on partner reports first, on the monthly reports page.")
    to = without_it(session, row)
    if not to:
        raise InvalidState("Everyone listed has had this report.")
    session.execute(
        sa.delete(MonthlyReport).where(
            MonthlyReport.partner_report_id == row.id, MonthlyReport.state == MonthlyReportState.FAILED
        )
    )
    queued = _queue(session, row, to, now=now)
    payload = {"source": source, "month": month.key, "recipients": len(queued)}
    audit.record(session, actor, AUDIT_SEND_AGAIN, payload=payload)
    session.flush()
    return queued


def to_approve(session: Session, month: Month) -> list[str]:
    """The groups with a contact and something to read (their compute was used in the month, or a project that used it
    was completed), and no approved report for it yet."""
    if month < FIRST_MONTH:
        return []
    done = set(
        session.scalars(
            sa.select(PartnerReport.source).where(
                PartnerReport.month == month.first, PartnerReport.state == PartnerReportState.APPROVED
            )
        )
    )
    waiting = set(session.scalars(sa.select(PartnerContact.source).distinct())) - done
    return sorted(source for source in waiting if lent(session, source, month).projects)
