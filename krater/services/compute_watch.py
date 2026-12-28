"""What the worker watches outside the database for admins: the provider account's credit, how much of Krater's
storage each project uses, whether that storage still takes writes, and deleting a finished project's files on the date
it was given.

**Credit.** Every hour the worker asks the provider for the account's credit (`record_credit`); admins see it on
`/admin/compute/overview`, and `krater.services.ops_alerts` alerts when it falls under the low credit alert
(`ComputeSettings.credit_alert_cents`, off by default).

**Storage use.** Every hour the worker lists both buckets (`record_storage`): each project's checkpoints and outputs,
the images its jobs run from, and the images (screenshots, gallery) that share the same store. These are stored bytes.
Members are charged for the first against their quota, not for the second, which they can't delete. The store's disk use
is higher: SeaweedFS frees a deleted file's space only when it compacts a volume. `KRATER_COMPUTE_STORE_CAPACITY_GB` (0
= unknown, the default) says how big the store is, for the overview and the "storage nearly full" alert. For a compute
store on a service of its own that is `KRATER_COMPUTE_S3_CAPACITY_GB`.

**Storage writes.** The count can't tell that the store is full. SeaweedFS gives each bucket volumes of its own out of
one limit, so with none left a bucket refuses every upload while the stored bytes are far under that limit (krater#227:
at 75%). So every five minutes the worker writes a small object to each bucket and deletes it again (`failed_writes`).
This needs only the S3 address and login Krater has, also for a hosted bucket, and sees every cause: no free volume, a
full disk, a refused login, a store that is down.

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
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import net_errors
from krater.compute import clusters, image_cleanup, image_import
from krater.config import Settings, get_settings
from krater.models import (
    ComputeClusterState,
    ComputeEvent,
    ComputeJob,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
    ImageImport,
    Project,
    ProjectStatus,
    ProviderAccount,
    ResultArchive,
    SifUpload,
    StorageUsage,
)
from krater.models.definition_file import BUILD_FAILED
from krater.models.image_import import IMPORT_FAILED
from krater.models.sif_upload import ENDED_SIF_STATES
from krater.services import audit, compute_settings, result_archive
from krater.storage import ObjectStore, StorageError, places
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
#: What `failed_writes` writes. Not empty: SeaweedFS keeps an empty object without a volume, so a full store takes it.
WRITE_CHECK_KEY = "write-check"
WRITE_CHECK_CONTENT = b"Krater writes this to see that the storage takes uploads, and deletes it.\n"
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
    job_images_apart: bool = False,
    now: datetime,
) -> int:
    """Count every object in the compute bucket by project, the images its jobs run from apart, and the image bucket as
    one scope, replacing the last count. `job_image_store` is the bucket of the images jobs run from, when it isn't the
    compute bucket. With `job_images_apart` it is a service of its own: its images count for their projects, but not in
    the total, and when it doesn't answer their last count stays. Returns the total bytes in the main store. The caller
    commits."""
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
        elif job_images_apart and item.key.startswith(image_import.IMAGES_PREFIX):
            # From before the images moved: they take space here still, and are counted for their projects there.
            add(SCOPE_COMPUTE_OTHER, None, item.size_bytes)
        else:
            add_job_image(item)
    if image_store is not None:
        for item in image_store.list_prefix(""):
            add(SCOPE_IMAGES, None, item.size_bytes)
    total = sum(entry[1] for entry in counts.values())
    outdated = sa.delete(StorageUsage)
    if job_image_store is not None and job_images_apart:
        try:
            for item in job_image_store.list_prefix(image_import.IMAGES_PREFIX):
                if image_owner(item.key) is not None:
                    add_job_image(item)
        except StorageError:
            logger.warning("krater.compute: couldn't count the images in their own store")
            counts = {scope: entry for scope, entry in counts.items() if not scope.startswith(SCOPE_JOB_IMAGES)}
            outdated = outdated.where(~StorageUsage.scope.startswith(SCOPE_JOB_IMAGES))
    elif job_image_store is not None:
        # Not the whole bucket: it can be the one that the compute files are moving from.
        for item in job_image_store.list_prefix(image_import.IMAGES_PREFIX):
            add_job_image(item)
        total = sum(entry[1] for entry in counts.values())

    session.execute(outdated)
    for scope, (project_id, size, objects) in counts.items():
        session.add(StorageUsage(scope=scope, project_id=project_id, bytes=size, objects=objects, observed_at=now))
    session.flush()
    return total


def failed_writes(stores: Mapping[str, ObjectStore]) -> str | None:
    """Write a small object to each of `stores` (what is kept there -> its bucket) and delete it. `None` when all of
    them took it, else which didn't and why. Each bucket is tried: one can refuse while the others work."""
    failed = []
    for name, store in stores.items():
        try:
            quick = store.quick()
            quick.put_bytes(WRITE_CHECK_KEY, WRITE_CHECK_CONTENT, content_type="text/plain")
            quick.delete(WRITE_CHECK_KEY)
        except Exception as exc:  # a check that breaks has not seen the storage work
            logger.warning("krater.compute: the storage for %s failed its write check", name, exc_info=True)
            failed.append(f"{name}: {net_errors.describe(exc, limit=500)}")
    return "; ".join(failed) or None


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


def storage_totals(session: Session, settings: Settings | None = None) -> tuple[int, int, datetime | None]:
    """(all bytes in the compute store's space, image bytes, when counted) from the last count. Job images and pictures
    on a service of their own take no space from it."""
    settings = settings or get_settings()
    rows = session.scalars(sa.select(StorageUsage)).all()
    job_images_apart, pictures_apart = (places.apart(settings, store) for store in (places.IMAGES, places.GALLERY))
    total = sum(
        row.bytes
        for row in rows
        if not (job_images_apart and row.scope.startswith(SCOPE_JOB_IMAGES))
        and not (pictures_apart and row.scope == SCOPE_IMAGES)
    )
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
    asked.append(
        sa.exists().where(DefinitionBuild.definition_id == DefinitionFile.id, DefinitionFile.project_id == project.id)
    )
    asked.append(sa.exists().where(SifUpload.project_id == project.id))
    return session.scalar(sa.select(sa.or_(*asked)))


def _due(now: datetime) -> sa.ColumnElement[bool]:
    return sa.and_(
        Project.status.in_(_FINISHED),
        Project.files_delete_on.isnot(None),
        Project.files_delete_on <= now,
        # Its images can be left after the rest: the release before `image_cleanup` deleted only the rest.
        sa.or_(
            Project.files_deleted_at.is_(None),
            *(
                sa.exists().where(model.project_id == Project.id, model.state != IMPORT_FAILED)
                for model in (ImageImport, ImageCopy)
            ),
            # The same after a rollback to a release that knows no uploads or builds, and back.
            sa.exists().where(SifUpload.project_id == Project.id, SifUpload.state.not_in(ENDED_SIF_STATES)),
            sa.exists().where(
                DefinitionBuild.definition_id == DefinitionFile.id,
                DefinitionFile.project_id == Project.id,
                DefinitionBuild.state != BUILD_FAILED,
            ),
        ),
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
    done: list[uuid.UUID] = []
    failed: StorageError | None = None
    images_down: StorageError | None = None
    # In no fixed order, so a file that never goes can't keep the same other projects' images waiting.
    for project_id in session.scalars(sa.select(Project.id).where(_due(now)).order_by(sa.func.random())).all():
        finished, error, images_down = _delete_files(
            session, store, job_image_store, project_id, images_down=images_down, now=now
        )
        if finished:
            done.append(project_id)
        if error is not None:
            logger.warning("krater.compute: couldn't delete all files of finished project %s", project_id)
            failed = failed or error
    if failed is not None:
        raise failed
    return done


def _delete_files(
    session: Session,
    store: ObjectStore,
    job_image_store: ObjectStore,
    project_id: uuid.UUID,
    *,
    images_down: StorageError | None,
    now: datetime,
) -> tuple[bool, StorageError | None, StorageError | None]:
    """Delete one project's files: whether that is all of them, the first error, and the images' store's error. With
    `images_down` (it failed for an earlier project) that store isn't asked again in this run."""
    _cancel_queued(session, project_id, now=now)
    project = _lock_due(session, project_id, now=now)
    if project is None:
        session.commit()
        return False, None, images_down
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
    images = image_cleanup.Deleted(error=images_down)
    if images_down is None:
        images = image_cleanup.delete_unused(session, job_image_store, project_id=project_id)
    error = error or images.error

    finished = error is None and not kept
    if finished:
        project.files_deleted_at = project.files_deleted_at or now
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
    return finished, error, images.error


def _lock_due(session: Session, project_id: uuid.UUID, *, now: datetime) -> Project | None:
    """The project, locked, if it is still due: the projects before it can take long, and it may be active again."""
    return session.scalar(
        sa.select(Project)
        .where(Project.id == project_id, _due(now))
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _cancel_queued(session: Session, project_id: uuid.UUID, *, now: datetime) -> None:
    """End a due project's queued jobs, as the scheduler's next pass would. With their provider off there is no such
    pass, and they would keep their images for ever.

    The jobs' locks come before the project's, as in the scheduler. So a job it is starting now is either active when
    this has the lock, and then it keeps its image, or never starts. Commits, so that no job is locked when `release`
    asks for the images: an import that ends holds its image's lock when it asks for the jobs' (`image_import.run_one`).
    After a stop here the project is still due, and the next run does the rest."""
    # A cluster ends as a whole, also when only the machine that replaces a lost one is queued.
    for cluster_id in session.scalars(
        sa.select(ComputeJob.cluster_id)
        .where(
            ComputeJob.project_id == project_id,
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.cluster_id.is_not(None),
        )
        .distinct()
    ).all():
        cluster = clusters.lock(session, cluster_id)
        project = _lock_due(session, project_id, now=now)
        if project is not None and not cluster.is_final:
            reason = f"The project is {project.status.value}."
            clusters.end(session, cluster, ComputeClusterState.CANCELLED, reason, now=now)
        session.commit()
    waiting = session.scalars(
        sa.select(ComputeJob)
        .where(
            ComputeJob.project_id == project_id,
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.cluster_id.is_(None),
        )
        .order_by(ComputeJob.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    project = _lock_due(session, project_id, now=now) if waiting else None
    if project is not None:
        for job in waiting:
            job.state, job.state_reason = ComputeJobState.CANCELLED, f"The project is {project.status.value}."
            job.ended_at, job.hold_cents = now, 0
            message = "Cancelled: the project can't launch any more."
            session.add(ComputeEvent(job_id=job.id, kind="cancelled", message=message, payload={}, at=now))
    session.commit()
