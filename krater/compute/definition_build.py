"""Building a SIF from an approved definition file, on a machine that is thrown away (docs/compute/definition-files.md).

A definition file's `%post` runs any code its author likes, so Krater never builds one itself: not on its own host, not
on the worker, not on a partner's machine. An admin starts a build (`start`), which makes one *ticket*. With it the
build machine fetches the approved text, uploads one SIF for this build (`begin_upload`, `complete`), and can do
nothing else in Krater. The ticket ends at the upload, after `TICKET_LIFE`, or when an admin cancels the build or the
approval is revoked. Then the worker reads the stored file (`check_next`): Krater's own sha256 and size are what a job
runs, whatever the build machine said about it.

A `DefinitionBuilder` makes the build machine. `ByHand` makes none: an admin does (the docs have the steps). Files that
a failed build left in storage go in the worker's `clean_up`, so no request waits for storage to end a build.
"""

from __future__ import annotations

import hashlib
import logging
import math
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import definition_text, image_room, runner_api, sif
from krater.compute.image_import import PRIVACY_CHECK_KEY, project_prefix
from krater.compute.image_room import NoRoom, Room, TooBig
from krater.models import DefinitionBuild, DefinitionFile, Project
from krater.models.definition_file import (
    BUILD_FAILED,
    BUILD_READY,
    BUILD_UPLOADED,
    BUILD_WAITING,
    BUILT_FOLDER,
    OPEN_BUILD_STATES,
)
from krater.services import audit, clearance, compute_settings, funding_holds, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore, StorageError
from krater.weave import WeaveClient

logger = logging.getLogger(__name__)

#: How long a ticket lives: the build script stops a build after 3 hours, and the machine is made before that.
TICKET_LIFE = timedelta(hours=6)
MAX_SIF_BYTES = 20 * 1024**3
AUDIT_STARTED = "definition_build_started"
AUDIT_CANCELLED = "definition_build_cancelled"
#: How a SIF starts (sylabs/sif `pkg/sif/sif.go`): a 32-byte launch script, the magic with its NUL, a 3-byte version
#: and a 3-byte architecture, where "02" is amd64.
_MAGIC, _MAGIC_AT, _ARCH_AT = b"SIF_MAGIC\x00", 32, 45
_AMD64 = b"02\x00"
_HEADER_BYTES = 48


@dataclass(frozen=True)
class BuildRequest:
    """What a builder needs to make the machine for one build."""

    build_id: uuid.UUID
    ticket: str
    expires_at: datetime

    def __repr__(self) -> str:
        return f"BuildRequest(build_id={self.build_id}, expires_at={self.expires_at.isoformat()})"  # never the ticket


class DefinitionBuilder(Protocol):
    """Makes the machine that builds. It must be amd64 and used for one build only, with no credential, no cloud role
    and no way to a private address, and it must end by itself at `expires_at`."""

    def start(self, request: BuildRequest) -> str | None:
        """Make the machine. Returns the builder's name for it, for `stop`."""
        ...

    def stop(self, ref: str) -> None:
        """Destroy the machine `ref`. Safe to call on one that's gone."""
        ...


class ByHand:
    """No machine: the admin who started the build makes one and pastes the ticket there."""

    def start(self, request: BuildRequest) -> str | None:
        return None

    def stop(self, ref: str) -> None:
        return None


def get_builder() -> DefinitionBuilder:
    return ByHand()


def folder(project_id: uuid.UUID) -> str:
    """Where a project's built files are. It doesn't name the project, since a machine's host sees it
    (`image_import.project_prefix`)."""
    return f"{project_prefix(project_id)}{BUILT_FOLDER}"


def key_for(build: DefinitionBuild) -> str:
    """Its own key per build, so a rebuild never replaces a file that a job runs."""
    return f"{folder(build.definition.project_id)}{build.id}.sif"


def lock_project(session: Session, project_id: uuid.UUID) -> None:
    """Every change to a definition file or its builds takes the project's row lock first, as uploads do, then the
    file's, then the build's. The scheduler locks its job before all of these. Nothing here or in
    `krater.services.definition_files` locks a job, so none waits for another in a circle."""
    session.execute(sa.select(Project.id).where(Project.id == project_id).with_for_update())


def can_start(actor: Actor, definition: DefinitionFile) -> bool:
    """An admin who isn't on (or invited to) the project's team and didn't submit the file: whoever holds a ticket can
    upload any SIF as the approved version, so it is the same rule as for the approval."""
    return (
        actor.is_admin
        and not teams.has_conflict(definition.project, actor.user.id)
        and actor.user.id != definition.submitted_by_id
    )


def start(
    session: Session,
    actor: Actor,
    *,
    definition: DefinitionFile,
    weave_client: WeaveClient,
    store: ObjectStore,
    files: ObjectStore,
    room: Room,
    builder: DefinitionBuilder,
    now: datetime,
) -> tuple[DefinitionBuild, str]:
    """Open a build of the approved `definition`, by an admin. Returns it and its ticket, which Krater shows once and
    keeps only as a hash. Needs what a job needs: an approved project with no funding hold, and a cleared team. `store`
    is the one for job images (`krater.storage.get_job_image_store`), `room` says what it has free, and `files` has the
    project's other files, for its quota."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can start a build.")
    if not can_start(actor, definition):
        raise NotAllowed("An admin who isn't on the project's team starts its builds.")
    definition_text.require_accepted(definition.content)
    # Weave and storage first: no row is locked while Krater waits for them.
    funding_holds.require_not_held(definition.project)
    clearance.require_team_cleared(session, weave_client, definition.project)
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise InvalidState("The bucket for images answers without a login, so Krater won't put an image in it.")
    try:
        # The size isn't known yet, but a full storage is, hours before the upload.
        image_room.require(session, room, 0, lock=False)
    except NoRoom as exc:
        raise InvalidState(str(exc)) from None
    lock_project(session, definition.project_id)
    session.refresh(definition, with_for_update=True)
    session.refresh(definition.project)
    if not definition.approved:
        raise InvalidState(f"Version {definition.version} is {definition.state}: only an approved one can be built.")
    if definition.project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {definition.project.status.value} project can't have a build.")
    funding_holds.require_not_held(definition.project)
    session.refresh(definition, ["builds"])
    if any(build.open for build in definition.builds):
        raise InvalidState("This version already has an open build. Cancel it first.")
    # As for the room: `begin_upload` knows the size, but that is hours later.
    quota = _quota_bytes(session, definition.project)
    used = runner_api.stored_total(session, files, definition.project_id, now=now)
    if used >= quota:
        raise InvalidState(
            f"The project uses all of its storage quota of {quota // 1024**3} GB, so a new build would have no space. "
            "Delete files of the project first, or raise its quota."
        )
    ticket = secrets.token_urlsafe(32)
    build = DefinitionBuild(
        definition=definition,
        state=BUILD_WAITING,
        ticket_hash=_hash(ticket),
        expires_at=now + TICKET_LIFE,
        started_by_id=actor.user.id,
        created_at=now,
    )
    session.add(build)
    session.flush()
    audit.record(session, actor, AUDIT_STARTED, project=definition.project, payload=_payload(build))
    build.builder_ref = builder.start(BuildRequest(build.id, ticket, build.expires_at))
    session.flush()
    return build, ticket


def _quota_bytes(session: Session, project: Project) -> int:
    return compute_settings.effective_policy(session, project).storage_quota_gb * 1024**3


def cancel(
    session: Session, actor: Actor, *, build: DefinitionBuild, builder: DefinitionBuilder, now: datetime
) -> None:
    """End an open build, by an admin. Its ticket stops working at once."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can cancel a build.")
    lock_project(session, build.definition.project_id)
    session.refresh(build, with_for_update=True)
    if not build.open:
        raise InvalidState(f"The build is already {build.state}.")
    fail(build, "An admin cancelled the build.", builder=builder, now=now)
    audit.record(session, actor, AUDIT_CANCELLED, project=build.definition.project, payload=_payload(build))


def fail(build: DefinitionBuild, reason: str, *, builder: DefinitionBuilder, now: datetime) -> None:
    """End `build` and its ticket. The caller holds its row lock."""
    build.state, build.error, build.finished_at, build.ticket_hash = BUILD_FAILED, reason, now, None
    if build.builder_ref is not None:
        builder.stop(build.builder_ref)


def _payload(build: DefinitionBuild) -> dict:
    return {
        "build": str(build.id),
        "definition": str(build.definition_id),
        "version": build.definition.version,
        "content_sha256": build.definition.content_sha256,
    }


def _hash(ticket: str) -> str:
    return hashlib.sha256(ticket.encode()).hexdigest()


# -- The build machine's side --------------------------------------------------------------------------------------


def authenticate(session: Session, ticket: str, *, now: datetime) -> DefinitionBuild:
    """The build `ticket` opens, under its and its project's row lock. Raises `NotAllowed`, with one answer for
    every reason."""
    refused = NotAllowed("This build ticket doesn't work: it is unknown, used or ended.")
    if not ticket or len(ticket) > 200:
        raise refused
    found = sa.select(DefinitionBuild).where(DefinitionBuild.ticket_hash == _hash(ticket))
    project_id = session.scalar(found.join(DefinitionFile).with_only_columns(DefinitionFile.project_id))
    if project_id is None:
        raise refused
    lock_project(session, project_id)
    build = session.scalar(found.with_for_update().execution_options(populate_existing=True))
    if build is None or build.state != BUILD_WAITING or build.expires_at <= now or not build.definition.approved:
        raise refused
    if build.definition.project.status not in LAUNCHABLE_STATUSES or build.definition.project.funding_hold is not None:
        raise refused
    return build


def begin_upload(
    session: Session,
    store: ObjectStore,
    build: DefinitionBuild,
    size: object,
    *,
    files: ObjectStore,
    room: Room,
    now: datetime,
) -> list[str]:
    """The URL of each part of one upload of `size` bytes to `store`, valid until the ticket ends. Calling it again (a
    connection that broke) ends the earlier upload. A file that is too big, or fits neither the project's quota (with
    its other `files`) nor the storage's `room` for images, gets none. The caller commits at once: until then no other
    image can ask for room (`image_room.require`).

    Always in parts, also for a small file: a part's URL stops working when the upload is completed, so nobody can
    swap the file after Krater read it. A plain `PUT` URL would still work."""
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_SIF_BYTES:
        raise ValidationFailed({"size": f"A SIF can be up to {MAX_SIF_BYTES // 1024**3} GB."})
    project = build.definition.project
    quota = _quota_bytes(session, project)
    # Under the project's row lock, so two uploads can't use the same space. Without this build's own earlier try.
    own = build.upload_bytes or 0
    used = runner_api.stored_total(session, files, project.id, now=now) - own
    if used + size > quota:
        images = sum(sif.built(session, project.id)) - own
        raise ValidationFailed(
            {
                "size": f"The project's storage quota of {quota // 1024**3} GB doesn't have {size:,} bytes free. "
                f"{used:,} bytes are used, {images:,} of them by images built from definition files."
            }
        )
    key = key_for(build)
    # Every call to the storage comes before `image_room`'s lock, which all projects share.
    if build.upload_id is not None:
        store.abort_multipart_upload(key, upload_id=build.upload_id)
    upload_id = store.create_multipart_upload(key)
    try:
        image_room.require(session, room, size, besides=build)
    except (NoRoom, TooBig, StorageError) as exc:
        store.abort_multipart_upload(key, upload_id=upload_id)
        if isinstance(exc, StorageError):
            raise
        raise ValidationFailed({"size": str(exc)}) from None
    build.upload_id, build.upload_bytes = upload_id, size
    session.flush()
    part = runner_api.PART_BYTES
    return [
        store.presign_upload_part(
            key,
            upload_id=build.upload_id,
            part_number=number,
            content_length=min(part, size - (number - 1) * part),
            expires=max(1, int((build.expires_at - now).total_seconds())),
        )
        for number in range(1, math.ceil(size / part) + 1)
    ]


def complete(session: Session, store: ObjectStore, build: DefinitionBuild, etags: object) -> None:
    """The build machine uploaded every part. The ticket ends here, and the worker checks the file."""
    if build.upload_id is None or build.upload_bytes is None:
        raise ValidationFailed({"etags": "Start an upload first."})
    parts = math.ceil(build.upload_bytes / runner_api.PART_BYTES)
    if not isinstance(etags, list) or len(etags) != parts:
        raise ValidationFailed({"etags": f"Send the ETag of each of the {parts} parts, in order."})
    runner_api.finish_upload(store, key_for(build), build.upload_id, etags)
    # The hash stays, for `is_completed`. `authenticate` opens only a waiting build.
    build.state, build.upload_id = BUILD_UPLOADED, None
    session.flush()


def is_completed(session: Session, ticket: str) -> bool:
    """Whether `ticket` was for a build whose file Krater has: the build machine sends `complete` again when it didn't
    get the answer."""
    state = session.scalar(sa.select(DefinitionBuild.state).where(DefinitionBuild.ticket_hash == _hash(ticket)))
    return state in (BUILD_UPLOADED, BUILD_READY)


# -- The worker's side ---------------------------------------------------------------------------------------------


def end_expired(session: Session, builder: DefinitionBuilder, *, now: datetime) -> int:
    """Fail the builds whose ticket ended before a file came. The caller commits."""
    builds = session.scalars(
        sa.select(DefinitionBuild)
        .where(DefinitionBuild.state == BUILD_WAITING, DefinitionBuild.expires_at <= now)
        .with_for_update(skip_locked=True)
    ).all()
    for build in builds:
        fail(build, "The ticket ended before the SIF was uploaded.", builder=builder, now=now)
    return len(builds)


def clean_up(session: Session, store: ObjectStore) -> int:
    """Delete what failed builds left in storage. Returns how many it couldn't: each is on its own, so one that storage
    refuses doesn't keep the others, and is tried again at the next run. Commits."""
    left = sa.select(DefinitionBuild).where(
        DefinitionBuild.state == BUILD_FAILED, DefinitionBuild.upload_bytes.is_not(None)
    )
    ids = [build.id for build in session.scalars(left.order_by(DefinitionBuild.created_at))]
    session.commit()
    refused = 0
    for build_id in ids:
        build = session.scalar(
            left.where(DefinitionBuild.id == build_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if build is None:
            continue
        key = key_for(build)
        try:
            if build.upload_id is not None:
                store.abort_multipart_upload(key, upload_id=build.upload_id)
            store.delete(key)
        except StorageError:
            session.rollback()
            refused += 1
            logger.warning("krater.definition_build: storage didn't delete what build %s left", build_id)
            continue
        build.upload_id = build.upload_bytes = None
        session.commit()
    return refused


def check_next(
    session: Session, store: ObjectStore, builder: DefinitionBuilder, *, clock: Callable[[], datetime]
) -> DefinitionBuild | None:
    """Read one uploaded file, if any, and make its build ready or failed: the oldest that storage gives. One it doesn't
    give stays for the next run, and the others don't wait for it; with none left, raises its `StorageError`. No lock is
    held while it reads up to 20 GB, so a build that was cancelled in the meantime stays cancelled. Commits."""
    waiting = session.scalars(
        sa.select(DefinitionBuild)
        .where(DefinitionBuild.state == BUILD_UPLOADED)
        .order_by(DefinitionBuild.created_at)
        .execution_options(populate_existing=True)
    ).all()
    files = [(build, key_for(build), build.upload_bytes) for build in waiting]
    session.commit()
    unread: StorageError | None = None
    for build, key, expected in files:
        try:
            problem, digest, size = _read(store, key, expected)
        except StorageError as exc:
            logger.warning("krater.definition_build: storage didn't give the file of build %s", build.id)
            unread = exc
            continue
        session.refresh(build, with_for_update=True)
        if build.state != BUILD_UPLOADED:
            session.rollback()
            return None
        if problem is not None:
            fail(build, problem, builder=builder, now=clock())
        else:
            build.state, build.finished_at = BUILD_READY, clock()
            build.sif_key, build.sif_sha256, build.sif_bytes, build.upload_bytes = key, digest, size, None
            if build.builder_ref is not None:
                builder.stop(build.builder_ref)
        session.commit()
        logger.info("krater.definition_build: build %s is %s", build.id, build.state)
        return build
    if unread is not None:
        raise unread
    return None


def _read(store: ObjectStore, key: str, expected: int | None) -> tuple[str | None, str, int]:
    """(what's wrong with the stored file, its sha256, its size), all from the stored bytes."""
    if store.head(key) is None:
        return "The uploaded file isn't in storage.", "", 0
    header, digest, size = b"", hashlib.sha256(), 0
    for chunk in store.iter_bytes(key):
        if len(header) < _HEADER_BYTES:
            header += chunk[: _HEADER_BYTES - len(header)]
        digest.update(chunk)
        size += len(chunk)
    problem = None
    if size != expected:
        problem = "The stored file has another size than the build machine said."
    elif header[_MAGIC_AT : _MAGIC_AT + len(_MAGIC)] != _MAGIC:
        problem = "The uploaded file isn't a SIF."
    elif header[_ARCH_AT : _ARCH_AT + len(_AMD64)] != _AMD64:
        problem = "The SIF isn't for amd64, which Krater's machines are."
    return problem, digest.hexdigest(), size


__all__ = [
    "OPEN_BUILD_STATES",
    "BuildRequest",
    "ByHand",
    "DefinitionBuilder",
    "authenticate",
    "begin_upload",
    "can_start",
    "cancel",
    "check_next",
    "clean_up",
    "complete",
    "end_expired",
    "fail",
    "get_builder",
    "is_completed",
    "key_for",
    "lock_project",
    "start",
]
