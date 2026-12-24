"""Monthly reports: a member's own at `/account/reports`, and for admins `/admin/reports` (which kinds go out, what
went out) and each lending group's report to read and approve (`krater.services.monthly_reports`,
`krater.services.partner_reports`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.db import get_session
from krater.models import MonthlyReportKind, PartnerReportState, ReportAudience
from krater.partner.sites import current as partner_sites
from krater.services import monthly_reports, partner_reports, report_writer, site_settings
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotFound, ValidationFailed
from krater.services.report_blocks import Month, digest
from krater.web import report_pdf
from krater.web.csrf import verify_csrf_token
from krater.web.deps import require_admin, session_actor
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter()

PAGE = "/admin/reports"


# -- A member's own ----------------------------------------------------------------------------------------------


@router.get("/account/reports")
def my_reports(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(session_actor)],
    month: str = "",
):
    by_month: dict = {}
    for row in monthly_reports.for_member(db_session, actor.user):
        by_month.setdefault(Month(row.month), {})[row.kind] = row
    chosen = Month.parse(month) if month else next(iter(by_month), None)
    if month and chosen not in by_month:
        raise NotFound("You have no report for that month.")
    rows = by_month.get(chosen, {})
    return templates.TemplateResponse(
        request,
        "account/reports.html",
        {
            "months": list(by_month),
            "chosen": chosen,
            "own": rows.get(MonthlyReportKind.MEMBER),
            "guardian": rows.get(MonthlyReportKind.GUARDIAN),
        },
    )


# -- Admins ------------------------------------------------------------------------------------------------------


#: The audiences an admin can send a month's reports to by hand.
AUDIENCES = {
    ReportAudience.MEMBER: "Members who were active that month",
    ReportAudience.GUARDIAN: "Parents and guardians who asked for them",
    ReportAudience.STAFF: "Reviewers and admins",
}


def _known_source(db_session: Session, source: str) -> str:
    """The group's own code, as Krater has it: what the address said goes into no redirect."""
    for known in _sources(db_session):
        if known == source:
            return known
    raise NotFound("No such partner.")


def _sources(db_session: Session) -> list[str]:
    return partner_reports.sources(db_session, sites=partner_sites(get_settings().partner_sites_file).codes)


@router.get(PAGE)
def reports_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    now = datetime.now(UTC)
    month = Month.of(now).previous
    groups = []
    for source in _sources(db_session):
        groups.append(
            {
                "source": source,
                "label": partner_reports.label(source),
                "contacts": len(partner_reports.contacts(db_session, source)),
                "lent": partner_reports.lent(db_session, source, month),
                "report": partner_reports.saved(db_session, source, month),
            }
        )
    return templates.TemplateResponse(
        request,
        "admin/reports.html",
        {
            "settings": site_settings.current(db_session),
            "choices": site_settings.REPORT_SETTINGS,
            "next_send": monthly_reports.next_send(now),
            "sending": monthly_reports.due_month(now),
            "month": month,
            "groups": groups,
            "counts": monthly_reports.counts(db_session),
            "failures": monthly_reports.failures(db_session),
            "audiences": AUDIENCES,
            "months_by_hand": monthly_reports.months_by_hand(now),
            "sends": [(send, Month(send.month)) for send in monthly_reports.recent_sends(db_session)],
            "window_days": monthly_reports.SEND_WINDOW.days,
        },
    )


@router.post(f"{PAGE}/settings", dependencies=[Depends(verify_csrf_token)])
def save_settings(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    enabled: Annotated[list[str] | None, Form()] = None,
    reason: Annotated[str, Form()] = "",
):
    try:
        site_settings.set_monthly_reports(db_session, actor, enabled=set(enabled or []), reason=reason)
    except ValidationFailed as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()), "error")
        return RedirectResponse(PAGE, status_code=303)
    db_session.commit()
    flash(request, "Report settings saved.", "success")
    return RedirectResponse(PAGE, status_code=303)


@router.post(f"{PAGE}/send", dependencies=[Depends(verify_csrf_token)])
def send_by_hand(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    audience: Annotated[str, Form()] = "",
    month: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    chosen = Month.parse(month)
    if chosen is None or audience not in set(ReportAudience):
        raise NotFound("There are no such reports.")
    try:
        monthly_reports.send_by_hand(
            db_session,
            actor,
            audience=ReportAudience(audience),
            month=chosen,
            reason=reason,
            now=datetime.now(UTC),
        )
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        flash(request, _text(exc), "error")
        return RedirectResponse(f"{PAGE}#by-hand", status_code=303)
    db_session.commit()
    flash(request, f"The reports for {chosen.label} start to go out within a minute.", "success")
    return RedirectResponse(f"{PAGE}#by-hand", status_code=303)


@router.post(f"{PAGE}/send/{{send_id}}/stop", dependencies=[Depends(verify_csrf_token)])
def stop_send(
    request: Request,
    send_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    try:
        monthly_reports.stop(db_session, actor, send_id=send_id, now=datetime.now(UTC))
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(f"{PAGE}#by-hand", status_code=303)
    db_session.commit()
    flash(request, "Stopped. The reports that hadn't gone out won't.", "success")
    return RedirectResponse(f"{PAGE}#by-hand", status_code=303)


@router.get(f"{PAGE}/preview")
def staff_preview(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    """The signed-in admin's own report for the last full month, as it would be written now."""
    month = Month.of(datetime.now(UTC)).previous
    report = report_writer.staff_report(db_session, actor, month, base_url=get_settings().base_url)
    return templates.TemplateResponse(request, "admin/report_preview.html", {"report": report, "month": month})


@router.get(f"{PAGE}/partners/{{source}}")
def partner_page(
    request: Request,
    source: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    month: str = "",
):
    source = _known_source(db_session, source)
    months = partner_reports.open_months(datetime.now(UTC))
    chosen = Month.parse(month) if month else (months[0] if months else None)
    report = partner_reports.saved(db_session, source, chosen) if chosen else None
    if month and report is None and chosen not in months:
        raise NotFound("There is no report for that month.")
    approved = report is not None and report.state is PartnerReportState.APPROVED
    return templates.TemplateResponse(
        request,
        "admin/report_partner.html",
        {
            "source": source,
            "label": partner_reports.label(source),
            "contacts": partner_reports.contacts(db_session, source),
            "months": months,
            "chosen": chosen,
            "lent": partner_reports.lent(db_session, source, chosen) if chosen else None,
            "report": report,
            "read": digest(report.subject, report.blocks) if report else "",
            "sends": monthly_reports.sends_of(db_session, report) if report else {},
            "without_it": partner_reports.without_it(db_session, report) if approved and chosen in months else [],
            "enabled": site_settings.current(db_session).partner_reports_enabled,
            "note_max": partner_reports.NOTE_MAX_CHARS,
        },
    )


def _back(source: str, month: Month | None = None, *, at: str = "") -> RedirectResponse:
    query = f"?month={month.key}" if month else ""
    return RedirectResponse(f"{PAGE}/partners/{source}{query}{at}", status_code=303)


@router.post(f"{PAGE}/partners/{{source}}/contacts", dependencies=[Depends(verify_csrf_token)])
def add_contact(
    request: Request,
    source: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    email: Annotated[str, Form()] = "",
):
    source = _known_source(db_session, source)
    try:
        partner_reports.add_contact(db_session, actor, source=source, email=email)
    except ValidationFailed as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()), "error")
        return _back(source)
    db_session.commit()
    flash(request, "Contact added.", "success")
    return _back(source)


@router.post(f"{PAGE}/partners/contacts/{{contact_id}}/delete", dependencies=[Depends(verify_csrf_token)])
def remove_contact(
    request: Request,
    contact_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    source = partner_reports.remove_contact(db_session, actor, contact_id=contact_id)
    db_session.commit()
    flash(request, "Contact removed.", "success")
    return RedirectResponse(PAGE if source not in _sources(db_session) else f"{PAGE}/partners/{source}", 303)


@router.post(f"{PAGE}/partners/{{source}}/save", dependencies=[Depends(verify_csrf_token)])
def save_partner_report(
    request: Request,
    source: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    month: Annotated[str, Form()] = "",
    project_id: Annotated[list[uuid.UUID] | None, Form()] = None,
    note: Annotated[str, Form()] = "",
):
    source = _known_source(db_session, source)
    chosen = Month.parse(month)
    if chosen is None:
        raise NotFound("There is no report for that month.")
    try:
        partner_reports.save(
            db_session,
            actor,
            source=source,
            month=chosen,
            project_ids=set(project_id or []),
            note=note,
            base_url=get_settings().base_url,
            now=datetime.now(UTC),
        )
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        flash(request, _text(exc), "error")
        return _back(source, chosen)
    db_session.commit()
    flash(request, "Report saved. Read it below, then approve it.", "success")
    return _back(source, chosen, at="#read")


def _text(exc: InvalidState | ValidationFailed) -> str:
    return " ".join(exc.errors.values()) if isinstance(exc, ValidationFailed) else exc.message


@router.post(f"{PAGE}/partners/{{source}}/approve", dependencies=[Depends(verify_csrf_token)])
def approve_partner_report(
    request: Request,
    source: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    month: Annotated[str, Form()] = "",
    read: Annotated[str, Form()] = "",
):
    source = _known_source(db_session, source)
    chosen = Month.parse(month)
    if chosen is None:
        raise NotFound("There is no report for that month.")
    try:
        queued = partner_reports.approve(
            db_session, actor, source=source, month=chosen, read=read, now=datetime.now(UTC)
        )
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return _back(source, chosen)
    db_session.commit()
    flash(request, f"Approved. It goes to {_contacts(len(queued))} within a few minutes.", "success")
    return _back(source, chosen)


@router.post(f"{PAGE}/partners/{{source}}/send-again", dependencies=[Depends(verify_csrf_token)])
def send_partner_report_again(
    request: Request,
    source: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    month: Annotated[str, Form()] = "",
):
    source = _known_source(db_session, source)
    chosen = Month.parse(month)
    if chosen is None:
        raise NotFound("There is no report for that month.")
    try:
        queued = partner_reports.send_again(db_session, actor, source=source, month=chosen, now=datetime.now(UTC))
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return _back(source, chosen)
    db_session.commit()
    flash(request, f"It goes to {_contacts(len(queued))} within a few minutes.", "success")
    return _back(source, chosen)


def _contacts(number: int) -> str:
    return f"{number} contact{'s' if number != 1 else ''}"


@router.get(f"{PAGE}/partners/{{source}}/{{month}}.pdf")
def partner_pdf(
    source: str,
    month: str,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    chosen = Month.parse(month)
    report = partner_reports.saved(db_session, source, chosen) if chosen else None
    if report is None:
        raise NotFound("Save the report first.")
    return Response(
        content=report_pdf.to_pdf(report.subject, report.blocks),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{monthly_reports.pdf_name(chosen)}"',
            "Cache-Control": "no-store",
        },
    )


__all__ = ["router"]
