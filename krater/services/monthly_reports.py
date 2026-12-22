"""Sends the monthly reports (docs/SPEC.md "Monthly reports"): on the 1st at 10:00 US Eastern, for the month before.

The worker calls `run` every minute, and most calls do nothing. Each report is a `MonthlyReport` row written and
committed first, then handed to Weave, which emails it. A crash or a retry finds the row and asks Weave again with the
same reference, and Weave sends one email per reference: nobody gets a report twice. Weave holds the addresses and
decides who gets one: Krater never learns whether a member's guardian asked for reports, so a guardian's report that
is `sent` is one Weave took.

Every kind of report is off until an admin turns it on (`site_settings.set_monthly_reports`)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import (
    MonthlyReport,
    MonthlyReportKind,
    MonthlyReportState,
    PartnerContact,
    PartnerReport,
    Project,
    ProjectMember,
    SiteSettings,
    User,
)
from krater.services import people, report_writer, site_settings, users
from krater.services.actor import GROUP_ADMIN, GROUP_REVIEWER
from krater.services.partner_reports import FIRST_MONTH
from krater.services.report_blocks import Month, Report
from krater.weave import ReportEmail, WeaveClient, WeaveReportRefused, WeaveUnavailableError

logger = logging.getLogger(__name__)

#: Reports for a month go out for this long after `Month.send_at`: long enough for an outage, short enough that
#: turning reports on late in a month sends nothing stale.
SEND_WINDOW = timedelta(days=7)
#: A report Weave hasn't taken for this long is given up.
GIVE_UP = timedelta(days=14)
#: The most one run writes and sends. It runs every minute, and Weave takes 100 requests a minute from Krater, which
#: sign-ins and the directory share.
WRITTEN_PER_RUN = 40
SENT_PER_RUN = 20

SETTING_FOR = {
    MonthlyReportKind.MEMBER: "member_reports_enabled",
    MonthlyReportKind.GUARDIAN: "guardian_reports_enabled",
    MonthlyReportKind.REVIEWER: "staff_reports_enabled",
    MonthlyReportKind.ADMIN: "staff_reports_enabled",
    MonthlyReportKind.PARTNER: "partner_reports_enabled",
}
#: What Weave's `skipped` answers mean, for the admin and member pages.
SKIPPED_TEXT = {"opted_out": "Unsubscribed", "no_recipients": "Nobody to send it to"}

#: Draws a partner's report as a PDF: (its title, its blocks) -> the file. The web layer owns the drawing.
MakePdf = Callable[[str, list], bytes]


@dataclass
class Result:
    written: int = 0
    sent: int = 0
    #: What went wrong, for the admin alert. Names nobody.
    problems: list[str] = field(default_factory=list)


def due_month(now: datetime) -> Month | None:
    """The month whose reports go out now, or `None` before the 1st at 10:00 Eastern and after `SEND_WINDOW`."""
    month = Month.of(now).previous
    if month < FIRST_MONTH or not month.send_at <= now < month.send_at + SEND_WINDOW:
        return None
    return month


def next_send(now: datetime) -> datetime:
    """When the next month's reports start to go out."""
    month = max(Month.of(now).previous, FIRST_MONTH)
    return month.send_at if now < month.send_at else month.next.send_at


def _enabled(settings: SiteSettings, kind: MonthlyReportKind) -> bool:
    return getattr(settings, SETTING_FOR[kind])


def run(session: Session, weave_client: WeaveClient, *, base_url: str, make_pdf: MakePdf, now: datetime) -> Result:
    """Write the reports that are due, then send what waits. Commits as it goes."""
    result = Result()
    settings = site_settings.current(session)
    if not any(_enabled(settings, kind) for kind in MonthlyReportKind):
        return result
    month = due_month(now)
    if month is not None:
        try:
            if settings.staff_reports_enabled:
                _write_staff(session, weave_client, month, base_url=base_url, now=now, result=result)
            if settings.member_reports_enabled:
                _write_members(session, month, base_url=base_url, now=now, result=result)
            if settings.guardian_reports_enabled:
                _write_guardians(session, weave_client, month, now=now, result=result)
        except WeaveUnavailableError as exc:
            session.rollback()
            result.problems.append(f"Weave didn't say who gets a report: {exc}")
            return result
    _send_waiting(session, weave_client, settings, make_pdf=make_pdf, now=now, result=result)
    return result


# -- Writing -----------------------------------------------------------------------------------------------------


def _row(
    month: Month, kind: MonthlyReportKind, recipient: str, report: Report | None, *, now: datetime
) -> MonthlyReport:
    row = MonthlyReport(
        month=month.first, kind=kind, recipient=recipient, state=MonthlyReportState.NOTHING, created_at=now
    )
    if report is not None:
        row.state, row.subject, row.blocks = MonthlyReportState.WAITING, report.subject, report.blocks
    return row


def _write_staff(session: Session, weave_client: WeaveClient, month: Month, *, base_url, now, result: Result) -> None:
    """Every reviewer's and admin's report, all at once: there are few. Someone who is both gets the admin's."""
    kinds = (MonthlyReportKind.REVIEWER, MonthlyReportKind.ADMIN)
    written = sa.exists().where(MonthlyReport.month == month.first, MonthlyReport.kind.in_(kinds))
    if session.scalar(sa.select(written)):
        return
    staff = {record.sub: record for role in (GROUP_REVIEWER, GROUP_ADMIN) for record in _holders(weave_client, role)}
    for record in staff.values():
        actor = users.actor_from_record(people.user_for(session, record), record)
        kind = MonthlyReportKind.ADMIN if actor.is_admin else MonthlyReportKind.REVIEWER
        report = report_writer.staff_report(session, actor, month, base_url=base_url, now=now)
        session.add(_row(month, kind, record.sub, report, now=now))
        result.written += 1
    session.commit()


def _holders(weave_client: WeaveClient, role: str) -> list:
    return [record for record in weave_client.list_users_with_role(role) if record.active]


def _without_row(session: Session, month: Month, kind: MonthlyReportKind) -> list[User]:
    """People on a team who have no row of this kind for the month yet."""
    written = sa.exists().where(
        MonthlyReport.month == month.first, MonthlyReport.kind == kind, MonthlyReport.recipient == User.weave_sub
    )
    on_team = sa.or_(
        sa.exists().where(Project.submitter_id == User.id),
        sa.exists().where(ProjectMember.user_id == User.id, ProjectMember.accepted_at.is_not(None)),
    )
    stmt = sa.select(User).where(on_team, ~written).order_by(User.created_at, User.id).limit(WRITTEN_PER_RUN)
    return list(session.scalars(stmt))


def _write_members(session: Session, month: Month, *, base_url: str, now: datetime, result: Result) -> None:
    for user in _without_row(session, month, MonthlyReportKind.MEMBER):
        report = report_writer.member_report(session, user, month, base_url=base_url)
        session.add(_row(month, MonthlyReportKind.MEMBER, user.weave_sub, report, now=now))
        result.written += report is not None
    session.commit()


def _write_guardians(
    session: Session, weave_client: WeaveClient, month: Month, *, now: datetime, result: Result
) -> None:
    """A report about each active member Weave says is under 18. Weave checks that again, with the guardian's consent
    and their choice, before it sends anything."""
    for user in _without_row(session, month, MonthlyReportKind.GUARDIAN):
        report = report_writer.guardian_report(session, user, month)
        if report is not None:
            record = weave_client.get_user(user.weave_sub)
            if record is None or not record.active or record.minor is not True:
                report = None
        session.add(_row(month, MonthlyReportKind.GUARDIAN, user.weave_sub, report, now=now))
        result.written += report is not None
        session.commit()  # one by one: a Weave outage halfway keeps the answers so far


# -- Sending -----------------------------------------------------------------------------------------------------


def _send_waiting(
    session: Session,
    weave_client: WeaveClient,
    settings: SiteSettings,
    *,
    make_pdf: MakePdf,
    now: datetime,
    result: Result,
) -> None:
    kinds = [kind for kind in MonthlyReportKind if _enabled(settings, kind)]
    waiting = session.scalars(
        sa.select(MonthlyReport)
        .where(MonthlyReport.state == MonthlyReportState.WAITING, MonthlyReport.kind.in_(kinds))
        .order_by(MonthlyReport.created_at, MonthlyReport.id)
        .limit(SENT_PER_RUN)
    ).all()
    for row in waiting:
        if row.created_at < now - GIVE_UP:
            _finish(row, MonthlyReportState.FAILED, detail="Weave didn't take it in time")
            result.problems.append(f"One {row.kind.value} report was given up: Weave didn't take it in time")
            session.commit()
            continue
        email = _email(session, row, make_pdf)
        if email is None:
            _finish(row, MonthlyReportState.SKIPPED, detail="The contact was removed")
            session.commit()
            continue
        try:
            receipt = weave_client.send_report(email)
        except WeaveReportRefused as exc:
            logger.error("Weave refused a %s report: %s", row.kind.value, exc)
            _finish(row, MonthlyReportState.FAILED, detail=str(exc))
            result.problems.append(f"Weave refused one {row.kind.value} report; see the monthly reports page")
        except WeaveUnavailableError as exc:
            # Not this report's fault, and the next would meet it too. The row waits for the next run.
            result.problems.append(f"Weave didn't take a report: {exc}")
            return
        else:
            # Weave answers the same for every guardian's report. Were it ever to say more, Krater keeps none of it:
            # it would show whether the member's guardian asked for reports.
            if receipt.skipped and row.kind is not MonthlyReportKind.GUARDIAN:
                _finish(row, MonthlyReportState.SKIPPED, detail=SKIPPED_TEXT.get(receipt.skipped, receipt.skipped))
            else:
                _finish(row, MonthlyReportState.SENT)
                row.sent_at = now
                result.sent += 1
        session.commit()


def _finish(row: MonthlyReport, state: MonthlyReportState, *, detail: str = "") -> None:
    row.state, row.detail = state, detail[:500]


def _email(session: Session, row: MonthlyReport, make_pdf: MakePdf) -> ReportEmail | None:
    """What to ask Weave to send, or `None` when a partner's contact is gone."""
    if row.kind is not MonthlyReportKind.PARTNER:
        return ReportEmail(
            kind=row.kind.value, reference=row.reference, subject=row.subject, blocks=row.blocks, sub=row.recipient
        )
    contact = session.scalar(sa.select(PartnerContact).where(sa.cast(PartnerContact.id, sa.String) == row.recipient))
    if contact is None:
        return None
    return ReportEmail(
        kind=row.kind.value,
        reference=row.reference,
        subject=row.subject,
        blocks=row.blocks,
        to=contact.email,
        pdf_name=pdf_name(Month(row.month)),
        pdf=make_pdf(row.subject, row.blocks),
    )


def pdf_name(month: Month) -> str:
    return f"ganymede-compute-{month.key}.pdf"


# -- Reading -----------------------------------------------------------------------------------------------------


def for_member(session: Session, user: User) -> list[MonthlyReport]:
    """The member's own reports, and those written about them for a guardian, newest month first."""
    return list(
        session.scalars(
            sa.select(MonthlyReport)
            .where(
                MonthlyReport.recipient == user.weave_sub,
                MonthlyReport.kind.in_((MonthlyReportKind.MEMBER, MonthlyReportKind.GUARDIAN)),
                MonthlyReport.state != MonthlyReportState.NOTHING,
            )
            .order_by(MonthlyReport.month.desc())
        )
    )


@dataclass(frozen=True)
class MonthCounts:
    month: Month
    #: (kind, how many in each state), only kinds with a report.
    kinds: list[tuple[MonthlyReportKind, dict[MonthlyReportState, int]]]


def counts(session: Session, *, months: int = 6) -> list[MonthCounts]:
    """How many reports went where, newest month first, for the admin page. It names nobody."""
    rows = session.execute(
        sa.select(MonthlyReport.month, MonthlyReport.kind, MonthlyReport.state, sa.func.count())
        .where(MonthlyReport.state != MonthlyReportState.NOTHING)
        .group_by(MonthlyReport.month, MonthlyReport.kind, MonthlyReport.state)
    ).all()
    found: dict = {}
    for month, kind, state, number in rows:
        found.setdefault(month, {}).setdefault(kind, {})[state] = number
    return [
        MonthCounts(Month(month), [(kind, found[month][kind]) for kind in MonthlyReportKind if kind in found[month]])
        for month in sorted(found, reverse=True)[:months]
    ]


def failures(session: Session, *, limit: int = 20) -> list[MonthlyReport]:
    """The newest reports Weave refused or that were given up."""
    return list(
        session.scalars(
            sa.select(MonthlyReport)
            .where(MonthlyReport.state == MonthlyReportState.FAILED)
            .order_by(MonthlyReport.created_at.desc())
            .limit(limit)
        )
    )


def sends_of(session: Session, report: PartnerReport) -> dict[str, MonthlyReport]:
    """A partner report's sends, by contact id."""
    rows = session.scalars(sa.select(MonthlyReport).where(MonthlyReport.partner_report_id == report.id))
    return {row.recipient: row for row in rows}
