"""The staff-only archive of completed projects' results: `/admin/archives` (every archive, and the projects whose team
should be reminded to mark its final run) and `/admin/archives/{id}` (its files). Admins only; opening a file, deciding
on one over the cap and removing one each write an `AuditEvent` (`krater.services.result_archive`)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.db import get_session
from krater.services import result_archive
from krater.services.actor import Actor
from krater.services.errors import InvalidState, ValidationFailed
from krater.storage import ObjectStore, StorageError, get_compute_store
from krater.web.csrf import verify_csrf_token
from krater.web.deps import require_admin
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter()

Db = Annotated[Session, Depends(get_session)]
Admin = Annotated[Actor, Depends(require_admin)]
Store = Annotated[ObjectStore, Depends(get_compute_store)]


@router.get("/admin/archives")
def archives_page(request: Request, db_session: Db, actor: Admin):
    return templates.TemplateResponse(
        request,
        "admin/archives.html",
        {
            "archives": result_archive.list_archives(db_session, actor),
            "remind": result_archive.projects_to_remind(db_session),
            "enabled": result_archive.enabled(),
            "max_gb": get_settings().result_archive_max_gb,
        },
    )


@router.get("/admin/archives/{archive_id}")
def archive_page(request: Request, archive_id: uuid.UUID, db_session: Db, actor: Admin):
    archive = result_archive.get_archive(db_session, actor, archive_id)
    return templates.TemplateResponse(
        request,
        "admin/archive.html",
        {
            "archive": archive,
            "project": archive.project,
            "files": result_archive.list_files(db_session, actor, archive),
            "max_gb": get_settings().result_archive_max_gb,
        },
    )


# A POST: it writes an audit event, and a link preview or a prefetch must not.
@router.post("/admin/archives/{archive_id}/files/{file_id}", dependencies=[Depends(verify_csrf_token)])
def download(archive_id: uuid.UUID, file_id: uuid.UUID, db_session: Db, actor: Admin, store: Store):
    archive = result_archive.get_archive(db_session, actor, archive_id)
    url = result_archive.download_url(db_session, store, actor, archive=archive, file_id=file_id)
    db_session.commit()
    return RedirectResponse(url, status_code=303)


def _change(request: Request, db_session: Session, archive_id: uuid.UUID, change, done: str) -> RedirectResponse:
    try:
        change()
    except (InvalidState, ValidationFailed, StorageError) as exc:
        db_session.rollback()
        storage = "Storage didn't answer. Try again in a minute."
        flash(request, storage if isinstance(exc, StorageError) else exc.message, "error")
    else:
        db_session.commit()
        flash(request, done, "success")
    return RedirectResponse(f"/admin/archives/{archive_id}", status_code=303)


@router.post("/admin/archives/{archive_id}/decide", dependencies=[Depends(verify_csrf_token)])
def decide(
    request: Request,
    archive_id: uuid.UUID,
    db_session: Db,
    actor: Admin,
    keep: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
):
    archive = result_archive.get_archive(db_session, actor, archive_id)

    def change() -> None:
        if keep not in ("all", "final"):
            raise ValidationFailed({"keep": "Choose what to keep."})
        result_archive.decide(db_session, actor, archive=archive, final_only=keep == "final", reason=reason)

    return _change(request, db_session, archive_id, change, "Saved. The worker moves the files within the hour.")


@router.post("/admin/archives/{archive_id}/remove", dependencies=[Depends(verify_csrf_token)])
def remove(
    request: Request,
    archive_id: uuid.UUID,
    db_session: Db,
    actor: Admin,
    store: Store,
    reason: Annotated[str, Form()] = "",
):
    archive = result_archive.get_archive(db_session, actor, archive_id)

    def change() -> None:
        result_archive.remove(db_session, store, actor, archive=archive, reason=reason, now=datetime.now(UTC))

    return _change(request, db_session, archive_id, change, "Removed.")
