"""What the worker watches outside the database for admins: the provider account's credit, how much of Krater's
storage each project uses, and deleting a finished project's files on the date it was given.

**Credit.** Every hour the worker asks the provider for the account's credit (`record_credit`); admins see it on
`/admin/compute/overview`, and `krater.services.ops_alerts` alerts when it falls under the low credit alert
(`ComputeSettings.credit_alert_cents`, off by default).

**Storage use.** Every hour the worker lists both buckets (`record_storage`): each project's checkpoints and outputs,
the images its jobs run from (unless they have a storage service of their own), and the images (screenshots, gallery)
that share the same store. These are stored bytes. Members are charged for the first against their quota, not for the
second, which they can't delete. The store's disk use is higher: SeaweedFS frees a deleted file's space only when it
compacts a volume. `KRATER_COMPUTE_STORE_CAPACITY_GB` (0 = unknown, the default) says how big the store is, for the
overview and the "storage nearly full" alert.

**Finished projects' files.** When a project is completed or withdrawn it gets a date (`schedule_file_deletion`):
`ComputeSettings.finished_files_days` after it finished, fixed then, and posted in its channel with the archive notice
while the channel is still open. On that date the worker deletes everything under the project's prefix in the compute
bucket, and the images its jobs ran from (`delete_due_files`). Never for a project with no date (one that finished
before this existed, or while the setting was 0), and never for one that isn't completed or withdrawn any more. A
completed project with a `ResultArchive` waits until its results are moved to the staff archive. Screenshots are never
deleted: the gallery and the proposals use them.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import image_cleanup, image_import
from krater.models import (
    ComputeJob,
    ImageCopy,
    ImageImport,
    Project,
    ProjectStatus,
    ProviderAccount,
    ResultArchive,
    StorageUsage,
)
from krater.services import audit, compute_settings, result_archive
from krater.storage import ObjectStore, StorageError
from krater.storage.types import ListedObject

logger = logging.getLogger(__name__)

AUDIT_FILES_DELETED = "compute_files_deleted"
#: The store is "nearly full" from this share of its capacity.
STORE_ALERT_PERCENT = 80
#: Usage scopes that aren't one project's.
SCOPE_IMAGES = "images"
SCOPE_COMPUTE_OTHER = "compute-other"
#: The scope of the images one project's jobs run from is this and the project's id.
SCOPE_JOB_IMAGES = "job-images:"
MICROUSD_PER_USD = 1_000_000
_FINISHED = (ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN)


# -- Credit --------------------------------------------------------------------------------------------------------


def record_credit(session: Session, provider: str, credit_usd: Decimal | None, *, now: datetime) -> None:
    """Keep the provider's latest reported credit. `None` (the provider didn't say) keeps the last reading. The caller
    commits."""
    if credit_usd is None:
        return
    microusd = int((credit_usd * MICROUSD_PER_USD).to_integral_value())
    row = session.get(ProviderAccount, provider)
    if row is None:
        session.add(ProviderAccount(provider=provider, credit_microusd=microusd, observed_at=now))
    else:
        row.credit_microusd, row.observed_at = microusd, now
    session.flush()


def latest_credit(session: Session, provider: str | None = None) -> ProviderAccount | None:
    """`provider`'s latest credit reading, or with `None` the newest of any provider's (the admin overview)."""
    if provider is not None:
        return session.get(ProviderAccount, provider)
    return session.scalar(sa.select(ProviderAccount).order_by(ProviderAccount.observed_at.desc()).limit(1))


# -- Storage use ---------------------------------------------------------------------------------------------------


def record_storage(
    session: Session,
    compute_store: ObjectStore,
    image_store: ObjectStore | None,
    job_image_store: ObjectStore | None = None,
    *,
    now: datetime,
) -> int:
    """Count every object in the compute bucket by project, the images its jobs run from apart, and the image bucket as
    one scope, replacing the last count. `job_image_store` is the bucket of the images jobs run from, when it isn't the
    compute bucket. Returns the total bytes. The caller commits."""
    known = set(session.scalars(sa.select(Project.id)))
    image_owner = image_import.project_finder(session)
    counts: dict[str, list] = {}  # scope -> [project_id, bytes, objects]

    def add(scope: str, project_id: uuid.UUID | None, size: int) -> None:
        entry = counts.setdefault(scope, [project_id, 0, 0])
        entry[1] += size
        entry[2] += 1

    def add_job_image(item: ListedObject) -> None:
        owner = image_owner(item.key)
        add(f"{SCOPE_JOB_IMAGES}{owner}" if owner else SCOPE_COMPUTE_OTHER, owner, item.size_bytes)

    for item in compute_store.list_prefix(""):
        parts = item.key.split("/")
        project_id = None
        if len(parts) > 2 and parts[0] == "projects":
            try:
                project_id = uuid.UUID(parts[1])
            except ValueError:
                project_id = None
        if project_id is not None and project_id in known:
            add(f"project:{project_id}", project_id, item.size_bytes)
        else:
            add_job_image(item)
    if image_store is not None:
        for item in image_store.list_prefix(""):
            add(SCOPE_IMAGES, None, item.size_bytes)
    if job_image_store is not None:
        for item in job_image_store.list_prefix(""):
            add_job_image(item)

    session.execute(sa.delete(StorageUsage))
    for scope, (project_id, size, objects) in counts.items():
        session.add(StorageUsage(scope=scope, project_id=project_id, bytes=size, objects=objects, observed_at=now))
    session.flush()
    return sum(entry[1] for entry in counts.values())


def storage_by_project(session: Session) -> dict[uuid.UUID, int]:
    """Each project's stored bytes, the images its jobs run from included."""
    return _stored_bytes(session, StorageUsage.project_id.isnot(None))


def job_images_by_project(session: Session) -> dict[uuid.UUID, int]:
    """The part of `storage_by_project` that is images its jobs run from."""
    return _stored_bytes(session, StorageUsage.scope.startswith(SCOPE_JOB_IMAGES))


def _stored_bytes(session: Session, where: sa.ColumnElement[bool]) -> dict[uuid.UUID, int]:
    rows = session.execute(
        sa.select(StorageUsage.project_id, sa.func.sum(StorageUsage.bytes))
        .where(where)
        .group_by(StorageUsage.project_id)
    )
    return {project_id: int(size) for project_id, size in rows}


def storage_totals(session: Session) -> tuple[int, int, datetime | None]:
    """(all bytes, image bytes, when counted) from the last count."""
    rows = session.scalars(sa.select(StorageUsage)).all()
    total = sum(row.bytes for row in rows)
    images = sum(row.bytes for row in rows if row.scope == SCOPE_IMAGES)
    observed = max((row.observed_at for row in rows), default=None)
    return total, images, observed


# -- Finished projects' files --------------------------------------------------------------------------------------


def schedule_file_deletion(session: Session, project: Project, *, finished_at: datetime) -> None:
    """Give a project that just finished its file deletion date, from the setting now. 0 days: none, its files are
    kept. The caller sets `finished_at` and commits."""
    days = compute_settings.org_limits(session).finished_files_days
    project.files_delete_on = finished_at + timedelta(days=days) if days > 0 else None


def has_compute_files(session: Session, project: Project) -> bool:
    """Whether the project ever ran compute, so its notices mention its files."""
    return (
        session.scalar(sa.select(sa.func.count()).select_from(ComputeJob).where(ComputeJob.project_id == project.id))
        > 0
    )


def has_job_images(session: Session, project: Project) -> bool:
    """Whether Krater made, or was asked to make, an image for the project's jobs, so its notices mention them."""
    asked = [sa.exists().where(model.project_id == project.id) for model in (ImageImport, ImageCopy)]
    return session.scalar(sa.select(sa.or_(*asked)))


def _due(now: datetime) -> sa.ColumnElement[bool]:
    return sa.and_(
        Project.status.in_(_FINISHED),
        Project.files_delete_on.isnot(None),
        Project.files_delete_on <= now,
        Project.files_deleted_at.is_(None),
        # Its results are moved to the staff archive first (`krater.services.result_archive`).
        ~sa.exists().where(ResultArchive.project_id == Project.id, ResultArchive.state.in_(result_archive.UNFINISHED)),
    )


def delete_due_files(
    session: Session, store: ObjectStore, job_image_store: ObjectStore, *, now: datetime
) -> list[uuid.UUID]:
    """Delete the checkpoints, outputs, logs, workspaces and job images of every finished project whose date has
    come, and any upload of theirs left unfinished. Commits after each project, and one storage error leaves the
    others to be done; it is raised at the end, and the failed project is tried again on the next run. A project with
    an image that must stay for now (`image_cleanup.release`) isn't done either: the next runs delete the rest."""
    done, failed = [], None
    for project_id in session.scalars(sa.select(Project.id).where(_due(now))).all():
        try:
            if _delete_files(session, store, job_image_store, project_id, now=now):
                done.append(project_id)
        except StorageError as exc:
            logger.warning("krater.compute: couldn't delete all files of finished project %s", project_id)
            failed = failed or exc
    if failed is not None:
        raise failed
    return done


def _delete_files(
    session: Session, store: ObjectStore, job_image_store: ObjectStore, project_id: uuid.UUID, *, now: datetime
) -> bool:
    """Delete one project's files, and whether that is all of them."""
    # Asked again under the lock: the projects before this one can take long, and it may be active again.
    project = session.scalar(
        sa.select(Project)
        .where(Project.id == project_id, _due(now))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if project is None:
        session.commit()
        return False
    kept = image_cleanup.release(session, project_id, now=now)
    session.commit()  # before any file goes, so no ready image lacks its files

    objects = size = 0
    error: StorageError | None = None
    prefix = f"projects/{project_id}/"
    try:
        for item in store.list_prefix(prefix):
            store.delete(item.key)
            objects += 1
            size += item.size_bytes
        for upload in store.list_multipart_uploads(prefix):
            store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
    except StorageError as exc:
        error = exc
    images = image_cleanup.delete_unused(session, job_image_store, project_id=project_id)
    error = error or images.error

    finished = error is None and not kept
    if finished:
        project.files_deleted_at = now
        session.execute(sa.delete(StorageUsage).where(StorageUsage.project_id == project_id))
    if finished or objects or images.objects:
        audit.record(
            session,
            None,
            AUDIT_FILES_DELETED,
            project=project,
            payload={
                "objects": objects + images.objects,
                "bytes": size + images.bytes,
                "image_objects": images.objects,
                "image_bytes": images.bytes,
                "delete_on": project.files_delete_on.isoformat(),
            },
        )
    session.commit()
    logger.info(
        "krater.compute: deleted %d files and %d image files of finished project %s; %d images stay for now",
        *(objects, images.objects, project_id, kept),
    )
    if error is not None:
        raise error
    return finished
