"""The monthly reports to groups that lend compute (docs/SPEC.md "Monthly reports"): who gets each one, which projects
it names, and an admin's approval.

Each group reads only about the compute it lent. Nothing here says another group exists, what anything is worth in
dollars, or who is on a team. A project is named only when an admin ticks it."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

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
)
from krater.services import audit, site_settings
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.partner_usage import PROVIDER, site_code
from krater.services.report_blocks import Month, Report, count, digest
from krater.services.report_writer import UNTITLED, in_month, summary_of

AUDIT_CONTACT_ADD = "partner_contact_add"
AUDIT_CONTACT_REMOVE = "partner_contact_remove"
AUDIT_APPROVE = "partner_report_approve"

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
class Lent:
    """What one group's compute did for Ganymede in a month."""

    gpu_hours: Decimal
    #: `None` where Krater doesn't count them (a partner site's machines).
    core_hours: Decimal | None
    jobs: int
    #: The projects that used it, by title.
    projects: tuple[Project, ...]

    @property
    def used(self) -> bool:
        return bool(self.jobs or self.gpu_hours or self.core_hours)


def lent(session: Session, source: str, month: Month) -> Lent:
    return _ospool_lent(session, month) if source == OSPOOL else _site_lent(session, source, month)


def _projects(session: Session, ids: set[uuid.UUID]) -> tuple[Project, ...]:
    if not ids:
        return ()
    found = session.scalars(sa.select(Project).where(Project.id.in_(ids))).all()
    return tuple(sorted(found, key=lambda project: (project.title.lower(), str(project.id))))


def _site_lent(session: Session, source: str, month: Month) -> Lent:
    rows = session.execute(
        sa.select(
            ComputeInstance.provider_machine_id,
            ComputeInstance.run_seconds,
            ComputeJob.num_gpus,
            ComputeJob.id,
            ComputeJob.project_id,
        )
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(ComputeInstance.provider == PROVIDER, in_month(ComputeInstance.created_at, month))
    ).all()
    # Matched on the whole code, never on a prefix of the machine id: a group must not read another's hours. A machine
    # that never ran the job isn't use.
    rows = [row for row in rows if site_code(row.provider_machine_id) == source and row.run_seconds]
    seconds = sum(row.run_seconds * max(row.num_gpus or 0, 0) for row in rows)
    return Lent(
        gpu_hours=Decimal(seconds) / 3600,
        core_hours=None,
        jobs=len({row.id for row in rows}),
        projects=_projects(session, {row.project_id for row in rows}),
    )


def _ospool_lent(session: Session, month: Month) -> Lent:
    rows = session.execute(
        sa.select(
            OspoolGrant.project_id,
            sa.func.sum(OspoolUsageDay.gpu_hours),
            sa.func.sum(OspoolUsageDay.core_hours),
            sa.func.sum(OspoolUsageDay.jobs),
        )
        .join(OspoolUsageDay, OspoolUsageDay.grant_id == OspoolGrant.id)
        .where(OspoolUsageDay.day >= month.first, OspoolUsageDay.day <= month.last_day)
        .group_by(OspoolGrant.project_id)
    ).all()
    rows = [row for row in rows if row[1] or row[2] or row[3]]
    return Lent(
        gpu_hours=sum((row[1] for row in rows), Decimal(0)),
        core_hours=sum((row[2] for row in rows), Decimal(0)),
        jobs=int(sum(row[3] for row in rows)),
        projects=_projects(session, {row[0] for row in rows}),
    )


# -- The report --------------------------------------------------------------------------------------------------


def write(session: Session, source: str, month: Month, *, project_ids: set[uuid.UUID], note: str) -> Report:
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
        report.facts(_use_facts(now, before, month))
    else:
        report.text(f"No Ganymede project ran on your compute in {month.label}.")
    named = [project for project in now.projects if project.id in project_ids]
    if named:
        report.heading("Projects that used it")
        for project in named:
            report.facts([(project.title or UNTITLED, summary_of(project) or "No summary yet.")])
    report.text("Thank you for making this possible. To ask a question, reply to the email it came in.")
    return report


def _use_facts(now: Lent, before: Lent, month: Month) -> list[tuple[str, str]]:
    facts = [("GPU-hours", f"{now.gpu_hours:,.1f}")]
    if now.core_hours is not None:
        facts.append(("CPU core-hours", f"{now.core_hours:,.1f}"))
    facts += [("Jobs", f"{now.jobs:,}"), ("Projects", f"{len(now.projects):,}")]
    if before.used:
        facts.append(
            (f"In {month.previous.label}", f"{before.gpu_hours:,.1f} GPU-hours in {count(before.jobs, 'job')}"),
        )
    return facts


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
    session: Session, actor: Actor, *, source: str, month: Month, project_ids: set[uuid.UUID], note: str, now: datetime
) -> PartnerReport:
    """Write the group's report with the ticked projects and the admin's note, for them to read and approve."""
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
    report = write(session, source, month, project_ids=kept, note=note.strip())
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
    queued = [
        MonthlyReport(
            month=month.first,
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


def to_approve(session: Session, month: Month) -> list[str]:
    """The groups with a contact whose compute was used in the month, and no approved report for it yet."""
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
    return sorted(source for source in waiting if lent(session, source, month).used)
