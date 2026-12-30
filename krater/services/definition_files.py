"""A project's Apptainer definition files: a team submits one, a reviewer approves its exact text, and jobs run a SIF
that was built from it (docs/compute/definition-files.md).

Reviewing the text gives no compute and no budget, so it can run beside the proposal's own review. Everything that
costs something waits for the usual gates: a build and a job each need an approved project, no funding hold and a
cleared team (`krater.compute.definition_build.start`, `krater.services.compute_jobs.submit_job`)."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import asdict
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import auto_build, definition_build, definition_text
from krater.config import get_settings
from krater.models import ComputeJob, DefinitionBuild, DefinitionFile, Project, ProjectStatus
from krater.models.compute_job import ACTIVE_JOB_STATES
from krater.models.definition_file import (
    BUILD_READY,
    DEFINITION_APPROVED,
    DEFINITION_PENDING,
    DEFINITION_REFUSED,
    DEFINITION_REVOKED,
)
from krater.services import audit, private_keys, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES

#: From when reviewers can see the project (never a draft) until it is over.
SUBMIT_STATUSES = LAUNCHABLE_STATUSES | {ProjectStatus.PENDING_REVIEW, ProjectStatus.CHANGES_REQUESTED}
#: Versions of one project that can wait for review at once.
MAX_PENDING = 3
MAX_NOTE_CHARS = 2000
AUDIT_SUBMITTED = "definition_submitted"
AUDIT_APPROVED = "definition_approved"
AUDIT_REFUSED = "definition_refused"
AUDIT_REVOKED = "definition_revoked"


def enabled() -> bool:
    settings = get_settings()
    return settings.compute_on and settings.compute_definition_files


def _require_enabled() -> None:
    if not enabled():
        raise InvalidState("Definition files are off on this Krater.")


def submit(
    session: Session, actor: Actor, *, project: Project, content: str, note: str = "", now: datetime
) -> DefinitionFile:
    """Store `content` as the project's next version, waiting for review. Only the project's team may. Raises
    `ValidationFailed` for what Krater never builds (`definition_text.check`)."""
    _require_enabled()
    if not (actor.is_member and teams.on_team(project, actor.user.id)):
        raise NotAllowed("Only the project's team can submit a definition file.")
    if project.status not in SUBMIT_STATUSES:
        if project.status is ProjectStatus.DRAFT:
            raise InvalidState("Submit the project's proposal first: reviewers can't see a draft.")
        raise InvalidState(f"A {project.status.value} project can't submit definition files.")
    content, note = definition_text.clean(content), note.strip()
    private_keys.refuse({"content": content, "note": note}, message=private_keys.FOUND_IN_JOB)
    hints = definition_text.check(content)
    if len(note) > MAX_NOTE_CHARS or "\x00" in note:
        raise ValidationFailed({"note": f"Write up to {MAX_NOTE_CHARS:,} characters of plain text."})
    definition_build.lock_project(session, project.id)
    versions = for_project(session, project)
    digest = hashlib.sha256(content.encode()).hexdigest()
    for each in versions:
        if each.content_sha256 == digest and each.state in (DEFINITION_PENDING, DEFINITION_APPROVED):
            raise ValidationFailed({"content": f"This is the same text as version {each.version}, {each.state}."})
    if sum(each.state == DEFINITION_PENDING for each in versions) >= MAX_PENDING:
        raise InvalidState(f"{MAX_PENDING} versions already wait for review.")
    definition = DefinitionFile(
        project_id=project.id,
        version=max((each.version for each in versions), default=0) + 1,
        content=content,
        content_sha256=digest,
        hints=[asdict(hint) for hint in hints],
        note=note or None,
        state=DEFINITION_PENDING,
        submitted_by_id=actor.user.id,
        created_at=now,
    )
    session.add(definition)
    session.flush()
    audit.record(session, actor, AUDIT_SUBMITTED, project=project, payload=_payload(definition))
    return definition


def can_decide(actor: Actor, definition: DefinitionFile) -> bool:
    """A reviewer or an admin who isn't on (or invited to) the project's team and didn't submit the file."""
    return (
        (actor.is_reviewer or actor.is_admin)
        and not teams.has_conflict(definition.project, actor.user.id)
        and actor.user.id != definition.submitted_by_id
    )


def decide(
    session: Session, actor: Actor, *, definition: DefinitionFile, approve: bool, reason: str, now: datetime
) -> None:
    """Approve or refuse a waiting version, with the reason the team sees. Nobody approves a text that Krater's rules of
    today refuse."""
    _require_enabled()
    if not can_decide(actor, definition):
        raise NotAllowed("A reviewer or an admin who isn't on the project's team decides about its definition files.")
    reason = _reason(reason)
    if approve:
        definition_text.require_accepted(definition.content)
    definition_build.lock_project(session, definition.project_id)
    session.refresh(definition, with_for_update=True)
    if definition.state != DEFINITION_PENDING:
        raise InvalidState(f"Version {definition.version} is already {definition.state}.")
    if definition.project.status not in SUBMIT_STATUSES:
        raise InvalidState(f"The project is {definition.project.status.value}.")
    _decided(definition, actor, DEFINITION_APPROVED if approve else DEFINITION_REFUSED, reason, now)
    if approve:
        auto_build.approved(actor, definition, now=now)
    action = AUDIT_APPROVED if approve else AUDIT_REFUSED
    audit.record(session, actor, action, project=definition.project, payload=_payload(definition), reason=reason)


def revoke(session: Session, actor: Actor, *, definition: DefinitionFile, reason: str, now: datetime) -> None:
    """Take an approval back, by any reviewer or admin: stopping something needs no second person. It ends open builds
    and their tickets, and no job starts on the version any more (the scheduler fails queued ones). A job that already
    runs goes on while it keeps its machine: `active_jobs` lists them, for an admin to cancel."""
    if not (actor.is_reviewer or actor.is_admin):
        raise NotAllowed("Only a reviewer or an admin can revoke an approval.")
    reason = _reason(reason)
    definition_build.lock_project(session, definition.project_id)
    session.refresh(definition, with_for_update=True)
    if definition.state != DEFINITION_APPROVED:
        raise InvalidState(f"Version {definition.version} is {definition.state}, not approved.")
    _decided(definition, actor, DEFINITION_REVOKED, reason, now)
    auto_build.unwant(definition)
    open_builds = session.scalars(
        sa.select(DefinitionBuild)
        .where(
            DefinitionBuild.definition_id == definition.id,
            DefinitionBuild.state.in_(definition_build.OPEN_BUILD_STATES),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    for build in open_builds:
        definition_build.fail(
            build, "The definition file's approval was revoked.", builder=definition_build.get_builder(), now=now
        )
    audit.record(session, actor, AUDIT_REVOKED, project=definition.project, payload=_payload(definition), reason=reason)


def _decided(definition: DefinitionFile, actor: Actor, state: str, reason: str, now: datetime) -> None:
    definition.state, definition.reason = state, reason
    definition.decided_by_id, definition.decided_at = actor.user.id, now


def _reason(reason: str) -> str:
    reason = reason.strip()
    if not reason or len(reason) > MAX_NOTE_CHARS or "\x00" in reason:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_NOTE_CHARS:,} characters. The team sees it."})
    private_keys.refuse({"reason": reason})
    return reason


def _payload(definition: DefinitionFile) -> dict:
    return {
        "definition": str(definition.id),
        "version": definition.version,
        "content_sha256": definition.content_sha256,
    }


def for_project(session: Session, project: Project) -> list[DefinitionFile]:
    """The project's versions, newest first."""
    return list(
        session.scalars(
            sa.select(DefinitionFile)
            .where(DefinitionFile.project_id == project.id)
            .order_by(DefinitionFile.version.desc())
        )
    )


def get(session: Session, project: Project, definition_id: uuid.UUID) -> DefinitionFile:
    definition = session.get(DefinitionFile, definition_id)
    if definition is None or definition.project_id != project.id:
        raise NotFound("No such definition file.")
    return definition


def pending_for(session: Session, actor: Actor) -> list[DefinitionFile]:
    """The versions that wait for a decision `actor` may make, oldest first."""
    if not enabled():
        return []
    waiting = session.scalars(
        sa.select(DefinitionFile)
        .join(Project)
        .where(DefinitionFile.state == DEFINITION_PENDING, Project.status.in_(SUBMIT_STATUSES))
        .order_by(DefinitionFile.created_at)
    )
    return [definition for definition in waiting if can_decide(actor, definition)]


def runnable(session: Session, project: Project) -> list[DefinitionFile]:
    """The versions a job can name now, newest first."""
    return [each for each in for_project(session, project) if each.approved and any(b.ready for b in each.builds)]


def build_for_job(session: Session, project: Project, definition_id: uuid.UUID) -> DefinitionBuild:
    """The build a new job on `definition_id` runs: the newest ready one of an approved version of the job's own
    project. Raises `ValidationFailed`, with one answer for an unknown version and another project's. The build stays
    locked until the caller commits the job, so `image_cleanup.release_builds` can't take it in between."""
    definition = session.get(DefinitionFile, definition_id)
    if definition is None or definition.project_id != project.id:
        raise ValidationFailed({"definition": "The project has no such definition file."})
    if not definition.approved:
        raise ValidationFailed(
            {"definition": f"Version {definition.version} isn't approved: it is {definition.state}."}
        )
    build = session.scalars(
        sa.select(DefinitionBuild)
        .where(DefinitionBuild.definition_id == definition.id, DefinitionBuild.state == BUILD_READY)
        .order_by(DefinitionBuild.finished_at.desc(), DefinitionBuild.id.desc())
        .limit(1)
        .with_for_update(read=True, key_share=True)
    ).first()
    if build is None:
        raise ValidationFailed({"definition": f"Version {definition.version} is approved but not built yet."})
    return build


def active_jobs(session: Session, definition: DefinitionFile) -> list[ComputeJob]:
    """The unfinished jobs on any build of `definition`."""
    return list(
        session.scalars(
            sa.select(ComputeJob)
            .join(DefinitionBuild, DefinitionBuild.id == ComputeJob.definition_build_id)
            .where(DefinitionBuild.definition_id == definition.id, ComputeJob.state.in_(ACTIVE_JOB_STATES))
            .order_by(ComputeJob.queued_at)
        )
    )
