"""`/admin/drafts`: every proposal and amendment a team hasn't submitted, with what would stop a submit now
(`krater.services.drafts`), and the settings of the weekly Slack reminder to those teams
(`krater.services.draft_reminders`). Admins only."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.services import draft_reminders, drafts, site_settings
from krater.services.actor import Actor
from krater.services.errors import ValidationFailed
from krater.weave import WeaveClient, get_weave_client
from krater.web.csrf import verify_csrf_token
from krater.web.deps import require_admin
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter()


@router.get("/admin/drafts")
def drafts_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    page: int = 1,
):
    overview = drafts.overview(db_session, actor, weave_client, page=page)
    settings = site_settings.current(db_session)
    return templates.TemplateResponse(
        request,
        "admin/drafts.html",
        {
            "overview": overview,
            "rows": overview.rows,
            "sent": draft_reminders.sent_by_draft(db_session),
            "settings": settings,
            "due": len(draft_reminders.due(db_session, now=datetime.now(UTC))),
            "per_run": draft_reminders.PROJECTS_PER_RUN,
            "preview": draft_reminders.preview(settings.draft_reminder_max),
            "idle_days_bounds": site_settings.DRAFT_REMINDER_IDLE_DAYS,
            "max_bounds": site_settings.DRAFT_REMINDER_MAX,
        },
    )


@router.post("/admin/drafts/reminders", dependencies=[Depends(verify_csrf_token)])
def reminder_settings(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    enabled: Annotated[str, Form()] = "",
    idle_days: Annotated[str, Form()] = "",
    maximum: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    try:
        site_settings.set_draft_reminders(
            db_session, actor, enabled=enabled == "yes", idle_days=idle_days, maximum=maximum, reason=reason
        )
    except ValidationFailed as exc:
        db_session.rollback()
        flash(request, " ".join(exc.errors.values()), "error")
        return RedirectResponse("/admin/drafts#reminders", status_code=303)
    db_session.commit()
    flash(request, "Reminder settings saved.", "success")
    return RedirectResponse("/admin/drafts#reminders", status_code=303)


__all__ = ["router"]
