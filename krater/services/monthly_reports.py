"""Sends the monthly reports (docs/SPEC.md "Monthly reports"): on the 1st at 10:00 US Eastern, for the month before.

The worker calls `run` every minute, and most calls do nothing. Each report is a `MonthlyReport` row written and
committed first, then handed to Weave, which emails it. A crash or a retry finds the row and asks Weave again with the
same reference, and Weave sends one email per reference: nobody gets a report twice. Weave holds the addresses and
decides who gets one: Krater never learns whether a member's guardian asked for reports, so a guardian's report that
is `sent` is one Weave took.

Every kind of report is off until an admin turns it on (`site_settings.set_monthly_reports`). By themselves, reports
go out only in the first days after the 1st (`SEND_WINDOW`). After that, or for a kind that is off, an admin can send
a month's by hand (`send_by_hand`)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from krater.models import (
    MonthlyReport,
    MonthlyReportKind,
    MonthlyReportState,
    PartnerContact,
    PartnerReport,
    Project,
    ProjectMember,
    ReportAudience,
    ReportSend,
    SiteSettings,
    User,
)
from krater.services import audit, partner_reports, people, report_writer, site_settings, users
from krater.services.actor import GROUP_ADMIN, GROUP_REVIEWER, Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.partner_reports import FIRST_MONTH
from krater.services.report_blocks import Month, Report
from krater.weave import ReportEmail, WeaveClient, WeaveReportRefused, WeaveUnavailableError

logger = logging.getLogger(__name__)

#: Reports for a month go out by themselves for this long after `Month.send_at`: long enough for an outage, short
#: enough that turning reports on late in a month sends nothing.
SEND_WINDOW = timedelta(days=3)
#: What an admin asked for (a partner's approved report, or a send by hand) is given up when Weave takes nothing for
#: this long.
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
KINDS_OF = {
    ReportAudience.MEMBER: (MonthlyReportKind.MEMBER,),
    ReportAudience.GUARDIAN: (MonthlyReportKind.GUARDIAN,),
    ReportAudience.STAFF: (MonthlyReportKind.REVIEWER, MonthlyReportKind.ADMIN),
}
AUDIT_SEND = "monthly_reports_send"
AUDIT_STOP = "monthly_reports_stop"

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
    """Write the reports that are due or that an admin sent by hand, then send what waits. Commits as it goes."""
    result = Result()
    settings = site_settings.current(session)
    by_hand = _open_sends(session)
    _give_up(session, by_hand, now=now, result=result)
    if not by_hand and not any(_enabled(settings, kind) for kind in MonthlyReportKind):
        return result
    due = due_month(now)
    all_written = []
    try:
        if due is not None:
            for audience, kinds in KINDS_OF.items():
                if _enabled(settings, kinds[0]):
                    _write(session, weave_client, audience, due, base_url=base_url, now=now, result=result)
        for send in by_hand:
            if _write(
                session, weave_client, send.audience, Month(send.month), send, base_url=base_url, now=now, result=result
            ):
                all_written.append(send)
    except WeaveUnavailableError as exc:
        session.rollback()
        result.problems.append(f"Weave didn't say who gets a report: {exc}")
        return result
    _send_waiting(session, weave_client, settings, by_hand, make_pdf=make_pdf, now=now, result=result)
    for send in all_written:
        if _is_open(session, send) and not session.scalar(sa.select(_waiting_of(send).exists())):
            send.finished_at = now
        session.commit()
    return result


# -- By hand -----------------------------------------------------------------------------------------------------


def months_by_hand(now: datetime) -> list[Month]:
    """The months an admin may send by hand, newest first: those a partner's report may be written for, once the time
    their reports go out by themselves has come."""
    return [month for month in partner_reports.open_months(now) if month.send_at <= now]


def send_by_hand(
    session: Session, actor: Actor, *, audience: ReportAudience, month: Month, reason: str, now: datetime
) -> ReportSend:
    """Send the month's reports to everyone in `audience` who hasn't had theirs, whether or not that kind is on. The
    worker does it, from its next run. Admin only; `reason` required.

    Those that failed are written again. A guardian's goes to Weave again even when Weave took it before: a parent who
    has asked for reports since gets it, and Weave sends nobody the same one twice."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may send reports.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    if month not in months_by_hand(now):
        raise InvalidState(f"The reports for {month.label} can't be sent now.")
    kinds = KINDS_OF[audience]
    if month == due_month(now) and _enabled(site_settings.current(session), kinds[0]):
        raise InvalidState(f"The reports for {month.label} are going out already.")
    # Two admins at once: the second one's insert does nothing.
    send = session.scalar(
        pg_insert(ReportSend)
        .values(month=month.first, audience=audience, requested_by_id=actor.user.id, created_at=now)
        .on_conflict_do_nothing(index_elements=["month", "audience"], index_where=ReportSend.finished_at.is_(None))
        .returning(ReportSend)
    )
    if send is None:
        raise InvalidState(f"The reports for {month.label} are going out already.")
    of_month = (MonthlyReport.month == month.first, MonthlyReport.kind.in_(kinds))
    session.execute(sa.delete(MonthlyReport).where(*of_month, MonthlyReport.state == MonthlyReportState.FAILED))
    if audience is ReportAudience.GUARDIAN:
        session.execute(
            sa.update(MonthlyReport)
            .where(*of_month, MonthlyReport.state == MonthlyReportState.SENT)
            .values(state=MonthlyReportState.WAITING)
        )
    audit.record(
        session, actor, AUDIT_SEND, payload={"month": month.key, "audience": audience.value}, reason=reason.strip()
    )
    session.flush()
    return send


def stop(session: Session, actor: Actor, *, send_id: uuid.UUID, now: datetime) -> ReportSend:
    """Send no more of what an admin sent by hand. Those Weave took already are gone."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may stop reports.")
    send = session.scalar(sa.select(ReportSend).where(ReportSend.id == send_id).with_for_update())
    if send is None:
        raise NotFound("No such send.")
    if send.finished_at is not None:
        raise InvalidState("These reports have gone out already.")
    send.finished_at, send.stopped = now, True
    waiting = _waiting_of(send).subquery()
    these = MonthlyReport.id.in_(sa.select(waiting.c.id))
    still = MonthlyReport.state == MonthlyReportState.WAITING
    # One Weave took before this send (a guardian's) stays as it was. The rest were never sent.
    session.execute(
        sa.update(MonthlyReport)
        .where(these, still, MonthlyReport.sent_at.is_not(None))
        .values(state=MonthlyReportState.SENT)
    )
    session.execute(sa.delete(MonthlyReport).where(these, still))
    audit.record(session, actor, AUDIT_STOP, payload={"month": Month(send.month).key, "audience": send.audience.value})
    session.flush()
    return send


def recent_sends(session: Session, *, limit: int = 5) -> list[ReportSend]:
    """What admins sent by hand, newest first."""
    return list(session.scalars(sa.select(ReportSend).order_by(ReportSend.created_at.desc()).limit(limit)))


def _open_sends(session: Session) -> list[ReportSend]:
    return list(
        session.scalars(sa.select(ReportSend).where(ReportSend.finished_at.is_(None)).order_by(ReportSend.created_at))
    )


def _is_open(session: Session, send: ReportSend | None) -> bool:
    """Whether to go on, holding the send's row until the next commit: `stop` waits for it. `None` is the reports that
    go out by themselves."""
    if send is None:
        return True
    session.refresh(send, with_for_update=True)
    return send.finished_at is None


def _waiting_of(send: ReportSend) -> sa.Select:
    return sa.select(MonthlyReport.id).where(
        MonthlyReport.month == send.month,
        MonthlyReport.kind.in_(KINDS_OF[send.audience]),
        MonthlyReport.state == MonthlyReportState.WAITING,
    )


def _goes_by_hand(by_hand: list[ReportSend]) -> sa.ColumnElement[bool]:
    """The reports that `by_hand` covers."""
    return sa.or_(
        sa.false(),
        *(
            sa.and_(MonthlyReport.month == send.month, MonthlyReport.kind.in_(KINDS_OF[send.audience]))
            for send in by_hand
        ),
    )


def _give_up(session: Session, by_hand: list[ReportSend], *, now: datetime, result: Result) -> None:
    """Fail the reports whose time is over: one written on the 1st when `SEND_WINDOW` is, a partner's after `GIVE_UP`.
    An admin sees them on the monthly reports page and can send them by hand. A send by hand ends after `GIVE_UP`."""
    for send in [send for send in by_hand if send.created_at < now - GIVE_UP]:
        by_hand.remove(send)
        if _is_open(session, send):
            send.finished_at = now
    due = due_month(now)
    partner = MonthlyReport.kind == MonthlyReportKind.PARTNER
    in_time = sa.false() if due is None else MonthlyReport.month == due.first
    over = session.scalars(
        sa.select(MonthlyReport)
        .where(
            MonthlyReport.state == MonthlyReportState.WAITING,
            sa.or_(
                sa.and_(partner, MonthlyReport.created_at < now - GIVE_UP),
                sa.and_(~partner, ~in_time, ~_goes_by_hand(by_hand)),
            ),
        )
        .with_for_update()
    ).all()
    for row in over:
        if row.sent_at is not None:  # a guardian's that Weave took before an admin sent it again
            _finish(row, MonthlyReportState.SENT)
        else:
            _finish(row, MonthlyReportState.FAILED, detail="It didn't go out in time")
    failed = sum(row.state is MonthlyReportState.FAILED for row in over)
    if failed:
        result.problems.append(f"{failed} report{'s' if failed != 1 else ''} didn't go out in time")
    session.commit()


# -- Writing -----------------------------------------------------------------------------------------------------


def _write(
    session: Session,
    weave_client: WeaveClient,
    audience: ReportAudience,
    month: Month,
    send: ReportSend | None = None,
    *,
    base_url: str,
    now: datetime,
    result: Result,
) -> bool:
    """Write reports for people in `audience` who have none for the month yet, unless `send` was stopped. Whether that
    was all of them."""
    if audience is ReportAudience.STAFF:
        return _write_staff(session, weave_client, month, send, base_url=base_url, now=now, result=result)
    if audience is ReportAudience.MEMBER:
        return _write_members(session, month, send, base_url=base_url, now=now, result=result)
    return _write_guardians(session, weave_client, month, send, now=now, result=result)


def _row(
    month: Month, kind: MonthlyReportKind, recipient: str, report: Report | None, *, now: datetime
) -> MonthlyReport:
    row = MonthlyReport(
        month=month.first, kind=kind, recipient=recipient, state=MonthlyReportState.NOTHING, created_at=now
    )
    if report is not None:
        row.state, row.subject, row.blocks = MonthlyReportState.WAITING, report.subject, report.blocks
    return row


def _write_staff(
    session: Session, weave_client: WeaveClient, month: Month, send: ReportSend | None, *, base_url, now, result: Result
) -> bool:
    """Every reviewer's and admin's report, all at once: there are few. Someone who is both gets the admin's."""
    kinds = KINDS_OF[ReportAudience.STAFF]
    of_month = sa.select(MonthlyReport.recipient).where(
        MonthlyReport.month == month.first, MonthlyReport.kind.in_(kinds)
    )
    have = set(session.scalars(of_month))
    if have and send is None:
        return True
    staff = {record.sub: record for role in (GROUP_REVIEWER, GROUP_ADMIN) for record in _holders(weave_client, role)}
    if not _is_open(session, send):
        session.commit()
        return False
    for record in staff.values():
        if record.sub in have:
            continue
        actor = users.actor_from_record(people.user_for(session, record), record)
        kind = MonthlyReportKind.ADMIN if actor.is_admin else MonthlyReportKind.REVIEWER
        report = report_writer.staff_report(session, actor, month, base_url=base_url, now=now)
        session.add(_row(month, kind, record.sub, report, now=now))
        result.written += 1
    session.commit()
    return True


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


def _write_members(
    session: Session, month: Month, send: ReportSend | None, *, base_url: str, now: datetime, result: Result
) -> bool:
    people_left = _without_row(session, month, MonthlyReportKind.MEMBER)
    if not _is_open(session, send):
        session.commit()
        return False
    for user in people_left:
        report = report_writer.member_report(session, user, month, base_url=base_url)
        session.add(_row(month, MonthlyReportKind.MEMBER, user.weave_sub, report, now=now))
        result.written += report is not None
    session.commit()
    return len(people_left) < WRITTEN_PER_RUN


def _write_guardians(
    session: Session, weave_client: WeaveClient, month: Month, send: ReportSend | None, *, now: datetime, result: Result
) -> bool:
    """A report about each active member Weave says is under 18. Weave checks that again, with the guardian's consent
    and their choice, before it sends anything."""
    people_left = _without_row(session, month, MonthlyReportKind.GUARDIAN)
    for user in people_left:
        report = report_writer.guardian_report(session, user, month)
        if report is not None:
            record = weave_client.get_user(user.weave_sub)
            if record is None or not record.active or record.minor is not True:
                report = None
        if not _is_open(session, send):
            session.commit()
            return False
        session.add(_row(month, MonthlyReportKind.GUARDIAN, user.weave_sub, report, now=now))
        result.written += report is not None
        session.commit()  # one by one: a Weave outage halfway keeps the answers so far
    return len(people_left) < WRITTEN_PER_RUN


# -- Sending -----------------------------------------------------------------------------------------------------


def _send_waiting(
    session: Session,
    weave_client: WeaveClient,
    settings: SiteSettings,
    by_hand: list[ReportSend],
    *,
    make_pdf: MakePdf,
    now: datetime,
    result: Result,
) -> None:
    kinds = [kind for kind in MonthlyReportKind if _enabled(settings, kind)]
    is_waiting = MonthlyReport.state == MonthlyReportState.WAITING
    waiting = session.scalars(
        sa.select(MonthlyReport.id)
        .where(is_waiting, sa.or_(MonthlyReport.kind.in_(kinds), _goes_by_hand(by_hand)))
        .order_by(MonthlyReport.created_at, MonthlyReport.id)
        .limit(SENT_PER_RUN)
    ).all()
    for row_id in waiting:
        # Held until the commit below, so `stop` either takes it back before Weave is asked or finds it sent.
        row = session.scalar(
            sa.select(MonthlyReport)
            .where(MonthlyReport.id == row_id, is_waiting)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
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
            session.commit()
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
