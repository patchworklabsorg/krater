"""A SIF that a team uploads for its jobs, in place of an image name (docs/compute/sif-uploads.md, issue #147).

Nobody reviews an upload, so it runs only when an admin allowed uploads for the project (`allow`), and image scans are
on (`krater.compute.image_scan`) or this Krater takes uploads without them (`compute_sif_uploads_unscanned`). `why_off`
is asked at every step, and by the scheduler before each machine.

Whatever the client says about the file counts for nothing: the import worker reads the stored bytes (`check_next`),
and its sha256 and size are what a job runs. Those bytes can't change after that. An upload is always in parts, and
the write address of a part dies when the upload is completed, before the worker looks. One row is one upload: there is
no second one to the same key.

Every change takes the project's row lock first, then the upload's (`definition_build.lock_project`).
"""

from __future__ import annotations

import contextlib
import io
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import definition_build, image_room, image_scan, runner_api, sif
from krater.compute.image_import import PRIVACY_CHECK_KEY, project_prefix
from krater.compute.image_room import NoRoom, Room, TooBig
from krater.compute.image_scanner import ScanFailed, sif_config, sif_layout
from krater.config import Settings, get_settings
from krater.models import ComputeJob, Project, ProjectComputeSettings, SifUpload
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.sif_upload import (
    ENDED_SIF_STATES,
    OPEN_SIF_STATES,
    SIF_DELETED,
    SIF_FAILED,
    SIF_READY,
    SIF_UPLOADED,
    SIF_UPLOADING,
    UPLOADS_FOLDER,
)
from krater.services import audit, compute_settings, funding_holds, private_keys, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore, StorageError

MAX_BYTES = sif.MAX_BYTES
#: How long an upload's write addresses work: 20 GB in this time is about 8 Mbit/s.
UPLOAD_LIFE = timedelta(hours=6)
#: Uploads of one project that aren't checked yet.
MAX_OPEN = 3
MAX_NAME_CHARS = 100
AUDIT_ALLOWED = "sif_uploads_allowed"
AUDIT_STOPPED = "sif_uploads_stopped"

ENDED = "This upload has ended. Start a new one."
DELETED_BY_TEAM = "The team deleted this file."
DELETED_BY_ADMIN = "An admin deleted this file."
#: An admin's delete of a team's uploaded SIF (`delete`).
AUDIT_SIF_DELETED = "sif_upload_deleted"
MAX_REASON = 1000  # as `compute_jobs.MAX_REASON`
DELETED_WITH_PROJECT = "The project finished, so Krater deleted this file."
#: What nobody checked about a job on an upload (`krater.services.image_checks`), for the member.
CHECKS_SKIPPED = (
    "Krater skipped the checks that read an image from its registry, since an uploaded SIF is in none. So it doesn't "
    "warn about a CUDA version, a missing tool or a user that doesn't suit the job."
)
#: The same for a file that runs without a scan (`unscanned`).
NOT_SCANNED = "Krater hasn't scanned this SIF, so it doesn't warn about a private key or a known vulnerability in it."


def possible(settings: Settings) -> bool:
    """Whether this Krater can take uploads at all. An admin still allows them for each project."""
    return settings.compute_on and (settings.compute_image_scans or settings.compute_sif_uploads_unscanned)


def unscanned(session: Session, upload: SifUpload, settings: Settings) -> bool:
    """Whether jobs run `upload` although no scan of it ever finished, also once its file is deleted. Never with scans
    on: jobs wait for the scan."""
    if settings.compute_image_scans or upload.sif_sha256 is None:
        return False
    scan = image_scan.find(session, upload)
    return scan is None or scan.scanned_at is None


def allowed(session: Session, project_id: uuid.UUID) -> bool:
    """Whether an admin allowed uploads for the project, read afresh."""
    found = sa.select(ProjectComputeSettings.sif_uploads).where(ProjectComputeSettings.project_id == project_id)
    return bool(session.scalar(found))


def why_off(session: Session, project_id: uuid.UUID, settings: Settings) -> str | None:
    """Why the project can't use uploaded SIFs now. None if it can."""
    if not possible(settings):
        return "Uploaded SIFs are off on this Krater: it runs none that it can't scan."
    if not allowed(session, project_id):
        return "An admin has to allow uploaded SIFs for this project first."
    return None


def allow(session: Session, actor: Actor, project: Project, allow: bool, *, reason: str) -> None:
    """Allow uploads for `project` or stop them, by an admin with a reason. An admin on the team can only stop them.
    Once stopped, queued jobs on an upload fail, and one that runs goes on while it keeps its machine."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin can allow uploaded SIFs.")
    if allow and teams.has_conflict(project, actor.user.id):
        raise NotAllowed("An admin who isn't on the project's team allows its uploaded SIFs.")
    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed({"sif_reason": "A reason is required."})
    private_keys.refuse({"sif_reason": reason})
    definition_build.lock_project(session, project.id)
    if allowed(session, project.id) == allow:
        return
    row = session.get(ProjectComputeSettings, project.id, populate_existing=True)
    if row is None:
        row = ProjectComputeSettings(project_id=project.id)
        session.add(row)
    row.sif_uploads, row.updated_by_id = allow, actor.user.id
    audit.record(session, actor, AUDIT_ALLOWED if allow else AUDIT_STOPPED, project=project, reason=reason)


# -- What a team sees ----------------------------------------------------------------------------------------------


def for_project(session: Session, project: Project) -> list[SifUpload]:
    """The project's uploads that still have a file, or whose end the team should know of, newest first. One that was
    deleted is in no list. Its jobs still say what they ran."""
    return list(
        session.scalars(
            sa.select(SifUpload)
            .where(SifUpload.project_id == project.id, SifUpload.state != SIF_DELETED)
            .order_by(SifUpload.created_at.desc(), SifUpload.id)
        )
    )


def get(session: Session, project: Project, upload_id: uuid.UUID) -> SifUpload:
    upload = session.get(SifUpload, upload_id)
    if upload is None or upload.project_id != project.id:
        raise NotFound("No such uploaded SIF.")
    return upload


def find(session: Session, project: Project, ref: str) -> uuid.UUID:
    """The upload that `ref` means: an id, or the name of exactly one ready upload of the project."""
    try:
        return uuid.UUID(ref)
    except ValueError:
        pass
    ready = sa.select(SifUpload.id).where(SifUpload.project_id == project.id, SifUpload.state == SIF_READY)
    found = session.scalars(ready.where(SifUpload.name == clean_name(ref))).all()
    if len(found) > 1:
        raise ValidationFailed({"sif": "More than one uploaded SIF has this name. Give its id."})
    if not found:
        raise ValidationFailed({"sif": "The project has no such uploaded SIF that is ready."})
    return found[0]


def unfinished_jobs(upload: SifUpload) -> sa.ColumnElement[bool]:
    return sa.and_(ComputeJob.sif_upload_id == upload.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))


def clean_name(name: str) -> str:
    """`name`'s last part, with only characters that mean nothing to a page, a shell or Slack."""
    last = re.split(r"[/\\]", name.strip())[-1]
    return re.sub(r"[^A-Za-z0-9._+-]+", "-", last)[:MAX_NAME_CHARS].strip("-.") or "image.sif"


# -- Uploading -----------------------------------------------------------------------------------------------------


def folder(upload: SifUpload) -> str:
    """Its own folder, so that its row alone says what belongs there (`krater.compute.image_cleanup`)."""
    return f"{project_prefix(upload.project_id)}{UPLOADS_FOLDER}{upload.id}/"


def key_for(upload: SifUpload) -> str:
    return f"{folder(upload)}image.sif"


@dataclass(frozen=True)
class Begun:
    upload: SifUpload
    part_bytes: int
    parts: list[str]


def _require_team(actor: Actor, project: Project) -> None:
    if not (actor.is_member and teams.on_team(project, actor.user.id)):
        raise NotAllowed("Only the project's team can change its uploaded SIFs.")


def begin(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    name: str,
    size: object,
    store: ObjectStore,
    files: ObjectStore,
    room: Room,
    now: datetime,
) -> Begun:
    """Start one upload of `size` bytes by the project's team, and return the URL of each part. `store` is the one for
    job images, `room` says what it has free, and `files` has the project's other files, for its quota.

    Commits before it asks the storage for the upload: `image_room.require` holds a lock that all projects share, and a
    row must exist for whatever the storage keeps, so that the worker can delete it."""
    _require_team(actor, project)
    _require_on(session, project)
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_BYTES:
        raise ValidationFailed({"size": f"A SIF can be up to {MAX_BYTES // 1024**3} GB."})
    private_keys.refuse({"name": name})
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise InvalidState("The bucket for images answers without a login, so Krater won't put an image in it.")
    definition_build.lock_project(session, project.id)
    _require_can_upload(session, project)
    # Not one whose time is over, although the worker hasn't ended it yet.
    waiting = sa.or_(SifUpload.state == SIF_UPLOADED, SifUpload.expires_at > now)
    unchecked = sa.select(sa.func.count()).select_from(SifUpload)
    unchecked = unchecked.where(SifUpload.project_id == project.id, SifUpload.state.in_(OPEN_SIF_STATES), waiting)
    if session.scalar(unchecked) >= MAX_OPEN:
        raise InvalidState(f"The project has {MAX_OPEN} uploads that aren't finished. Wait for one, or delete it.")
    quota = compute_settings.effective_policy(session, project).storage_quota_gb * 1024**3
    used = runner_api.stored_total(session, files, project.id, now=now)
    if used + size > quota:
        raise ValidationFailed(
            {
                "size": f"The project's storage quota of {quota // 1024**3} GB doesn't have {size:,} bytes free: "
                f"{used:,} bytes are used."
            }
        )
    try:
        image_room.require(session, room, size)
    except (NoRoom, TooBig):
        # The numbers of the whole store are for admins.
        raise ValidationFailed({"size": "Krater's storage for images has no room for this file now."}) from None
    upload = SifUpload(
        project_id=project.id,
        name=clean_name(name),
        state=SIF_UPLOADING,
        uploaded_by_id=actor.user.id,
        created_at=now,
        expires_at=now + UPLOAD_LIFE,
        upload_bytes=size,
    )
    session.add(upload)
    session.commit()
    key = key_for(upload)
    try:
        upload_id = store.create_multipart_upload(key)
    except StorageError:
        end(upload, SIF_FAILED, "Krater's storage didn't start the upload.", now=now)
        session.commit()
        raise
    definition_build.lock_project(session, project.id)
    session.refresh(upload, with_for_update=True)
    ended = upload.state != SIF_UPLOADING
    # Also for one that the team deleted meanwhile: the worker's cleanup finds it by this if the abort fails.
    upload.upload_id, upload.upload_bytes = upload_id, size
    session.commit()
    if ended:
        with contextlib.suppress(StorageError):
            store.abort_multipart_upload(key, upload_id=upload_id)
        raise InvalidState(ENDED)
    return Begun(upload, runner_api.PART_BYTES, runner_api.part_urls(store, key, upload_id, size, expires=UPLOAD_LIFE))


def _require_on(session: Session, project: Project) -> None:
    if (off := why_off(session, project.id, get_settings())) is not None:
        raise InvalidState(off)


def _require_can_upload(session: Session, project: Project) -> None:
    """As the project is now, under its lock, which the caller holds."""
    session.refresh(project)
    _require_on(session, project)
    if project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {project.status.value} project can't upload a SIF.")
    funding_holds.require_not_held(project)


def complete(
    session: Session,
    actor: Actor,
    *,
    upload: SifUpload,
    etags: object,
    said_sha256: object = None,
    store: ObjectStore,
    now: datetime,
) -> None:
    """Every part is uploaded. From here on nobody can write to the file, and the worker checks it. Called again,
    because the answer got lost, it changes nothing. The caller commits."""
    _require_team(actor, upload.project)
    if said_sha256 is not None and not (
        isinstance(said_sha256, str) and re.fullmatch(r"[0-9a-f]{64}", said_sha256.lower())
    ):
        raise ValidationFailed({"sha256": "Send the file's sha256 as 64 hexadecimal digits, or leave it out."})
    definition_build.lock_project(session, upload.project_id)
    session.refresh(upload, with_for_update=True)
    if upload.state in (SIF_UPLOADED, SIF_READY):
        return
    if upload.state != SIF_UPLOADING or upload.upload_id is None or upload.expires_at <= now:
        raise InvalidState(ENDED)
    _require_can_upload(session, upload.project)
    try:
        runner_api.finish_parts(store, key_for(upload), upload.upload_id, upload.upload_bytes, etags)
    except StorageError:
        # The storage may have finished it in an earlier call whose commit was lost: it knows no such upload then.
        whole = store.head(key_for(upload))
        if whole is None or whole.size_bytes != upload.upload_bytes:
            raise
    upload.state, upload.upload_id = SIF_UPLOADED, None
    upload.said_sha256 = said_sha256.lower() if said_sha256 is not None else None
    session.flush()


def delete(
    session: Session,
    actor: Actor,
    *,
    upload: SifUpload,
    now: datetime,
    unfinished: bool = False,
    reason: str | None = None,
) -> None:
    """End an upload that no unfinished job uses, by the project's team or an admin, also with uploads off. The worker
    then deletes its file, and only that frees the quota. With `unfinished` it ends only one that isn't complete, for a
    client that gave up and can't know whether its last call still runs. The caller commits.

    An admin who gives a `reason` ends it even while jobs use it (admins are all powerful): those that haven't started
    fail when they do. An admin's delete writes an `AuditEvent`. Krater's own short hold on the row still waits."""
    project = upload.project
    if not (actor.is_admin or (actor.is_member and teams.on_team(project, actor.user.id))):
        raise NotAllowed("Only the project's team and admins can delete its uploaded SIFs.")
    reason = (reason or "").strip() or None
    if reason is not None and not actor.is_admin:
        raise NotAllowed("Only Krater's admins can delete a SIF that a job uses.")
    if reason is not None and len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON:,} characters."})
    definition_build.lock_project(session, upload.project_id)
    # A job that is being submitted on it holds the row (`for_job`), and will want the project's: no waiting for it.
    row = sa.select(SifUpload).where(SifUpload.id == upload.id).with_for_update(skip_locked=True)
    if session.scalar(row.execution_options(populate_existing=True)) is None:
        raise InvalidState("Krater is using this file right now. Try again in a minute.")
    if upload.state == SIF_DELETED or (unfinished and upload.state != SIF_UPLOADING):
        return
    using = session.scalars(sa.select(ComputeJob.name).where(unfinished_jobs(upload)).limit(1)).first()
    if using is not None and reason is None:
        admin = " As an admin you can delete it anyway: give a reason (krater: --reason)." if actor.is_admin else ""
        raise InvalidState(f"The job {using} uses this file and hasn't ended. Cancel it first, or wait.{admin}")
    by_team = actor.is_member and teams.on_team(project, actor.user.id)
    end(upload, SIF_DELETED, DELETED_BY_TEAM if by_team else DELETED_BY_ADMIN, now=now)
    if not by_team or reason is not None:
        audit.record(
            session,
            actor,
            AUDIT_SIF_DELETED,
            project=project,
            payload={
                "sif_id": str(upload.id),
                "name": upload.name,
                **({"overrode": ["used_by_job"], "used_by": using} if using is not None else {}),
            },
            reason=reason,
        )
    session.flush()


def end(upload: SifUpload, state: str, reason: str, *, now: datetime) -> None:
    """End `upload` as `state` (failed or deleted). The caller holds its row lock. `upload_bytes` says that a file, or a
    part of it, is still there."""
    if upload.sif_key is not None:
        upload.upload_bytes, upload.sif_key = upload.sif_bytes, None
    upload.state, upload.error, upload.finished_at = state, reason, now


# -- Jobs ----------------------------------------------------------------------------------------------------------


def for_job(session: Session, project: Project, upload_id: uuid.UUID) -> SifUpload:
    """The upload that a new job of `project` runs. Raises `ValidationFailed`, with one answer for an unknown id and
    another project's. It stays locked until the caller commits the job, so nobody can delete it in between."""
    off = why_off(session, project.id, get_settings())
    if off is not None:
        raise ValidationFailed({"sif": off})
    upload = session.scalar(
        sa.select(SifUpload)
        .where(SifUpload.id == upload_id, SifUpload.project_id == project.id)
        .with_for_update(read=True, key_share=True)
        .execution_options(populate_existing=True)
    )
    if upload is None:
        raise ValidationFailed({"sif": "The project has no such uploaded SIF."})
    if upload.state in OPEN_SIF_STATES:
        doing = "being uploaded" if upload.state == SIF_UPLOADING else "being checked"
        raise ValidationFailed({"sif": f"{upload.name} is still {doing}. Try again in a few minutes."})
    if not upload.ready:
        raise ValidationFailed({"sif": f"{upload.name} can't run: {upload.error}"})
    return upload


# -- The worker's side ---------------------------------------------------------------------------------------------


def end_expired(session: Session, *, now: datetime) -> int:
    """Fail the uploads that nobody finished in time. The caller commits."""
    late = session.scalars(
        sa.select(SifUpload)
        .where(SifUpload.state == SIF_UPLOADING, SifUpload.expires_at <= now)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    for upload in late:
        end(upload, SIF_FAILED, f"The upload wasn't finished within {UPLOAD_LIFE.seconds // 3600} hours.", now=now)
    return len(late)


def clean_up(session: Session, store: ObjectStore) -> int:
    """Delete what failed and deleted uploads left in storage. Returns how many it couldn't. Commits."""
    return sif.clean_up(session, store, SifUpload, ENDED_SIF_STATES, key_for=key_for)


def check_next(session: Session, store: ObjectStore, *, now: datetime) -> SifUpload | None:
    """Read one uploaded file, if any, and make its row ready or failed (`sif.check_next`). Commits."""

    def finish(upload: SifUpload, stored: sif.Stored) -> None:
        if stored.problem is not None:
            end(upload, SIF_FAILED, stored.problem, now=now)
            return
        upload.state, upload.finished_at, upload.upload_bytes = SIF_READY, now, None
        upload.sif_key, upload.sif_sha256, upload.sif_bytes = key_for(upload), stored.sha256, stored.bytes

    return sif.check_next(session, store, SifUpload, key_for=key_for, finish=finish, refuse=_problem)


def _problem(upload: SifUpload, stored: sif.Stored, read: Callable[[int, int], bytes]) -> str | None:
    if upload.said_sha256 is not None and upload.said_sha256 != stored.sha256:
        return (
            f"The file changed on the way: its sha256 in Krater is {stored.sha256}, and it was {upload.said_sha256} "
            "where it came from. Upload it again."
        )
    try:
        layout = sif_layout(io.BytesIO(stored.head), stored.bytes)
        sif_config(layout, read)
    except ScanFailed as exc:
        return str(exc)
    # The header says amd64, but it is this one that Apptainer runs.
    return None if layout.arch == sif.AMD64 else "The SIF isn't for amd64, which Krater's machines are."


__all__ = [
    "CHECKS_SKIPPED",
    "MAX_BYTES",
    "NOT_SCANNED",
    "Begun",
    "allow",
    "allowed",
    "begin",
    "check_next",
    "clean_name",
    "clean_up",
    "complete",
    "delete",
    "end",
    "end_expired",
    "find",
    "folder",
    "for_job",
    "for_project",
    "get",
    "key_for",
    "possible",
    "unscanned",
    "why_off",
]
