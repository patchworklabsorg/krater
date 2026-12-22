"""Admin review of the container images members run: `/admin/images` (every image named by a job, with the digests
Krater rented machines with), the SIFs Krater built from them (`krater.services.image_imports`), and inspecting one
(`krater.registry.inspect`: its config and build history, kept as an `ImageInspection`). Admins only. Inspecting asks
the image's registry, so it is a POST, checked in Weave."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from krater.compute import image_scan
from krater.config import get_settings
from krater.db import get_session
from krater.models import ComputeInstance, ComputeJob, ImageInspection, Project, User
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import ImageDetails, Registry, RegistryError, get_registry, parse_reference
from krater.services import image_imports, image_scans, people
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotFound, ValidationFailed
from krater.weave import WeaveClient, get_weave_client
from krater.web.csrf import verify_csrf_token
from krater.web.deps import fresh_actor, require_admin
from krater.web.flash import flash
from krater.web.templates import templates

router = APIRouter()

#: The imports' filter, failed ones first as in the list.
IMPORT_FILTERS = {
    IMPORT_FAILED: "Failed",
    IMPORT_PENDING: "Being built",
    IMPORT_READY: "Ready",
    image_imports.IMPORT_DELETED: "Deleted",
}


def _pinned(image: str, digest: str) -> str | None:
    try:
        return parse_reference(image).pinned(digest)
    except (RegistryError, ValueError):
        return None


def _latest_inspections(db_session: Session, digests: set[str]) -> dict[str, ImageInspection]:
    if not digests:
        return {}
    rows = db_session.scalars(
        sa.select(ImageInspection)
        .where(ImageInspection.digest.in_(digests))
        .order_by(ImageInspection.created_at.desc())
    )
    latest: dict[str, ImageInspection] = {}
    for row in rows:
        latest.setdefault(row.digest, row)
    return latest


@router.get("/admin/images")
def images_page(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    state: str = "",
    scans: int = 1,
):
    chosen = state if state in IMPORT_FILTERS else None
    scans_page, scans_on = min(max(scans, 1), 10**6), get_settings().compute_image_scans
    listed, more_scans = image_scans.list_scans(db_session, actor, page=scans_page) if scans_on else ([], False)
    images = db_session.execute(
        sa.select(
            ComputeJob.image,
            sa.func.count(ComputeJob.id),
            sa.func.count(sa.distinct(ComputeJob.project_id)),
            sa.func.max(ComputeJob.queued_at),
        )
        # A job on a team's own SIF has no image to look up: its `image` is only that file's name.
        .where(ComputeJob.definition_build_id.is_(None), ComputeJob.sif_upload_id.is_(None))
        .group_by(ComputeJob.image)
        .order_by(sa.func.max(ComputeJob.queued_at).desc())
    ).all()
    digest_rows = db_session.execute(
        sa.select(
            ComputeJob.image,
            ComputeInstance.image_digest,
            sa.func.count(ComputeInstance.id),
            sa.func.bool_or(ComputeInstance.image_pinned),
            sa.func.max(ComputeInstance.created_at),
        )
        .join(ComputeJob, ComputeInstance.job_id == ComputeJob.id)
        .where(ComputeInstance.image_digest.is_not(None))
        .group_by(ComputeJob.image, ComputeInstance.image_digest)
        .order_by(sa.func.max(ComputeInstance.created_at).desc())
    ).all()
    latest = _latest_inspections(db_session, {row[1] for row in digest_rows})
    digests: dict[str, list[dict]] = {}
    for image, digest, machines, pinned, last in digest_rows:
        digests.setdefault(image, []).append(
            {
                "digest": digest,
                "machines": machines,
                "pinned": pinned,
                "last": last,
                "reference": _pinned(image, digest),
                "inspection": latest.get(digest),
            }
        )
    return templates.TemplateResponse(
        request,
        "admin/images.html",
        {
            "images": [
                {"image": image, "jobs": jobs, "projects": projects, "last": last, "digests": digests.get(image, [])}
                for image, jobs, projects, last in images
            ],
            "imports": image_imports.list_imports(db_session, actor, state=chosen),
            "import_counts": image_imports.counts(db_session, actor),
            "import_filters": IMPORT_FILTERS,
            "import_state": chosen,
            "imports_on": get_settings().compute_image_imports,
            "scans_on": scans_on,
            "scans": [(scan, project, can, image_scan.for_page(scan)) for scan, project, can in listed],
            "scan_names": image_scans.names(db_session, [scan for scan, _, _ in listed]),
            "scans_page": scans_page,
            "more_scans": more_scans,
        },
    )


@router.post("/admin/images/inspect", dependencies=[Depends(verify_csrf_token)])
def inspect_image(
    request: Request,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    registry: Annotated[Registry, Depends(get_registry)],
    image: Annotated[str, Form()] = "",
):
    if not actor.is_admin:
        raise NotFound("Not found.")
    image = image.strip()
    try:
        details = registry.inspect(image)
    except RegistryError as exc:
        flash(request, f"Couldn't inspect {image}: {exc}", "error")
        return RedirectResponse("/admin/images", status_code=303)
    row = ImageInspection(image=image, digest=details.digest, inspected_by_id=actor.user.id, details=details.to_json())
    db_session.add(row)
    db_session.commit()
    return RedirectResponse(f"/admin/images/inspections/{row.id}", status_code=303)


@router.post("/admin/images/imports/{import_id}/retry", dependencies=[Depends(verify_csrf_token)])
def retry_import(
    request: Request,
    import_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
):
    try:
        image_imports.retry(db_session, actor, import_id, now=datetime.now(UTC))
    except InvalidState as exc:
        db_session.rollback()
        flash(request, exc.message, "error")
    else:
        db_session.commit()
        flash(request, "Krater will try this import again within a few minutes.", "success")
    return RedirectResponse("/admin/images#imports", status_code=303)


@router.post("/admin/images/scans/{scan_id}/allow", dependencies=[Depends(verify_csrf_token)])
def allow_scan(
    request: Request,
    scan_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(fresh_actor)],
    seen: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
    scans: int = 1,
):
    if not actor.is_admin or not get_settings().compute_image_scans:
        raise NotFound("Not found.")
    try:
        image_scans.allow(db_session, actor, scan_id, seen=seen, reason=reason, now=datetime.now(UTC))
    except (InvalidState, ValidationFailed) as exc:
        db_session.rollback()
        errors = exc.errors if isinstance(exc, ValidationFailed) else {}
        flash(request, errors.get("reason", exc.message), "error")
    else:
        db_session.commit()
        flash(request, "Jobs may run on this image. The team can submit a job that failed again.", "success")
    return RedirectResponse(f"/admin/images?scans={scans}#scan-{scan_id}", status_code=303)


@router.get("/admin/images/inspections/{inspection_id}")
def inspection_page(
    request: Request,
    inspection_id: uuid.UUID,
    db_session: Annotated[Session, Depends(get_session)],
    actor: Annotated[Actor, Depends(require_admin)],
    weave_client: Annotated[WeaveClient, Depends(get_weave_client)],
):
    row = db_session.get(ImageInspection, inspection_id)
    if row is None:
        raise NotFound(f"No inspection {inspection_id}.")
    details = ImageDetails.from_json(row.details)
    digests = {details.digest} | ({details.platform_digest} if details.platform_digest else set())
    ran = db_session.execute(
        sa.select(ComputeJob, Project, sa.func.count(ComputeInstance.id), sa.func.bool_or(ComputeInstance.image_pinned))
        .join(ComputeInstance, ComputeInstance.job_id == ComputeJob.id)
        .join(Project, Project.id == ComputeJob.project_id)
        .where(ComputeInstance.image_digest.in_(digests))
        .group_by(ComputeJob.id, Project.id)
        .order_by(sa.func.max(ComputeInstance.created_at).desc())
        .limit(100)
    ).all()
    inspector = db_session.get(User, row.inspected_by_id)
    return templates.TemplateResponse(
        request,
        "admin/image_inspection.html",
        {
            "row": row,
            "details": details,
            "ran": [
                {"job": job, "project": project, "machines": machines, "pinned": pinned}
                for job, project, machines, pinned in ran
            ],
            "inspector": people.names(weave_client, [inspector])[inspector.id] if inspector else "",
        },
    )
