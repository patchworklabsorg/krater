"""The scans of job images for Krater's admins, on `/admin/images`, and allowing an image whose vulnerabilities block it
(`krater.compute.image_scan`). Nobody can allow a private key: the image's host would read it."""

from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import image_scan
from krater.models import DefinitionBuild, DefinitionFile, ImageCopy, ImageImport, ImageScan, Project, SifUpload
from krater.models.image_scan import BLOCKED_VULNERABILITY
from krater.services import audit, private_keys, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed

AUDIT_ALLOWED = "image_vulnerabilities_allowed"
#: How many scans a page lists.
PAGE_SIZE = 25


def list_scans(session: Session, actor: Actor, *, page: int = 1) -> tuple[list[tuple[ImageScan, Project, bool]], bool]:
    """Each scan with its project and whether `actor` can allow it, and whether there is a next page: images that
    were blocked when they were last scanned first, then the newest."""
    if not actor.is_admin:
        raise NotAllowed("Only Krater's admins can see image scans.")
    # One more than a page, to know whether there is a next one.
    found = session.execute(
        sa.select(ImageScan, Project)
        .join(Project, Project.id == ImageScan.project_id)
        .order_by(ImageScan.blocked.is_(None), ImageScan.created_at.desc(), ImageScan.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE + 1)
    ).all()
    listed = [(scan, project, _refusal(actor, scan, project) is None) for scan, project in found[:PAGE_SIZE]]
    return listed, len(found) > PAGE_SIZE


def names(session: Session, scans: list[ImageScan]) -> dict[uuid.UUID, str]:
    """What the team calls the image of each scan: its reference, or, in words that no reference can have,
    their own SIF or definition file. A scan whose image Krater no longer has a row for is left out."""
    if not scans:
        return {}
    sha256 = sa.literal("sha256:")
    named = sa.union_all(
        sa.select(ImageImport.project_id, ImageImport.source_digest.label("digest"), ImageImport.source_image),
        sa.select(ImageCopy.project_id, ImageCopy.source_digest, ImageCopy.source_image),
        sa.select(SifUpload.project_id, sha256 + SifUpload.team_sha256, "Uploaded SIF " + SifUpload.name),
        sa.select(
            DefinitionFile.project_id,
            sha256 + DefinitionBuild.team_sha256,
            sa.literal("Definition file version ") + sa.cast(DefinitionFile.version, sa.String),
        ).join(DefinitionFile, DefinitionFile.id == DefinitionBuild.definition_id),
    ).subquery()
    rows = session.execute(
        sa.select(ImageScan.id, sa.func.min(named.c.source_image))
        .join(named, sa.and_(named.c.project_id == ImageScan.project_id, named.c.digest == ImageScan.digest))
        .where(ImageScan.id.in_([scan.id for scan in scans]))
        .group_by(ImageScan.id)
    )
    return {scan_id: name for scan_id, name in rows}


def _refusal(actor: Actor, scan: ImageScan, project: Project) -> str | None:
    if image_scan.why_blocked(scan) != BLOCKED_VULNERABILITY:
        return "Only an image that is blocked for its vulnerabilities can be allowed."
    if teams.has_conflict(project, actor.user.id):
        return "An admin who isn't on the project's team allows its images."
    return None


def allow(
    session: Session, actor: Actor, scan_id: uuid.UUID, *, seen: str, reason: str | None, now: datetime
) -> ImageScan:
    """Let jobs run on an image with the vulnerabilities its scan has now. One that a later scan finds blocks it again.
    `seen` is the `scanned_at` of the scan the admin read. The caller commits."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can allow an image.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed({"reason": "Say why jobs may run on this image."})
    private_keys.refuse({"reason": reason})
    scan = session.get(ImageScan, scan_id)
    if scan is None:
        raise NotFound("No such scan.")
    # The project first, as the scheduler locks them.
    project = session.get(Project, scan.project_id, with_for_update=True)
    session.refresh(scan, with_for_update=True)
    refusal = _refusal(actor, scan, project)
    if refusal is not None:
        raise InvalidState(refusal)
    if scan.scanned_at.isoformat() != seen:
        raise InvalidState("The image was scanned again since you opened the page. Read the new result first.")
    allowed = list(dict.fromkeys(image_scan.vulnerability_key(each) for each in image_scan.fixable(scan)))
    scan.allowed = [*scan.allowed, *allowed]
    scan.allowed_by_id, scan.allowed_at, scan.allowed_reason = actor.user.id, now, reason
    scan.blocked_later_at = None
    image_scan.judge(scan)
    audit.record(
        session,
        actor,
        AUDIT_ALLOWED,
        project=project,
        payload={"scan_id": str(scan.id), "digest": scan.digest, "vulnerabilities": allowed},
        reason=reason,
    )
    return scan
