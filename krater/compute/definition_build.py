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

from krater.compute import runner_api
from krater.compute.image_import import IMAGES_PREFIX, PRIVACY_CHECK_KEY
from krater.models import DefinitionBuild, DefinitionFile, ImageImport
from krater.models.definition_file import BUILD_FAILED, BUILD_READY, BUILD_UPLOADED, BUILD_WAITING, OPEN_BUILD_STATES
from krater.services import audit, clearance, compute_settings, funding_holds
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore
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


def key_for(build: DefinitionBuild) -> str:
    """Its own key per build, so a rebuild never replaces a file that a job runs."""
    return f"{IMAGES_PREFIX}{build.definition.project_id}/definitions/{build.id}.sif"


def start(
    session: Session,
    actor: Actor,
    *,
    definition: DefinitionFile,
    weave_client: WeaveClient,
    store: ObjectStore,
    builder: DefinitionBuilder,
    now: datetime,
) -> tuple[DefinitionBuild, str]:
    """Open a build of the approved `definition`, by an admin. Returns it and its ticket, which Krater shows once and
    keeps only as a hash. Needs what a job needs: an approved project with no funding hold, and a cleared team."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can start a build.")
    session.refresh(definition, with_for_update=True)
    if not definition.approved:
        raise InvalidState(f"Version {definition.version} is {definition.state}: only an approved one can be built.")
    if definition.project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {definition.project.status.value} project can't have a build.")
    if any(build.open for build in definition.builds):
        raise InvalidState("This version already has an open build. Cancel it first.")
    funding_holds.require_not_held(definition.project)
    clearance.require_team_cleared(session, weave_client, definition.project)
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise InvalidState("The compute bucket answers without a login, so Krater won't put an image in it.")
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


def cancel(
    session: Session, actor: Actor, *, build: DefinitionBuild, builder: DefinitionBuilder, now: datetime
) -> None:
    """End an open build, by an admin. Its ticket stops working at once."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can cancel a build.")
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
    """The build `ticket` opens, under its row lock. Raises `NotAllowed`, with one answer for every reason."""
    refused = NotAllowed("This build ticket doesn't work: it is unknown, used or ended.")
    if not ticket or len(ticket) > 200:
        raise refused
    build = session.scalar(
        sa.select(DefinitionBuild).where(DefinitionBuild.ticket_hash == _hash(ticket)).with_for_update()
    )
    if build is None or build.state != BUILD_WAITING or build.expires_at <= now or not build.definition.approved:
        raise refused
    if build.definition.project.status not in LAUNCHABLE_STATUSES or build.definition.project.funding_hold is not None:
        raise refused
    return build


def begin_upload(
    session: Session, store: ObjectStore, build: DefinitionBuild, size: object, *, now: datetime
) -> list[str]:
    """The URL of each part of one upload of `size` bytes, valid until the ticket ends. Calling it again (a connection
    that broke) ends the earlier upload. A file that is too big, or doesn't fit the project's storage, changes nothing.

    Always in parts, also for a small file: a part's URL stops working when the upload is completed, so nobody can
    swap the file after Krater read it. A plain `PUT` URL would still work."""
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_SIF_BYTES:
        raise ValidationFailed({"size": f"A SIF can be up to {MAX_SIF_BYTES // 1024**3} GB."})
    project = build.definition.project
    quota = compute_settings.effective_policy(session, project).storage_quota_gb * 1024**3
    # `stored_total` first: it takes the project's row lock, which also keeps two uploads from using the same space.
    used = runner_api.stored_total(session, store, project.id, now=now) + sif_bytes(session, project.id, besides=build)
    if used + size > quota:
        raise ValidationFailed(
            {"size": f"The project's storage quota of {quota // 1024**3} GB doesn't have {size:,} bytes free."}
        )
    key = key_for(build)
    if build.upload_id is not None:
        store.abort_multipart_upload(key, upload_id=build.upload_id)
    build.upload_id, build.upload_bytes = store.create_multipart_upload(key), size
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


def sif_bytes(session: Session, project_id: uuid.UUID, *, besides: DefinitionBuild | None = None) -> int:
    """What the project's SIFs take in storage, with uploads that are still coming. They aren't under `projects/`, so
    the listing of its files doesn't have them."""
    size = sa.func.coalesce(DefinitionBuild.sif_bytes, DefinitionBuild.upload_bytes)
    builds = sa.select(sa.func.coalesce(sa.func.sum(size), 0)).join(DefinitionFile)
    builds = builds.where(DefinitionFile.project_id == project_id)
    if besides is not None:
        builds = builds.where(DefinitionBuild.id != besides.id)
    imports = sa.select(sa.func.coalesce(sa.func.sum(ImageImport.sif_bytes), 0)).where(
        ImageImport.project_id == project_id
    )
    return int(session.scalar(builds)) + int(session.scalar(imports))


def complete(session: Session, store: ObjectStore, build: DefinitionBuild, etags: object) -> None:
    """The build machine uploaded every part. The ticket ends here, and the worker checks the file."""
    if build.upload_id is None or build.upload_bytes is None:
        raise ValidationFailed({"etags": "Start an upload first."})
    parts = math.ceil(build.upload_bytes / runner_api.PART_BYTES)
    if not isinstance(etags, list) or len(etags) != parts:
        raise ValidationFailed({"etags": f"Send the ETag of each of the {parts} parts, in order."})
    runner_api.finish_upload(store, key_for(build), build.upload_id, etags)
    build.state, build.ticket_hash, build.upload_id = BUILD_UPLOADED, None, None
    session.flush()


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
    """Delete what failed builds left in storage. The caller commits."""
    builds = session.scalars(
        sa.select(DefinitionBuild)
        .where(DefinitionBuild.state == BUILD_FAILED, DefinitionBuild.upload_bytes.is_not(None))
        .with_for_update(skip_locked=True)
    ).all()
    for build in builds:
        key = key_for(build)
        if build.upload_id is not None:
            store.abort_multipart_upload(key, upload_id=build.upload_id)
        store.delete(key)
        build.upload_id = build.upload_bytes = None
    return len(builds)


def check_next(
    session: Session, store: ObjectStore, builder: DefinitionBuilder, *, clock: Callable[[], datetime]
) -> DefinitionBuild | None:
    """Read the oldest uploaded file, if any, and make its build ready or failed. No lock is held while it reads up to
    20 GB, so a build that was cancelled in the meantime stays cancelled. A `StorageError` leaves it for the next run.
    Commits."""
    build = session.scalars(
        sa.select(DefinitionBuild)
        .where(DefinitionBuild.state == BUILD_UPLOADED)
        .order_by(DefinitionBuild.created_at)
        .limit(1)
    ).first()
    if build is None:
        return None
    key, expected = key_for(build), build.upload_bytes
    session.commit()
    problem, digest, size = _read(store, key, expected)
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
    "cancel",
    "check_next",
    "clean_up",
    "complete",
    "end_expired",
    "fail",
    "get_builder",
    "key_for",
    "sif_bytes",
    "start",
]
