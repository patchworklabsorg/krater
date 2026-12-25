"""Pages about what jobs left: several side by side, the output of each machine of a cluster, and what the browser needs
to download everything at once (`static/js/download-all.js`)."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from krater.db import get_session
from krater.models import ComputeJob
from krater.services import compute_files, job_compare, workspaces
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, ValidationFailed
from krater.storage import StorageError, get_compute_store
from krater.web.deps import fresh_actor
from krater.web.routers.compute import _job, _project, _require_compute
from krater.web.templates import templates

router = APIRouter()
Db = Annotated[Session, Depends(get_session)]
#: They all show what a job wrote, or sign addresses for it.
Fresh = Annotated[Actor, Depends(fresh_actor)]
#: How much of the end of each machine's output one page shows.
MACHINE_LOG_BYTES = 8 * 1024
NO_ANSWER = "Krater's storage didn't answer. Try again in a minute."


@router.get("/projects/{project_id}/compute/compare")
def compare_jobs(
    request: Request,
    project_id: uuid.UUID,
    db_session: Db,
    actor: Fresh,
    job: Annotated[list[uuid.UUID] | None, Query()] = None,
    sweep: str = "",
    other: str = "",
):
    """The chosen jobs side by side (`job`, repeated), those of a sweep, and any other by id."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    if not compute_files.can_read(actor, project):
        raise NotAllowed("Only the project's team and admins can read a job's output and files.")
    listed = job_compare.comparable(db_session, project)
    sweeps = job_compare.sweeps_of(listed)
    asked = set(job or [])
    chosen = [*sweeps.get(sweep, []), *(each for each in reversed(listed) if each.id in asked)]
    errors = {"sweep": f"No jobs named {sweep}-0, {sweep}-1, … here."} if sweep and sweep not in sweeps else {}
    try:
        chosen += [job_compare.find(db_session, actor, ref) for ref in re.split(r"[\s,]+", other) if ref]
    except ValidationFailed as exc:
        errors |= exc.errors
    chosen = list({each.id: each for each in chosen}.values())
    if len(chosen) > job_compare.MAX_JOBS:
        errors["job"] = f"Compare at most {job_compare.MAX_JOBS} jobs at once. These are the first of them."
        chosen = chosen[: job_compare.MAX_JOBS]
    columns = job_compare.compare(get_compute_store(), actor, chosen)
    names = sorted({name for column in columns for name in column.metrics})
    now = datetime.now(UTC)
    return templates.TemplateResponse(
        request,
        "compute/compare.html",
        {
            "project": project,
            "jobs": listed,
            "sweeps": sweeps,
            "sweep": sweep,
            "other": other,
            "columns": columns,
            "facts": [(job_compare.runtime(each.job, now=now), job_compare.gpu(each.job)) for each in columns],
            "metrics": names[: job_compare.MAX_ROWS],
            "more": max(0, len(names) - job_compare.MAX_ROWS),
            "cell": job_compare.cell,
            "chosen": {each.id for each in chosen},
            "errors": errors,
        },
        status_code=422 if errors else 200,
    )


@router.get("/projects/{project_id}/compute/{job_id}/logs")
def cluster_logs(request: Request, project_id: uuid.UUID, job_id: uuid.UUID, db_session: Db, actor: Fresh):
    """The end of the output of each machine that the job runs on (`krater logs --machine all`)."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    members: list[ComputeJob] = job.cluster.members if job.cluster is not None else [job]
    store = get_compute_store()
    try:
        tails = [compute_files.log_tail(store, actor, job=row, max_bytes=MACHINE_LOG_BYTES) for row in members]
    except StorageError:
        tails = None
    over = job.cluster.is_final if job.cluster is not None else not job.is_active
    return templates.TemplateResponse(
        request,
        "compute/logs.html",
        {
            "project": project,
            "job": job,
            "logs": None if tails is None else list(zip(members, tails, strict=True)),
            "is_live": not over,
        },
    )


@router.get("/projects/{project_id}/compute/{job_id}/downloads")
def job_downloads(project_id: uuid.UUID, job_id: uuid.UUID, db_session: Db, actor: Fresh):
    """Each file of the job with an address that works for 15 minutes, for the script to put in one ZIP file."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    job = _job(db_session, project, job_id)
    try:
        found = compute_files.list_downloads(get_compute_store(), actor, job=job)
    except StorageError:
        return JSONResponse({"error": NO_ANSWER}, status_code=503)
    return _addresses(
        [
            {
                "path": f"{file.area}/{file.name}",
                "type": "file",
                "size": file.size_bytes,
                "url": url,
                "mtime": file.modified.timestamp() if file.modified else None,
            }
            for file, url in found
        ]
    )


@router.get("/projects/{project_id}/files/workspaces/{workspace_id}/downloads")
def workspace_downloads(project_id: uuid.UUID, workspace_id: uuid.UUID, db_session: Db, actor: Fresh):
    """As `job_downloads`, for a saved /workspace: with its folders, permissions, times and symlinks."""
    _require_compute()
    project = _project(db_session, actor, project_id)
    workspace = workspaces.get(db_session, actor, project, workspace_id)
    try:
        shown, urls = workspaces.downloads(get_compute_store(), workspace)
    except StorageError:
        return JSONResponse({"error": NO_ANSWER}, status_code=503)
    return _addresses(
        [
            {
                "path": entry.path,
                "type": entry.kind,
                "size": entry.size_bytes,
                "url": urls.get(entry.path),
                "mtime": entry.mtime_ns / 1e9 if entry.mtime_ns else None,
                "mode": entry.mode,
                "target": entry.target or None,
            }
            for entry in shown.entries
        ]
    )


def _addresses(files: list[dict]) -> JSONResponse:
    # Whoever has the addresses can read the files.
    return JSONResponse({"files": files}, headers={"Cache-Control": "no-store"})
