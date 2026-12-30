"""The SIFs that a project's team uploads for its jobs, on the web (docs/compute/sif-uploads.md).

The rules are in `krater.compute.sif_upload`. The browser sends the file straight to the storage, in parts
(`static/js/sif-upload.js`), so the routes it calls answer with JSON. `krater.web.routers.api` has the same for the
command line."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from krater.compute import sif_upload
from krater.compute.image_room import room_for
from krater.config import get_settings
from krater.db import get_session
from krater.models import Project, SifUpload
from krater.services import projects as project_service
from krater.services import teams
from krater.services.actor import Actor
from krater.services.errors import DomainError, InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.storage import StorageError, get_compute_store, get_job_image_store
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, session_actor
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter(prefix="/projects/{project_id}/sifs")
Db = Annotated[Session, Depends(get_session)]
Viewer = Annotated[Actor, Depends(session_actor)]
Fresh = Annotated[Actor, Depends(fresh_actor)]
CSRF = [Depends(verify_csrf_token)]


def shown(session: Session, project: Project) -> bool:
    """Whether the project's pages link to its uploads: it can upload, or has files to look after."""
    settings = get_settings()
    if not settings.compute_on:
        return False
    return sif_upload.why_off(session, project.id, settings) is None or bool(sif_upload.for_project(session, project))


def upload_json(upload: SifUpload) -> dict:
    """An upload as the API and the browser get it."""
    return {
        "id": str(upload.id),
        "name": upload.name,
        "state": upload.state,
        "error": upload.error,
        "sha256": upload.sif_sha256,
        "size_bytes": upload.sif_bytes or upload.upload_bytes,
        "created_at": upload.created_at.isoformat(),
    }


def begun_json(begun: sif_upload.Begun) -> dict:
    return {**upload_json(begun.upload), "part_bytes": begun.part_bytes, "parts": begun.parts}


def _project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    project = project_service.get_project(session, project_id=project_id)
    known = teams.on_team(project, actor.user.id) or actor.is_reviewer or actor.is_admin
    if not (known and get_settings().compute_on):
        raise NotFound(f"No project with id {project_id}.")
    return project


def _refused(session: Session, exc: DomainError | StorageError) -> JSONResponse:
    session.rollback()
    if isinstance(exc, StorageError):
        return JSONResponse({"error": "Krater's storage didn't answer. Try again in a minute."}, status_code=503)
    if isinstance(exc, ValidationFailed):
        return JSONResponse({"error": " ".join(exc.errors.values())}, status_code=422)
    return JSONResponse({"error": exc.message}, status_code=403 if isinstance(exc, NotAllowed) else 409)


@router.get("")
def list_uploads(request: Request, project_id: uuid.UUID, db_session: Db, actor: Viewer):
    project, settings = _project(db_session, actor, project_id), get_settings()
    uploads = sif_upload.for_project(db_session, project)
    return templates.TemplateResponse(
        request,
        "compute/sifs.html",
        {
            "project": project,
            "uploads": uploads,
            "unscanned": {each.id for each in uploads if sif_upload.unscanned(db_session, each, settings)},
            "scans_on": settings.compute_image_scans,
            "off": sif_upload.why_off(db_session, project.id, settings),
            "on_team": actor.is_member and teams.on_team(project, actor.user.id),
            "is_admin": actor.is_admin,
            "sif_max_bytes": sif_upload.MAX_BYTES,
        },
    )


@router.post("", dependencies=CSRF)
def begin(
    project_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    name: Annotated[str, Form()] = "",
    size: Annotated[int, Form()] = 0,
):
    project = _project(db_session, actor, project_id)
    try:
        begun = sif_upload.begin(
            db_session,
            actor,
            project=project,
            name=name,
            size=size,
            store=get_job_image_store(),
            files=get_compute_store(),
            room=room_for(get_settings()),
            now=datetime.now(UTC),
        )
    except (ValidationFailed, NotAllowed, InvalidState, StorageError) as exc:
        return _refused(db_session, exc)
    # The addresses let anybody write the parts of this one file.
    return JSONResponse(begun_json(begun), status_code=201, headers={"Cache-Control": "no-store"})


@router.get("/{upload_id}")
def state(project_id: uuid.UUID, upload_id: uuid.UUID, db_session: Db, actor: Viewer):
    project = _project(db_session, actor, project_id)
    return upload_json(sif_upload.get(db_session, project, upload_id))


@router.post("/{upload_id}/complete", dependencies=CSRF)
def complete(
    project_id: uuid.UUID,
    upload_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    etag: Annotated[list[str] | None, Form()] = None,
):
    project = _project(db_session, actor, project_id)
    upload = sif_upload.get(db_session, project, upload_id)
    try:
        sif_upload.complete(
            db_session, actor, upload=upload, etags=etag or [], store=get_job_image_store(), now=datetime.now(UTC)
        )
    except (ValidationFailed, NotAllowed, InvalidState, StorageError) as exc:
        return _refused(db_session, exc)
    db_session.commit()
    return upload_json(upload)


@router.post("/{upload_id}/delete", dependencies=CSRF)
def delete(
    request: Request,
    project_id: uuid.UUID,
    upload_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    unfinished: Annotated[bool, Form()] = False,
    reason: Annotated[str, Form()] = "",  # an admin's, to delete one that a job uses
):
    """The page's button, or with `unfinished` its script after a failure, which gets what the upload is now."""
    project = _project(db_session, actor, project_id)
    upload = sif_upload.get(db_session, project, upload_id)
    try:
        sif_upload.delete(
            db_session,
            actor,
            upload=upload,
            now=datetime.now(UTC),
            unfinished=unfinished,
            reason=reason if actor.is_admin else None,
        )
    except (InvalidState, ValidationFailed) as exc:
        if unfinished:
            return _refused(db_session, exc)
        db_session.rollback()
        flash(request, exc.message if isinstance(exc, InvalidState) else "; ".join(exc.errors.values()), "error")
    else:
        db_session.commit()
        if unfinished:
            return JSONResponse(upload_json(upload))
        flash(request, f"Deleted {upload.name}. Its space is free again in a few minutes.", "success")
    return RedirectResponse(f"/projects/{project.id}/sifs", status_code=303)


__all__ = ["begun_json", "router", "shown", "upload_json"]
