"""The staff-only archive of a completed project's results (docs/compute/result-archive.md).

When a completion is approved, `request` writes a `ResultArchive` row, and the team is told that Krater's admins keep
its results. Nothing is copied yet. On the project's file deletion date the worker (`run_due`) moves the results out of
`projects/<id>/` into `archive/<id>/` in the same bucket, one file at a time: copy, check, commit the file's row, delete
the original. So no more than one file is ever stored twice, and a stop at any point loses nothing.
`compute_watch.delete_due_files` then deletes what is left, and leaves alone a project whose archive isn't done.

What is kept: outputs, checkpoints and logs of every batch job that isn't a smoke test, however it ended (a run stopped
by the budget may hold the only model), and the `--code` folders those jobs ran. Not workspaces or other inputs. Marking
a final run is a label for people; an unmarked run is kept all the same. Over the size cap nothing is dropped: the
project waits, whole, until an admin decides.

Only admins read it, and every download and removal is audited. Machines and members never get a URL under `archive/`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from krater.compute import sif
from krater.config import get_settings
from krater.models import (
    ComputeJob,
    ComputeJobKind,
    ImageImport,
    Project,
    ProjectStatus,
    ResultArchive,
    ResultArchiveFile,
    ResultArchiveState,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.mixins import OwnSifMixin
from krater.services import audit, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.storage import ObjectStore, StorageError
from krater.storage.types import ListedObject

logger = logging.getLogger(__name__)

AREAS = ("outputs", "checkpoints", "logs")
MANIFEST = "manifest.json"
_READ_BYTES = 1024 * 1024
#: An admin's download link works this long.
DOWNLOAD_EXPIRES_SECONDS = 15 * 60

AUDIT_ARCHIVED = "result_archive_archived"
AUDIT_NEEDS_DECISION = "result_archive_needs_decision"
AUDIT_DECIDED = "result_archive_decided"
AUDIT_DOWNLOADED = "result_archive_downloaded"
AUDIT_REMOVED = "result_archive_removed"

#: What the team reads: in the notice that gives the deletion date (after "Krater deletes ... and"), and as a reminder.
TEAM_NOTICE = "keeps a private copy of its jobs' results that only Krater's admins can open"
REMINDER = (
    "Please mark this project's final run: open the job that made your final results on the Compute page and press "
    "*Mark as final run*. You can mark more than one."
)

#: States in which the project's files must not be deleted yet.
UNFINISHED = (ResultArchiveState.PENDING, ResultArchiveState.NEEDS_DECISION)


def archive_prefix(project_id: uuid.UUID) -> str:
    return f"archive/{project_id}/"


def enabled() -> bool:
    return get_settings().result_archive_enabled


# -- Runs ----------------------------------------------------------------------------------------------------------


def _runs(session: Session, project: Project) -> list[ComputeJob]:
    """The project's batch jobs that aren't smoke tests: what can hold results."""
    return list(
        session.scalars(
            sa.select(ComputeJob)
            .where(
                ComputeJob.project_id == project.id,
                ComputeJob.kind == ComputeJobKind.JOB,
                sa.or_(ComputeJob.smoke_minutes.is_(None), ComputeJob.smoke_minutes == 0),
            )
            .order_by(ComputeJob.queued_at)
        )
    )


def _marks_open(session: Session, project: Project) -> bool:
    """Whether final run marks may still change. Not once an admin chose to keep only the marked runs: the marks then
    say what is deleted. Nor once the results have moved."""
    archive = for_project(session, project)
    return archive is None or (archive.state in UNFINISHED and not archive.final_runs_only)


def can_mark(session: Session, actor: Actor, job: ComputeJob) -> bool:
    return (
        (actor.is_admin or teams.on_team(job.project, actor.user.id))
        and job.kind is ComputeJobKind.JOB
        and not job.smoke_minutes
        and job.state in FINISHED_JOB_STATES
        and (job.cluster is None or (job.cluster.is_final and not job.cluster.saving))
        and job.project.status is not ProjectStatus.WITHDRAWN
        and job.project.files_deleted_at is None
        and _marks_open(session, job.project)
    )


def _set_final(session: Session, actor: Actor, job: ComputeJob, value: datetime | None) -> ComputeJob:
    if not (actor.is_admin or teams.on_team(job.project, actor.user.id)):
        raise NotAllowed("Only the project's team or an admin can mark its final run.")
    archive = for_project(session, job.project)
    if archive is not None:
        # An admin's decision may be reading the marks now.
        _lock_now(session, archive)
    if not can_mark(session, actor, job):
        raise InvalidState("This job's final run mark can't be changed (any more).")
    # A cluster's results are those of all its machines.
    for row in job.cluster.members if job.cluster is not None else [job]:
        row.final_run_at = value
    session.flush()
    return job


def mark_final(session: Session, actor: Actor, *, job: ComputeJob, now: datetime) -> ComputeJob:
    """Label a finished job as a final run of its project. A project can have several."""
    return _set_final(session, actor, job, now)


def unmark_final(session: Session, actor: Actor, *, job: ComputeJob, now: datetime) -> ComputeJob:
    del now
    return _set_final(session, actor, job, None)


def needs_final_run(session: Session, project: Project) -> bool:
    """Whether to remind the team: it has finished runs, still stored, and none is marked final."""
    if project.files_deleted_at is not None:
        return False
    finished = [job for job in _runs(session, project) if job.state in FINISHED_JOB_STATES]
    return bool(finished) and not any(job.final_run_at for job in finished)


def projects_to_remind(session: Session) -> list[Project]:
    """Projects with no run marked final whose results are, or will be, archived: in completion review with the archive
    on, or completed with an archive that hasn't been made yet."""
    waiting = sa.exists().where(ResultArchive.project_id == Project.id, ResultArchive.state.in_(UNFINISHED))
    due = sa.and_(Project.status == ProjectStatus.COMPLETED, waiting)
    if enabled():
        due = sa.or_(due, Project.status == ProjectStatus.PENDING_COMPLETION_REVIEW)
    projects = session.scalars(
        sa.select(Project)
        .where(due, Project.files_deleted_at.is_(None))
        .order_by(Project.files_delete_on.asc().nulls_last(), Project.created_at)
    )
    return [project for project in projects if needs_final_run(session, project)]


# -- Archiving -----------------------------------------------------------------------------------------------------


def request(session: Session, project: Project) -> ResultArchive | None:
    """Have the project's results archived on its deletion date. Call it in the transaction that completes the
    project, after its date is set. Nothing for a project without a date: its files are never deleted."""
    if not enabled() or project.files_delete_on is None or not _runs(session, project):
        return None
    row = for_project(session, project)
    if row is None:
        row = ResultArchive(project_id=project.id, state=ResultArchiveState.PENDING)
        session.add(row)
        session.flush()
    return row


def for_project(session: Session, project: Project) -> ResultArchive | None:
    return session.scalar(sa.select(ResultArchive).where(ResultArchive.project_id == project.id))


def is_kept(session: Session, project: Project) -> bool:
    """Whether admins have, or will have, a copy of the finished project's results: what the team is told."""
    archive = for_project(session, project)
    return archive is not None and archive.state is not ResultArchiveState.REMOVED


def code_folder(input_name: str) -> str | None:
    """`code/<hash>/` for an input that is a `--code` folder or something in one, `code/` for an input that is all of
    them, a file's own name for one straight under `code/`; None for any other input."""
    if not input_name.startswith("code/"):
        return None
    parts = input_name.split("/")
    return f"code/{parts[1]}/" if len(parts) > 2 else input_name


def promised(session: Session) -> set[uuid.UUID]:
    """The projects whose archive is promised and not made: the code their runs used must stay until it is."""
    return set(session.scalars(sa.select(ResultArchive.project_id).where(ResultArchive.state.in_(UNFINISHED))))


def _results(store: ObjectStore, project: Project, runs: list[ComputeJob]) -> list[tuple[str, ListedObject]]:
    """The files to keep, as `(name under the project's prefix, object)`."""
    wanted = [f"jobs/{job.id}/{area}/" for job in runs for area in AREAS]
    # A job that started from another one's checkpoints stored only what it wrote itself. The rest is with the others,
    # which may be smoke tests, or not marked final when only those are kept.
    sources = {source for job in runs for source in job.checkpoint_sources or ()}
    wanted += [f"jobs/{source}/checkpoints/" for source in sorted(sources)]
    code = {folder for job in runs for name in job.input_names or () if (folder := code_folder(name))}
    wanted += [f"inputs/{folder}" for folder in sorted(code)]
    if not wanted:
        return []
    prefix = f"projects/{project.id}/"
    named = ((item.key[len(prefix) :], item) for item in store.list_prefix(prefix))
    return [(name, item) for name, item in named if name.startswith(tuple(wanted))]


class _Hashing:
    """A readable that hashes and counts what passes through it on its way to the copy."""

    def __init__(self, body) -> None:
        self._body = body
        self.sha256 = hashlib.sha256()
        self.size = 0

    def read(self, n: int | None = -1) -> bytes:
        chunk = self._body.read(n) if n is not None and n >= 0 else self._body.read()
        self.sha256.update(chunk)
        self.size += len(chunk)
        return chunk


def _copy(store: ObjectStore, source: ListedObject, target: str) -> str:
    """Copy `source` to `target`, read the copy back to check it, and return its sha256."""
    with store.open_stream(source.key) as body:
        reader = _Hashing(body)
        store.put_stream(target, reader, size_bytes=source.size_bytes)
    with store.open_stream(target) as body:
        copy = _Hashing(body)
        while copy.read(_READ_BYTES):
            pass
    if not reader.size == copy.size == source.size_bytes or copy.sha256.digest() != reader.sha256.digest():
        raise StorageError(f"the copy of {source.key!r} is not complete")
    return copy.sha256.hexdigest()


def _manifest(archive: ResultArchive, runs: list[ComputeJob], files: list[ResultArchiveFile], now: datetime) -> bytes:
    def when(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    body = {
        "project": str(archive.project_id),
        "archived_at": now.isoformat(),
        "jobs": [
            {
                "id": str(job.id),
                "name": job.name,
                "final_run": job.final_run_at is not None,
                "state": job.state.value,
                "exit_code": job.exit_code,
                "image": job.image,
                # The SIF this job ran, also after its file was deleted. None for one that ran the image.
                "sif_sha256": job.ran_sif_sha256 or _sif_sha256(job),
                "command": job.command,
                "inputs": list(job.input_names or ()),
                # The jobs whose checkpoints it started from, nearest first: its own files go over theirs.
                "checkpoint_sources": list(job.checkpoint_sources or ()),
                "started_at": when(job.started_at),
                "ended_at": when(job.ended_at),
                "spend_cents": job.spend_cents,
                "machines": [
                    {"gpu": row.gpu_name, "count": job.num_gpus, "image_digest": row.image_digest}
                    for row in job.instances
                ],
            }
            for job in runs
        ],
        "files": [{"name": f.name, "size_bytes": f.size_bytes, "sha256": f.sha256} for f in files],
    }
    return json.dumps(body, indent=2).encode()


def _sif_sha256(job: ComputeJob) -> str | None:
    """For a job from before Krater noted which SIF each machine got: its SIF as the team made it, or as stored now.
    None for an import that is signed: Krater built that file later, since it signs none without noting who got it."""
    source = sif.source(job)
    if isinstance(source, ImageImport) and source.signed_by:
        return None
    return source.team_sha256 if isinstance(source, OwnSifMixin) else source.sif_sha256 if source else None


def _files(session: Session, archive: ResultArchive) -> list[ResultArchiveFile]:
    return list(
        session.scalars(
            sa.select(ResultArchiveFile)
            .where(ResultArchiveFile.archive_id == archive.id)
            .order_by(ResultArchiveFile.name)
        )
    )


def _keep(
    session: Session,
    archive: ResultArchive,
    row: ResultArchiveFile | None,
    name: str,
    size_bytes: int,
    sha256: str,
    now: datetime,
) -> None:
    if row is None:
        row = ResultArchiveFile(archive_id=archive.id, name=name)
        session.add(row)
    row.size_bytes, row.sha256, row.archived_at = size_bytes, sha256, now


def _lock_pending(session: Session, archive: ResultArchive) -> bool:
    """Lock the row until the next commit, and say whether the archive is still wanted: an admin may have removed it
    since the last file."""
    session.refresh(archive, with_for_update=True)
    return archive.state is ResultArchiveState.PENDING


def _archive_one(
    session: Session,
    store: ObjectStore,
    archive: ResultArchive,
    *,
    now: datetime,
    cap_bytes: int,
    stop: Callable[[], bool],
) -> bool:
    """Move one project's results. Commits after each file. Returns whether it finished."""
    if not _lock_pending(session, archive):
        session.commit()
        return False
    project = archive.project
    runs = _runs(session, project)
    if archive.final_runs_only:
        runs = [job for job in runs if job.final_run_at is not None]
    results = _results(store, project, runs)
    kept = {row.name: row for row in _files(session, archive)}
    still = {name for name, _ in results}
    if archive.final_runs_only and not any(name.startswith("jobs/") for name in still | set(kept)):
        # The marked runs left no files. Going on would keep nothing and let everything be deleted: ask again.
        archive.state = ResultArchiveState.NEEDS_DECISION
        archive.final_runs_only = archive.allow_over_cap = False
        archive.last_error = "The runs marked final have no stored files, so nothing was moved. Decide again."
        session.commit()
        return False
    total = sum(item.size_bytes for _, item in results)
    total += sum(row.size_bytes for name, row in kept.items() if name not in still)
    archive.measured_bytes = total
    if total > cap_bytes and not archive.allow_over_cap:
        archive.state = ResultArchiveState.NEEDS_DECISION
        audit.record(
            session, None, AUDIT_NEEDS_DECISION, project=project, payload={"bytes": total, "cap_bytes": cap_bytes}
        )
        session.commit()
        return False
    target = archive_prefix(project.id)
    # Parts of a copy that a stopped worker left behind.
    for upload in store.list_multipart_uploads(target):
        store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
    session.commit()
    for name, item in results:
        if stop() or not _lock_pending(session, archive):
            session.commit()
            return False
        # A file with a row whose original is still here (a delete that failed) is copied again: it may have changed.
        digest = _copy(store, item, target + name)
        _keep(session, archive, kept.get(name), name, item.size_bytes, digest, now)
        session.commit()
        # Only now, with the copy checked and its row committed.
        store.delete(item.key)
    if not _lock_pending(session, archive):
        session.commit()
        return False
    files = _files(session, archive)
    manifest = _manifest(archive, runs, files, now)
    store.put_bytes(target + MANIFEST, manifest, content_type="application/json")
    _keep(session, archive, None, MANIFEST, len(manifest), hashlib.sha256(manifest).hexdigest(), now)
    archive.state = ResultArchiveState.ARCHIVED
    archive.archived_at = now
    archive.last_error = None
    audit.record(session, None, AUDIT_ARCHIVED, project=project, payload={"objects": len(files), "bytes": total})
    session.commit()
    return True


def purge_removed(session: Session, store: ObjectStore) -> tuple[int, list[str]]:
    """Delete the stored files of removed archives, and any unfinished copy. Returns how many files went, and what
    failed: the next run tries that again."""
    gone, failed = 0, []
    ids = session.scalars(
        sa.select(ResultArchive.project_id).where(ResultArchive.state == ResultArchiveState.REMOVED)
    ).all()
    for project_id in ids:
        prefix = archive_prefix(project_id)
        try:
            for item in store.list_prefix(prefix):
                store.delete(item.key)
                gone += 1
            for upload in store.list_multipart_uploads(prefix):
                store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
        except StorageError as exc:
            logger.exception("krater.result_archive: deleting the removed archive of %s failed", project_id)
            failed.append(f"{project_id} (removed): {exc}")
    return gone, failed


def run_due(
    session: Session, store: ObjectStore, *, now: datetime, cap_bytes: int, stop: Callable[[], bool] = lambda: False
) -> tuple[int, list[str]]:
    """Archive every completed project whose deletion date has come. Returns how many finished, and what failed. One
    failure leaves the others to go on; the failed one keeps its files and is tried again on the next run. `stop` is
    asked between files, so a run can end in time and the next one goes on from there.

    It doesn't look at `enabled()`: a team that was told its results are kept is not let down by the switch."""
    ids = session.scalars(
        sa.select(ResultArchive.id)
        .join(Project, ResultArchive.project_id == Project.id)
        .where(
            ResultArchive.state == ResultArchiveState.PENDING,
            Project.status == ProjectStatus.COMPLETED,
            Project.files_delete_on.isnot(None),
            Project.files_delete_on <= now,
            Project.files_deleted_at.is_(None),
        )
        .order_by(Project.files_delete_on)
    ).all()
    done, failed = 0, []
    for archive_id in ids:
        if stop():
            break
        archive = session.get(ResultArchive, archive_id)
        project_id = archive.project_id
        try:
            done += _archive_one(session, store, archive, now=now, cap_bytes=cap_bytes, stop=stop)
        except StorageError as exc:
            logger.exception("krater.result_archive: project %s failed; its files are kept", project_id)
            session.rollback()
            session.get(ResultArchive, archive_id).last_error = str(exc)[:1000]
            session.commit()
            failed.append(f"{project_id}: {exc}")
    return done, failed


# -- Admins --------------------------------------------------------------------------------------------------------


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only Krater's admins can open the result archive.")


def _reason(reason: str) -> str:
    reason = reason.strip()
    if not reason:
        raise ValidationFailed({"reason": "Give a reason."})
    return reason


def _lock_now(session: Session, archive: ResultArchive) -> None:
    """Lock the row, or say so at once if the worker holds it: a big file takes minutes to copy."""
    try:
        with session.begin_nested():
            session.refresh(archive, with_for_update={"nowait": True})
    except OperationalError as exc:
        raise InvalidState("Krater is moving this project's results now. Try again in a few minutes.") from exc


def list_archives(session: Session, actor: Actor) -> list[ResultArchive]:
    _require_admin(actor)
    return list(session.scalars(sa.select(ResultArchive).order_by(ResultArchive.created_at.desc())))


def get_archive(session: Session, actor: Actor, archive_id: uuid.UUID) -> ResultArchive:
    _require_admin(actor)
    archive = session.get(ResultArchive, archive_id)
    if archive is None:
        raise NotFound("No such archive.")
    return archive


def list_files(session: Session, actor: Actor, archive: ResultArchive) -> list[ResultArchiveFile]:
    _require_admin(actor)
    return _files(session, archive)


def download_url(
    session: Session, store: ObjectStore, actor: Actor, *, archive: ResultArchive, file_id: uuid.UUID
) -> str:
    """A short-lived URL for one archived file, with the download on the record. The caller commits."""
    _require_admin(actor)
    row = session.get(ResultArchiveFile, file_id)
    if row is None or row.archive_id != archive.id:
        raise NotFound("No such file.")
    audit.record(session, actor, AUDIT_DOWNLOADED, project=archive.project, payload={"name": row.name})
    return store.presign_download(archive_prefix(archive.project_id) + row.name, expires=DOWNLOAD_EXPIRES_SECONDS)


def decide(session: Session, actor: Actor, *, archive: ResultArchive, final_only: bool, reason: str) -> None:
    """An admin's answer for a project over the cap: keep everything, or only the runs marked final (the rest is then
    deleted). The next run does it. The caller commits."""
    _require_admin(actor)
    reason = _reason(reason)
    _lock_now(session, archive)
    if archive.state is not ResultArchiveState.NEEDS_DECISION:
        raise InvalidState("This archive isn't waiting for a decision.")
    if final_only and not any(job.final_run_at for job in _runs(session, archive.project)):
        raise InvalidState("No run is marked final, so there would be nothing to keep.")
    archive.allow_over_cap = True
    archive.final_runs_only = final_only
    archive.state = ResultArchiveState.PENDING
    audit.record(
        session,
        actor,
        AUDIT_DECIDED,
        project=archive.project,
        payload={"final_runs_only": final_only, "bytes": archive.measured_bytes},
        reason=reason,
    )


def remove(session: Session, actor: Actor, *, archive: ResultArchive, reason: str, now: datetime) -> None:
    """Remove an archive for good, for example when the team asks. Nobody can open its files from now on, and
    the worker deletes them (`purge_removed`). Before its files were moved this only cancels it, and the project's files
    are deleted on their date. The caller commits."""
    _require_admin(actor)
    reason = _reason(reason)
    _lock_now(session, archive)
    if archive.state is ResultArchiveState.REMOVED:
        raise InvalidState("This archive is already removed.")
    removed = _files(session, archive)
    session.execute(sa.delete(ResultArchiveFile).where(ResultArchiveFile.archive_id == archive.id))
    archive.state = ResultArchiveState.REMOVED
    archive.removed_at = now
    audit.record(
        session,
        actor,
        AUDIT_REMOVED,
        project=archive.project,
        payload={"objects": len(removed), "bytes": sum(item.size_bytes for item in removed)},
        reason=reason,
    )
