"""Image imports for Krater's admins, on `/admin/images`: each SIF that Krater built, or tried to build, from a job's
image (`krater.compute.image_import`), and trying a failed one again. Members see only that a build failed: the reason
can name hosts and images."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import image_import
from krater.config import get_settings
from krater.models import ComputeJob, ComputeJobState, ImageImport, Project
from krater.models.compute_job import one_row_each
from krater.models.image_import import FILES_DELETED, IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY, IMPORT_STATES
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound
from krater.services.launch_rules import LAUNCHABLE_STATUSES

AUDIT_RETRIED = "image_import_retried"
#: The most imports the page lists.
SHOWN = 200
#: What the page shows for an import that is "failed" only because its finished project's files were deleted.
IMPORT_DELETED = "deleted"
_STATE = sa.case(
    (sa.and_(ImageImport.state == IMPORT_FAILED, ImageImport.error == FILES_DELETED), IMPORT_DELETED),
    else_=ImageImport.state,
)


@dataclass(frozen=True)
class ImportRow:
    row: ImageImport
    #: The row's state, or `IMPORT_DELETED`.
    state: str
    project: Project
    #: The queued jobs that can't start until this import is ready.
    waiting: list[ComputeJob]
    #: Why it can't be tried again, or `None` if it can.
    refusal: str | None


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only Krater's admins can see image imports.")


def counts(session: Session, actor: Actor) -> dict[str, int]:
    """How many imports there are in each state."""
    _require_admin(actor)
    state = _STATE.label("shown_state")
    found = dict(session.execute(sa.select(state, sa.func.count()).group_by(state)).all())
    return {each: found.get(each, 0) for each in (*IMPORT_STATES, IMPORT_DELETED)}


def list_imports(session: Session, actor: Actor, *, state: str | None = None, limit: int = SHOWN) -> list[ImportRow]:
    """The imports, or those in `state`: failed ones first, then those being built, the ready ones and the
    deleted ones, each newest first."""
    _require_admin(actor)
    order = sa.case({IMPORT_FAILED: 0, IMPORT_PENDING: 1, IMPORT_READY: 2}, value=_STATE, else_=3)
    stmt = sa.select(ImageImport, _STATE, Project).join(Project, Project.id == ImageImport.project_id)
    if state is not None:
        stmt = stmt.where(state == _STATE)
    found = session.execute(stmt.order_by(order, ImageImport.created_at.desc(), ImageImport.id).limit(limit)).all()
    waiting: dict[uuid.UUID, list[ComputeJob]] = {}
    unready = [row.id for row, _, _ in found if not row.ready]
    if unready:
        for job in session.scalars(
            sa.select(ComputeJob)
            .where(ComputeJob.image_import_id.in_(unready), ComputeJob.state == ComputeJobState.QUEUED, one_row_each())
            .order_by(ComputeJob.queued_at)
        ):
            waiting.setdefault(job.image_import_id, []).append(job)
    return [
        ImportRow(
            row=row,
            state=shown,
            project=project,
            waiting=waiting.get(row.id, []),
            refusal=_refusal(row, project),
        )
        for row, shown, project in found
    ]


def _refusal(row: ImageImport, project: Project) -> str | None:
    """Why `row` can't be tried again, or `None`."""
    if row.state != IMPORT_FAILED:
        return "This import didn't fail, or it is already being tried again."
    if project.status not in LAUNCHABLE_STATUSES:
        return "This project can't run jobs, so nothing needs its image."
    if not get_settings().compute_image_imports:
        return "Image imports are turned off, so nothing would build it."
    return None


def retry(session: Session, actor: Actor, import_id: uuid.UUID, *, now: datetime) -> ImageImport:
    """Have the worker try a failed import again, with all its tries. The row lock makes a second click find it pending,
    so it is reset, and recorded, once. The caller commits."""
    _require_admin(actor)
    row = session.get(ImageImport, import_id, with_for_update=True, populate_existing=True)
    if row is None:
        raise NotFound("No such import.")
    project = session.get(Project, row.project_id)
    refusal = _refusal(row, project)
    if refusal is not None:
        raise InvalidState(refusal)
    # Not the image or the error: more people read the audit log than this page.
    audit.record(
        session,
        actor,
        AUDIT_RETRIED,
        project=project,
        payload={"import_id": str(row.id), "digest": row.source_digest, "tries": row.attempts},
    )
    image_import.request(session, row.project_id, row.source_image, row.source_digest, now=now)
    # The jobs that failed with it have ended, and the worker leaves out what no job waits for.
    row.retried_at = now
    return row
