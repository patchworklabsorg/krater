"""Deleting the images that nothing needs any more (docs/compute/images.md, "Deleting images"): SIFs, and the layers of
the copies that Docker machines pull. The SIFs built from a team's definition file (`krater.compute.definition_build`)
and those that the team uploaded (`krater.compute.sif_upload`) are among them.

Four things leave one behind: a finished project, whose images go with its other compute files
(`krater.services.compute_watch.delete_due_files`), a definition build that no new job can run (`release_builds`), an
upload that the team deleted, and a try that stored a file, or a part of it, and then failed.

A ready image must never lack its files: a machine would be rented for it. So the database always goes first. `release`
ends a finished project's images, `release_builds` the builds that nobody can run, and each is committed. Only then
does `delete_unused` delete the files that no ready image uses, and that no machine is still getting (`_on_the_way`),
which is also how leftovers go. A stop in between leaves
files that the next run finds, never a ready image without its file.
"""

from __future__ import annotations

import logging
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import definition_build, image_copy, sif_upload
from krater.compute.image_import import IMAGES_PREFIX, project_prefix, sif_folder
from krater.models import (
    ComputeJob,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
    ImageImport,
    PartnerAssignment,
    SifUpload,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.definition_file import BUILD_FAILED, BUILD_READY, DEFINITION_REVOKED
from krater.models.image_import import FILES_DELETED, IMPORT_FAILED, IMPORT_PENDING
from krater.models.sif_upload import ENDED_SIF_STATES, OPEN_SIF_STATES, SIF_DELETED
from krater.storage import ObjectStore, StorageError
from krater.storage.types import ListedObject, MultipartUpload

logger = logging.getLogger(__name__)

#: `error` of a definition build whose file went with its finished project's. Only an admin can make it again.
BUILD_DELETED = "The project finished, so Krater deleted this file. An admin can build the version again."

#: The same, for one of a project that goes on (`release_builds`).
BUILD_REVOKED = "The version's approval was revoked, so Krater deleted this file."
BUILD_REPLACED = "A newer build of this version is ready, so Krater deleted this file."


@dataclass
class Deleted:
    objects: int = 0
    bytes: int = 0
    #: The first storage error. The next run tries again.
    error: StorageError | None = None


@dataclass
class _Found:
    files: list[ListedObject] = field(default_factory=list)
    uploads: list[MultipartUpload] = field(default_factory=list)


#: Locks one folder until the next commit, so nothing in it can become a ready image's meanwhile, and says which of its
#: keys to keep. None: a try may be storing files there now, so leave all of it alone.
type _Keep = Callable[[], set[str] | None]


def _needed(session: Session, row: ImageImport | ImageCopy | DefinitionBuild | SifUpload) -> bool:
    """Whether a finished project's image must keep its files for now. The one place for such reasons: a SIF that waits
    for its archive in Stash (issue #148) belongs here. The caller holds the row's lock, which a new job needs too
    (`image_import.request_row`, `sif_upload.for_job`), so the answer stays true until it commits. The scheduler also
    reads the team's own SIF again before it rents (`Scheduler._own_sif_refused`)."""
    if isinstance(row, DefinitionBuild):
        column = ComputeJob.definition_build_id
    elif isinstance(row, SifUpload):
        column = ComputeJob.sif_upload_id
    else:
        column = ComputeJob.image_import_id if isinstance(row, ImageImport) else ComputeJob.image_copy_id
    return session.scalar(sa.select(sa.exists().where(column == row.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))))


def release(session: Session, project_id: uuid.UUID, *, now: datetime) -> int:
    """End a finished project's images, so that `delete_unused` takes their files, and the ones still waiting to be
    made. Returns how many must stay for now. A SIF's `sif_key` stays until that file is really gone. The state is
    "failed", so a later job makes the image again, and the scheduler doesn't (`image_import.rebuild_lost` is for
    ready ones); `sif_sha256` stays, to say what earlier jobs ran. The caller commits before it deletes anything."""
    kept = 0
    for model in (ImageImport, ImageCopy):
        for row in session.scalars(
            sa.select(model)
            .where(model.project_id == project_id, model.state != IMPORT_FAILED)
            .order_by(model.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all():
            if _needed(session, row):
                kept += 1
                continue
            row.state, row.error, row.no_room = IMPORT_FAILED, FILES_DELETED, False
            row.finished_at, row.next_try_at = now, None
            if isinstance(row, ImageImport):
                row.retried_at = None
            else:
                row.manifests = row.blobs = None
    kept += _release_builds(session, project_id, now=now)
    kept += _release_uploads(session, project_id, now=now)
    session.flush()
    return kept


def _release_builds(session: Session, project_id: uuid.UUID, *, now: datetime) -> int:
    """`release`, for the builds of the project's definition files. An open one ends too, and its ticket with it."""
    kept = 0
    definition_build.lock_project(session, project_id)
    for build in session.scalars(
        _builds(project_id)
        .where(DefinitionBuild.state != BUILD_FAILED)
        .order_by(DefinitionBuild.id)
        .with_for_update(of=DefinitionBuild)
        .execution_options(populate_existing=True)
    ).all():
        if _needed(session, build):
            kept += 1
            continue
        definition_build.fail(build, BUILD_DELETED, builder=definition_build.get_builder(), now=now)
        build.sif_key = None
    return kept


def _release_uploads(session: Session, project_id: uuid.UUID, *, now: datetime) -> int:
    """`release`, for what the team uploaded. One that isn't finished ends too. It takes the project's lock itself."""
    kept = 0
    definition_build.lock_project(session, project_id)
    for upload in session.scalars(
        sa.select(SifUpload)
        .where(SifUpload.project_id == project_id, SifUpload.state.not_in(ENDED_SIF_STATES))
        .order_by(SifUpload.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all():
        if _needed(session, upload):
            kept += 1
        else:
            sif_upload.end(upload, SIF_DELETED, sif_upload.DELETED_WITH_PROJECT, now=now)
    return kept


def release_builds(session: Session, *, now: datetime) -> int:
    """End the ready builds that no new job can run, in projects that go on: those of a revoked version, and those with
    a newer ready build of the same version (`definition_files.build_for_job` takes the newest). They count against the
    project's quota, and nobody can delete one by hand. One that an unfinished job runs stays until that job ends.
    Returns how many it ended. Commits after each, before `delete_unused` deletes the files."""
    newer = sa.orm.aliased(DefinitionBuild)
    replaced = sa.exists().where(
        newer.definition_id == DefinitionBuild.definition_id,
        newer.state == BUILD_READY,
        sa.tuple_(newer.finished_at, newer.id) > sa.tuple_(DefinitionBuild.finished_at, DefinitionBuild.id),
    )
    ended = (
        sa.select(DefinitionBuild.id, DefinitionFile.project_id)
        .join(DefinitionFile)
        .where(DefinitionBuild.state == BUILD_READY, sa.or_(DefinitionFile.state == DEFINITION_REVOKED, replaced))
        .order_by(DefinitionFile.project_id, DefinitionBuild.id)
    )
    released = 0
    for build_id, project_id in session.execute(ended).all():
        definition_build.lock_project(session, project_id)
        # A job that is being submitted on it holds the build's lock (`definition_files.build_for_job`): the next run.
        build = session.scalar(
            sa.select(DefinitionBuild)
            .where(DefinitionBuild.id == build_id, DefinitionBuild.state == BUILD_READY)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if build is not None and not _needed(session, build):
            why = BUILD_REVOKED if build.definition.state == DEFINITION_REVOKED else BUILD_REPLACED
            definition_build.fail(build, why, builder=definition_build.get_builder(), now=now)
            build.sif_key = None
            released += 1
        session.commit()
    return released


def _builds(project_id: uuid.UUID) -> sa.Select[tuple[DefinitionBuild]]:
    return sa.select(DefinitionBuild).join(DefinitionFile).where(DefinitionFile.project_id == project_id)


def delete_unused(session: Session, store: ObjectStore, *, project_id: uuid.UUID | None = None) -> Deleted:
    """Delete each stored SIF and layer that no ready image uses, and abort each unfinished upload of one, for one
    project or for all. `store` is the one for images (`get_job_image_store`). Anything under `images/` that is in none
    of `_folders` is not touched. Commits after each folder.

    It holds a lock while it calls the storage, so it uses short timeouts, and one error ends each of its two passes: a
    store that is down would hold up every folder's lock in turn. The second pass runs all the same: if the
    store is down, its listing fails, with no lock held. The order is random, so a file that never goes can't keep the
    same others waiting."""
    gone = Deleted()
    store = store.quick()
    try:
        _delete_ended_sifs(session, store, project_id, gone)
    except StorageError as exc:
        logger.warning("krater.image_cleanup: couldn't delete the SIF of an ended import")
        session.commit()
        gone.error = exc  # it may be that one file, so the folders get their turn
    folders = _folders(session, project_id)
    if not folders:
        return gone
    prefix = IMAGES_PREFIX if project_id is None else project_prefix(project_id)
    # Listed before any lock: a file stored after this isn't in the list, so it can't be deleted by mistake.
    found: dict[str, _Found] = {}
    try:
        for item in store.list_prefix(prefix):
            found.setdefault(_folder(item.key), _Found()).files.append(item)
        for upload in store.list_multipart_uploads(prefix):
            found.setdefault(_folder(upload.key), _Found()).uploads.append(upload)
    except StorageError as exc:
        gone.error = gone.error or exc
        return gone
    shared = sorted(found.keys() & folders.keys())
    for folder in random.sample(shared, len(shared)):
        keep = folders[folder]()
        failed = False
        try:
            if keep is not None:
                keep |= _on_the_way(session)
                for item in found[folder].files:
                    if item.key not in keep:
                        store.delete(item.key)
                        gone.objects += 1
                        gone.bytes += item.size_bytes
                for upload in found[folder].uploads:
                    store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
        except StorageError as exc:
            logger.warning("krater.image_cleanup: couldn't delete all unused files in %s", folder)
            gone.error, failed = gone.error or exc, True
        session.commit()
        if failed:
            break
    return gone


def _delete_ended_sifs(session: Session, store: ObjectStore, project_id: uuid.UUID | None, gone: Deleted) -> None:
    """Delete the file that each failed import still names, wherever it is: it may not be in the import's folder, and
    then no listing leads to it. The name goes only after the file, so the next run finds what this one couldn't
    delete."""
    ended = sa.select(ImageImport.id).where(ImageImport.state == IMPORT_FAILED, ImageImport.sif_key.is_not(None))
    if project_id is not None:
        ended = ended.where(ImageImport.project_id == project_id)
    for import_id in session.scalars(ended.order_by(sa.func.random())).all():
        row = session.get(ImageImport, import_id, with_for_update=True, populate_existing=True)
        if row.state == IMPORT_FAILED and row.sif_key is not None and row.sif_key not in _on_the_way(session):
            stored = store.head(row.sif_key)
            if stored is not None:
                store.delete(row.sif_key)
                gone.objects += 1
                gone.bytes += stored.size_bytes
            row.sif_key = None
        session.commit()


def _folders(session: Session, project_id: uuid.UUID | None) -> dict[str, _Keep]:
    """The folders this module cleans. A new kind of file under `images/` gets its folders here, and its rows in
    `release`."""
    imports = sa.select(ImageImport.id, ImageImport.project_id, ImageImport.source_digest)
    copied = sa.select(ImageCopy.project_id).distinct()
    defined = sa.select(DefinitionFile.project_id).distinct()
    uploaded = sa.select(SifUpload)
    if project_id is not None:
        imports = imports.where(ImageImport.project_id == project_id)
        copied = copied.where(ImageCopy.project_id == project_id)
        defined = defined.where(DefinitionFile.project_id == project_id)
        uploaded = uploaded.where(SifUpload.project_id == project_id)
    folders: dict[str, _Keep] = {
        sif_folder(row.project_id, row.source_digest): partial(_keep_sif, session, row.id)
        for row in session.execute(imports)
    }
    folders |= {image_copy.blobs_prefix(each): partial(_keep_blobs, session, each) for each in session.scalars(copied)}
    folders |= {sif_upload.folder(each): partial(_keep_upload, session, each.id) for each in session.scalars(uploaded)}
    return folders | {
        definition_build.folder(each): partial(_keep_built, session, each) for each in session.scalars(defined)
    }


def _keep_sif(session: Session, import_id: uuid.UUID) -> set[str] | None:
    row = session.get(ImageImport, import_id, with_for_update=True, populate_existing=True)
    if row.state == IMPORT_PENDING:
        return None
    return {row.sif_key} if row.ready else set()


def _keep_blobs(session: Session, project_id: uuid.UUID) -> set[str] | None:
    """All of a project's copies share one folder. A copy that starts after this finds its layers gone, or fails its
    last check and is tried again (`image_copy._copy`)."""
    used = image_copy.used_blobs(session, project_id)
    pending = sa.exists().where(ImageCopy.project_id == project_id, ImageCopy.state == IMPORT_PENDING)
    return None if session.scalar(sa.select(pending)) else used


def _keep_built(session: Session, project_id: uuid.UUID) -> set[str] | None:
    """All builds of a project share one folder. The project's lock stops a new build, and the upload of an open one."""
    definition_build.lock_project(session, project_id)
    builds = session.scalars(_builds(project_id).execution_options(populate_existing=True)).all()
    return None if any(build.open for build in builds) else {build.sif_key for build in builds if build.ready}


def _keep_upload(session: Session, upload_id: uuid.UUID) -> set[str] | None:
    upload = session.get(SifUpload, upload_id, with_for_update=True, populate_existing=True)
    if upload.state in OPEN_SIF_STATES:
        return None
    return {upload.sif_key} if upload.ready else set()


def _on_the_way(session: Session) -> set[str]:
    """The SIFs that a machine may still download. Once Krater signs a stored SIF, no image names the unsigned file any
    more (`image_scan.ImageScans._sign`), and a job that started before still needs it."""
    key = PartnerAssignment.launch["sif_key"].astext
    return set(session.scalars(sa.select(key).where(PartnerAssignment.ended_at.is_(None), key.is_not(None))))


def _folder(key: str) -> str:
    return key[: key.rfind("/") + 1]
