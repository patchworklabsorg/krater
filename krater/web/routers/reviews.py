"""The review queue: `/reviews`, reviewers only."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.models import Project, ProjectStatus
from krater.services import definition_files, people, provider_settings, residency, teams
from krater.services import projects as project_service
from krater.services.actor import Actor
from krater.weave import WeaveClient, get_weave_client
from krater.web.deps import require_reviewer
from krater.web.templates import templates

router = APIRouter()


@router.get("/reviews")
def review_queue(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_reviewer)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    us_residents: bool = False,
):
    queue = project_service.review_queue(db_session, actor)
    context = {"queue": queue, "us_residents": us_residents, "residency_unavailable": False, "approved_residents": []}
    context["definitions"] = definition_files.pending_for(db_session, actor)
    # Approved without a choice of where their jobs run, as with Slack's button. Nobody chooses for their own project.
    context["without_source"] = [
        project
        for project in provider_settings.without_source(db_session)
        if not teams.has_conflict(project, actor.user.id)
    ]
    if us_residents:
        # Picking OSPool projects (`krater.services.residency`): the pending queue and the approved projects, each
        # kept only when the whole team is verified US residents. The lookups run only with the filter on.
        approved = list(
            db_session.scalars(
                sa.select(Project)
                .where(Project.status == ProjectStatus.APPROVED, Project.admin_test.is_(False))
                .order_by(Project.created_at.desc())
            )
        )
        by_id = {revision.project_id: revision for revision in queue}
        kept, unavailable = residency.resident_teams(
            db_session, weave_client, [revision.project for revision in queue] + approved
        )
        kept_ids = {project.id for project in kept}
        context.update(
            queue=[revision for revision in queue if revision.project_id in kept_ids],
            approved_residents=[project for project in approved if project.id in kept_ids and project.id not in by_id],
            residency_unavailable=unavailable,
        )
    context["leads"] = people.names(weave_client, {revision.project.submitter for revision in context["queue"]})
    context["waiting_text"] = _waiting_text
    return templates.TemplateResponse(request, "reviews/queue.html", context)


def _waiting_text(submitted_at: datetime) -> str:
    days = (datetime.now(UTC) - submitted_at).days
    return "waiting since today" if days < 1 else f"waiting {days} day{'' if days == 1 else 's'}"


__all__ = ["router"]
