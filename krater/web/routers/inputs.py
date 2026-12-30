"""A project's inputs on the web: look through them, upload files and folders, delete them.

The rules are in `krater.services.compute_inputs`, and `krater.web.routers.api` has the same for the command line. The
browser sends the files straight to the storage (`static/js/input-upload.js`), so what its script calls answers with
JSON."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from krater.compute import runner_api
from krater.config import get_settings
from krater.db import get_session
from krater.models import Project
from krater.services import compute_inputs, teams
from krater.services import projects as project_service
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, NotFound, ValidationFailed
from krater.storage import StorageError, get_compute_store
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, session_actor
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter(prefix="/projects/{project_id}/inputs")
Db = Annotated[Session, Depends(get_session)]
Viewer = Annotated[Actor, Depends(session_actor)]
Fresh = Annotated[Actor, Depends(fresh_actor)]
CSRF = [Depends(verify_csrf_token)]
#: The most rows that the page shows of one folder.
ROWS_SHOWN = 1000
NO_ANSWER = "Krater's storage didn't answer. Try again in a minute."


def upload_widget(project: Project) -> dict:
    """What a page that uploads inputs gives its script (`compute/_input_upload.html`)."""
    return {"input_name_pattern": runner_api.NAME_RE.pattern, "input_url": f"/projects/{project.id}/inputs"}


def can_change(actor: Actor, project: Project) -> bool:
    return actor.is_member and teams.on_team(project, actor.user.id)


def _project(session: Session, actor: Actor, project_id: uuid.UUID) -> Project:
    project = project_service.get_project(session, project_id=project_id)
    known = teams.on_team(project, actor.user.id) or actor.is_reviewer or actor.is_admin
    if not (known and get_settings().compute_on):
        raise NotFound(f"No project with id {project_id}.")
    return project


def _refused(exc: ValidationFailed | NotAllowed | StorageError) -> JSONResponse:
    if isinstance(exc, StorageError):
        return JSONResponse({"error": NO_ANSWER}, status_code=503)
    if isinstance(exc, ValidationFailed):
        return JSONResponse({"error": " ".join(exc.errors.values())}, status_code=422)
    return JSONResponse({"error": exc.message}, status_code=403)


@router.get("")
def list_inputs(request: Request, project_id: uuid.UUID, db_session: Db, actor: Viewer, path: str = ""):
    """The inputs, a folder at a time (`?path=data/`)."""
    project = _project(db_session, actor, project_id)
    folder = f"{path.strip('/')}/" if path.strip("/") else ""
    try:
        files = compute_inputs.list_inputs(get_compute_store(), project.id)
    except StorageError:
        files = None
    rows = compute_inputs.in_folder(files or [], folder)
    parts = folder.split("/")[:-1]
    return templates.TemplateResponse(
        request,
        "compute/inputs.html",
        {
            "project": project,
            "files": files,
            "folder": folder,
            "crumbs": [{"name": part, "path": "/".join(parts[: i + 1]) + "/"} for i, part in enumerate(parts)],
            "rows": rows[:ROWS_SHOWN],
            "more": max(0, len(rows) - ROWS_SHOWN),
            "total_bytes": sum(file.size_bytes for file in files or []),
            "can_change": can_change(actor, project),
            "can_delete": compute_inputs.can_delete(actor, project),
            **upload_widget(project),
        },
    )


@router.get("/stored")
def stored(project_id: uuid.UUID, db_session: Db, actor: Fresh):
    """Every input's size by name, for the script to skip what is there already."""
    project = _project(db_session, actor, project_id)
    try:
        files = compute_inputs.list_inputs(get_compute_store(), project.id)
    except StorageError as exc:
        return _refused(exc)
    return JSONResponse(
        {"files": {file.name: file.size_bytes for file in files}}, headers={"Cache-Control": "no-store"}
    )


@router.post("/begin", dependencies=CSRF)
def begin(project_id: uuid.UUID, db_session: Db, actor: Fresh, files: Annotated[str, Form()] = ""):
    """Where to send each of `files`, a JSON list of names and sizes: as `POST /api/v1/projects/{id}/inputs/upload`
    says for one, or its `error`."""
    project = _project(db_session, actor, project_id)
    try:
        wanted = json.loads(files)
    except (ValueError, RecursionError):
        wanted = None
    try:
        uploads = compute_inputs.begin_uploads(
            db_session, get_compute_store(), actor, project=project, files=wanted, now=datetime.now(UTC)
        )
    except (ValidationFailed, NotAllowed, StorageError) as exc:
        db_session.rollback()
        return _refused(exc)
    db_session.commit()
    # Whoever has the addresses can write these files.
    return JSONResponse({"uploads": uploads}, headers={"Cache-Control": "no-store"})


@router.post("/complete", dependencies=CSRF)
def complete(
    project_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    name: Annotated[str, Form()] = "",
    upload_id: Annotated[str, Form()] = "",
    etags: Annotated[str, Form()] = "",
):
    """All parts of a file are stored. `etags`: what the storage said of each, a JSON list. In one field because a form
    has at most 1,000, and a file up to 10,000 parts."""
    project = _project(db_session, actor, project_id)
    try:
        parts = json.loads(etags)
    except (ValueError, RecursionError):
        parts = []
    if not isinstance(parts, list) or not all(isinstance(each, str) for each in parts):
        parts = []
    try:
        compute_inputs.complete_upload(
            get_compute_store(), actor, project=project, name=name, upload_id=upload_id, etags=parts
        )
    except (ValidationFailed, NotAllowed, StorageError) as exc:
        return _refused(exc)
    return {"ok": True}


@router.post("/delete", dependencies=CSRF)
def delete(
    request: Request,
    project_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    name: Annotated[str, Form()] = "",
):
    """Delete one input, or a folder of them (its name ends in /)."""
    project = _project(db_session, actor, project_id)
    try:
        count = compute_inputs.delete_input(db_session, get_compute_store(), actor, project=project, name=name)
    except ValidationFailed as exc:
        flash(request, " ".join(exc.errors.values()), "error")
    except StorageError:
        db_session.rollback()
        flash(request, NO_ANSWER, "error")
    else:
        db_session.commit()
        flash(
            request,
            f"Deleted {name}" + (f" ({count:,} {'file' if count == 1 else 'files'})." if name.endswith("/") else "."),
            "success",
        )
    parent = name.rstrip("/").rpartition("/")[0]
    query = f"?path={quote(parent + '/', safe='/')}" if parent else ""
    return RedirectResponse(f"/projects/{project.id}/inputs{query}", status_code=303)


__all__ = ["can_change", "router", "upload_widget"]
