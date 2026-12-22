"""The public gallery: `/gallery`, `/gallery/{id}`. Completed projects, and the ones from before Krater that admins
published (`krater.services.past_projects`). No auth -- anything else 404s, so an unfinished project's details
never leak here."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.models import PastProject, Project, ProjectRevision, ProjectStatus, User
from krater.services import budget, past_projects, people, screenshots, site_settings, teams
from krater.services import projects as project_service
from krater.services import users as user_service
from krater.services.errors import NotAMember, NotFound
from krater.storage import ObjectStore, get_object_store
from krater.weave import WeaveClient, WeaveUnavailableError, get_weave_client
from krater.web.deps import current_user
from krater.web.templates import templates

router = APIRouter()


def primary_image_url(store: ObjectStore, revision: ProjectRevision | PastProject | None) -> str | None:
    """A short-lived presigned GET URL for `revision`'s primary image, if it has one. The gallery only calls this
    for a `completed` project's revision, per docs/SPEC.md: "only objects from approved completion revisions are
    served publicly" (the completion form's preview calls it for the team's own draft)."""
    if revision is None or not revision.screenshot_keys:
        return None
    return store.presign_download(revision.screenshot_keys[0])


def public_team(db_session: Session, weave_client: WeaveClient, project: Project) -> tuple[list[str], int]:
    """How the gallery names `project`'s team: `krater.services.people.public_names`."""
    team_ids = teams.team_user_ids(project)
    by_id = {user.id: user for user in db_session.scalars(sa.select(User).where(User.id.in_(team_ids)))}
    return people.public_names(
        weave_client,
        [by_id[user_id] for user_id in team_ids if user_id in by_id],
        minors=site_settings.current(db_session).gallery_minor_names,
    )


@router.get("/gallery")
def gallery_index(request: Request, db_session: Annotated[Session, Depends(get_session)]):
    completed = list(
        db_session.scalars(
            sa.select(Project).where(Project.status == ProjectStatus.COMPLETED).order_by(Project.updated_at.desc())
        )
    )
    store = get_object_store()
    entries = [
        {
            "id": project.id,
            "title": project.title,
            "summary": project.current_revision.summary if project.current_revision else "",
            "tags": project.current_revision.tags if project.current_revision else [],
            "spend_cents": budget.latest_spend_cents(db_session, project),
            "finished_on": None,
            "thumbnail_url": primary_image_url(store, project.current_revision),
        }
        for project in completed
    ]
    # After Krater's own, which are all newer: the latest finished first, then those with no date by title.
    past = sorted(past_projects.published(db_session), key=lambda each: each.title.casefold())
    past.sort(key=lambda each: each.finished_on or date.min, reverse=True)
    entries += [
        {
            "id": each.id,
            "title": each.title,
            "summary": each.summary,
            "tags": each.tags,
            "spend_cents": None,
            "finished_on": each.finished_on,
            "thumbnail_url": primary_image_url(store, each),
        }
        for each in past
    ]
    return templates.TemplateResponse(request, "gallery/index.html", {"entries": entries})


def _published_past_project(db_session: Session, past_id: uuid.UUID) -> PastProject | None:
    past = past_projects.find(db_session, past_id)
    return past if past is not None and past.published_at is not None else None


@router.get("/gallery/{project_id}")
def gallery_detail(
    request: Request,
    project_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    if past := _published_past_project(db_session, project_id):
        team, unnamed = past_projects.credited(
            db_session, weave_client, past, minors=site_settings.current(db_session).gallery_minor_names
        )
        return templates.TemplateResponse(
            request,
            "gallery/detail.html",
            {
                "title": past.title,
                "entry": past,
                "repo_url": past.repo_url,
                "team": team,
                "unnamed": unnamed,
                "spend_cents": None,
                "finished_on": past.finished_on,
                "image_url": primary_image_url(get_object_store(), past),
            },
        )

    project = project_service.get_project(db_session, project_id=project_id)
    if project.status is not ProjectStatus.COMPLETED:
        raise NotFound(f"No completed project with id {project_id}.")

    # A completed project's `current_revision` is its approved completion revision: approving a
    # completion moves the project straight to `completed` without opening another draft.
    revision = project.current_revision
    team, unnamed = public_team(db_session, weave_client, project)
    return templates.TemplateResponse(
        request,
        "gallery/detail.html",
        {
            "title": project.title,
            "entry": revision,
            "repo_url": project.repo_url,
            "team": team,
            "unnamed": unnamed,
            "spend_cents": budget.latest_spend_cents(db_session, project),
            "finished_on": None,
            "image_url": primary_image_url(get_object_store(), revision),
        },
    )


@router.get("/gallery/{past_id}/images/{name}")
def past_project_image(
    request: Request,
    past_id: uuid.UUID,
    name: str,
    db_session: Annotated[Session, Depends(get_session)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
    store: Annotated[ObjectStore, Depends(get_object_store)],
    user: Annotated[User | None, Depends(current_user)],
):
    """An image a past project's write-up shows: a redirect to a short-lived storage URL, for anyone once it's
    published, and before that for admins and whoever added it (their preview). Anything else is a 404, as
    `project_image` answers."""
    past = past_projects.find(db_session, past_id)
    key = screenshots.find_image_key(past, name)
    if past is None or key is None:
        raise NotFound("No such image.")
    if past.published_at is None:
        try:
            actor = user_service.authorize(db_session, weave_client, user, fresh=False) if user is not None else None
            allowed = actor is not None and (actor.is_admin or past.created_by_id == actor.user.id)
        except (NotAMember, WeaveUnavailableError):
            allowed = False
        if not allowed:
            raise NotFound("No such image.")
    response = RedirectResponse(store.presign_download(key), status_code=307)
    # As `project_image`: shorter than the storage URL lives, and never in a shared cache.
    response.headers["Cache-Control"] = "private, max-age=600"
    return response


__all__ = ["primary_image_url", "public_team", "router"]
