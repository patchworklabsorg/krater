"""A project's Apptainer definition files on the web: the team submits, a reviewer decides, an admin starts builds.

The rules are in `krater.services.definition_files` and `krater.compute.definition_build`. Not to be confused with
`krater.web.routers.builds`, which build machines call."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.compute import auto_build, definition_build, definition_text
from krater.compute.image_room import room_for
from krater.config import get_settings
from krater.db import get_session
from krater.models import DefinitionBuild, Project
from krater.services import compute_jobs, definition_files, teams
from krater.services import projects as project_service
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotFound, ValidationFailed
from krater.storage import StorageError, get_compute_store, get_job_image_store
from krater.weave import WeaveClient, get_weave_client
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, session_actor
from krater.web.flash import flash
from krater.web.routers.builds import script
from krater.web.templates import templates


def _enabled() -> None:
    if not definition_files.enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


router = APIRouter(prefix="/projects/{project_id}/definitions", dependencies=[Depends(_enabled)])
Db = Annotated[Session, Depends(get_session)]
Viewer = Annotated[Actor, Depends(session_actor)]
Fresh = Annotated[Actor, Depends(fresh_actor)]
CSRF = [Depends(verify_csrf_token)]


def _project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    project = project_service.get_project(session, project_id=project_id)
    if not (teams.on_team(project, actor.user.id) or actor.is_reviewer or actor.is_admin):
        raise NotFound(f"No project with id {project_id}.")
    return project


def _list_page(request: Request, session: Session, actor: Actor, project: Project, *, errors=None, posted=None):
    return templates.TemplateResponse(
        request,
        "compute/definitions.html",
        {
            "project": project,
            "definitions": definition_files.for_project(session, project),
            "auto": auto_build.on(),
            "can_submit": teams.on_team(project, actor.user.id) and project.status in definition_files.SUBMIT_STATUSES,
            "max_kb": definition_text.MAX_BYTES // 1024,
            "errors": errors or {},
            "posted": posted or {},
        },
        status_code=422 if errors else 200,
    )


@router.get("")
def list_definitions(request: Request, project_id: uuid.UUID, db_session: Db, actor: Viewer):
    return _list_page(request, db_session, actor, _project(db_session, actor, project_id))


@router.post("", dependencies=CSRF)
def submit_definition(
    request: Request,
    project_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    content: Annotated[str, Form()] = "",
    note: Annotated[str, Form()] = "",
):
    project = _project(db_session, actor, project_id)
    try:
        definition = definition_files.submit(
            db_session, actor, project=project, content=content, note=note, now=datetime.now(UTC)
        )
    except ValidationFailed as exc:
        db_session.rollback()
        posted = {"content": content, "note": note}
        return _list_page(request, db_session, actor, project, errors=exc.errors, posted=posted)
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
        return RedirectResponse(f"/projects/{project.id}/definitions", status_code=303)
    db_session.commit()
    flash(request, f"Submitted version {definition.version}. A reviewer reads it next.", "success")
    return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)


def _page(
    request: Request, session: Session, actor: Actor, project: Project, definition, *, errors=None, posted=None, **extra
):
    jobs = definition_files.active_jobs(session, definition)
    response = templates.TemplateResponse(
        request,
        "compute/definition.html",
        {
            "project": project,
            "definition": definition,
            "lines": [
                (line, definition_text.right_to_left(line)) for line in definition.content.rstrip("\n").split("\n")
            ],
            "can_decide": definition.state == "pending" and definition_files.can_decide(actor, definition),
            "can_revoke": definition.approved and (actor.is_reviewer or actor.is_admin),
            "is_admin": actor.is_admin,
            "can_start": definition_build.can_start(actor, definition),
            "open_build": next((build for build in definition.builds if build.open), None),
            "auto": auto_build.on(),
            "describe_build": auto_build.describe,
            "jobs": jobs,
            "can_cancel_jobs": actor.is_admin or teams.on_team(project, actor.user.id),
            "cancel_needs_reason": compute_jobs.is_override(actor, project),
            "errors": errors or {},
            "posted": posted or {},
            **extra,
        },
        status_code=422 if errors else 200,
    )
    return response


@router.get("/{definition_id}")
def show_definition(request: Request, project_id: uuid.UUID, definition_id: uuid.UUID, db_session: Db, actor: Viewer):
    project = _project(db_session, actor, project_id)
    definition = definition_files.get(db_session, project, definition_id)
    return _page(request, db_session, actor, project, definition)


@router.post("/{definition_id}/{action}", dependencies=CSRF)
def decide(
    request: Request,
    project_id: uuid.UUID,
    definition_id: uuid.UUID,
    action: str,
    db_session: Db,
    actor: Fresh,
    reason: Annotated[str, Form()] = "",
):
    """Approve, refuse or revoke, with a reason."""
    if action not in ("approve", "refuse", "revoke"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    project = _project(db_session, actor, project_id)
    definition = definition_files.get(db_session, project, definition_id)
    now = datetime.now(UTC)
    try:
        if action == "revoke":
            definition_files.revoke(db_session, actor, definition=definition, reason=reason, now=now)
        else:
            definition_files.decide(
                db_session, actor, definition=definition, approve=action == "approve", reason=reason, now=now
            )
    except ValidationFailed as exc:
        db_session.rollback()
        return _page(request, db_session, actor, project, definition, errors=exc.errors, posted={"reason": reason})
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, f"Version {definition.version} is {definition.state}.", "success")
    return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)


@router.post("/{definition_id}/builds/start", dependencies=CSRF)
def start_build(
    request: Request,
    project_id: uuid.UUID,
    definition_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    """Have Krater build it, where it does that itself (`auto_build`). Otherwise open a build, and show its ticket in
    this one answer: Krater keeps only the hash."""
    project = _project(db_session, actor, project_id)
    definition = definition_files.get(db_session, project, definition_id)
    if auto_build.on():
        try:
            auto_build.want(db_session, actor, definition=definition, now=datetime.now(UTC))
            db_session.commit()
        except InvalidState as exc:
            db_session.rollback()
            flash(request, exc.message, "error")
        else:
            flash(request, "Krater starts the build within a few minutes. This page shows how far it is.", "success")
        return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)
    try:
        _, ticket = definition_build.start(
            db_session,
            actor,
            definition=definition,
            weave_client=weave_client,
            store=get_job_image_store(),
            files=get_compute_store(),
            room=room_for(get_settings()),
            builder=definition_build.get_builder(),
            now=datetime.now(UTC),
        )
        # One that Krater was to build, before it was set to builds by hand: this is that build.
        auto_build.unwant(definition)
        db_session.commit()
    except (InvalidState, StorageError) as exc:
        db_session.rollback()
        message = exc.message if isinstance(exc, InvalidState) else "Krater's storage didn't answer; try again."
        flash(request, message, "error")
        return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)
    db_session.refresh(definition)
    settings = get_settings()
    response = _page(
        request,
        db_session,
        actor,
        project,
        definition,
        ticket=ticket,
        krater_url=(settings.compute_runner_url or settings.base_url).rstrip("/"),
        script_sha256=script()[1],
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/{definition_id}/builds/stop-waiting", dependencies=CSRF)
def stop_waiting(request: Request, project_id: uuid.UUID, definition_id: uuid.UUID, db_session: Db, actor: Fresh):
    """Take back a build that Krater hasn't started yet."""
    project = _project(db_session, actor, project_id)
    definition = definition_files.get(db_session, project, definition_id)
    try:
        auto_build.stop_waiting(db_session, actor, definition=definition)
        db_session.commit()
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        flash(request, "Krater doesn't start that build any more.", "success")
    return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)


@router.post("/{definition_id}/builds/{build_id}/cancel", dependencies=CSRF)
def cancel_build(
    request: Request,
    project_id: uuid.UUID,
    definition_id: uuid.UUID,
    build_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
):
    project = _project(db_session, actor, project_id)
    definition = definition_files.get(db_session, project, definition_id)
    build = db_session.get(DefinitionBuild, build_id)
    if build is None or build.definition_id != definition.id:
        raise NotFound("No such build.")
    try:
        definition_build.cancel(
            db_session, actor, build=build, builder=definition_build.get_builder(), now=datetime.now(UTC)
        )
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        machine = "Krater deletes its machine." if build.auto else "Delete its machine if you made one."
        flash(request, f"Cancelled the build. {machine}", "success")
    return RedirectResponse(f"/projects/{project.id}/definitions/{definition.id}", status_code=303)


__all__ = ["router"]
