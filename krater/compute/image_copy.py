"""Patchwork's private copy of a job's Docker image (docs/compute/images.md, "Private pulls").

With `KRATER_COMPUTE_IMAGE_IMPORTS` on, a job on a provider that pulls Docker images (Vast, Lambda) gets an `ImageCopy`
for its project and digest (`request`). The worker (`run_next`, in the `image_import` task) fetches exactly what
`docker pull` on a linux/amd64 machine would (the index if there is one, the amd64 manifest, its attestations, and
their blobs) through `krater.registry`, which refuses internal hosts on every redirect. Every byte is checked against
its digest and stored under the project's own prefix (`blob_key`): a project's images share their layers, and no
project ever reaches another's.

The job's machine pulls the copy from Krater (`krater.web.routers.image_registry`) with a login of its own
(`krater.compute.pull_login`). Tries, waits, the privacy check and the room check are `krater.compute.image_import`'s.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import image_import
from krater.compute.image_room import Room, room_for
from krater.config import Settings
from krater.models import ComputeInstance, ComputeJob, ImageCopy, ImageImport
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import Registry, parse_reference
from krater.storage import ObjectStore, StorageError

logger = logging.getLogger(__name__)

#: The longest one copy may take, and what a small one gets. Copies are made one at a time, so a registry that sends
#: more slowly than `SLOWEST_BYTES_PER_SECOND` doesn't get to hold up every other project's for hours.
TIMEOUT_SECONDS = image_import.TOOL_TIMEOUT_SECONDS
SHORTEST_TIMEOUT_SECONDS = 10 * 60
SLOWEST_BYTES_PER_SECOND = 10**6

#: `destroy_reason` of a machine that didn't get its image from Krater. Krater's fault, so it isn't held against the
#: machine's host or the job.
COPY_REFUSED = "Krater's registry didn't give it its image"
#: So many machines in a row that couldn't get one copy end it, and its jobs: something is wrong with what Krater
#: stored. A new job makes a new copy.
MAX_REFUSALS = 3
NOT_PULLED = f"{MAX_REFUSALS} machines in a row couldn't get it from Krater."
#: Machines of two projects that couldn't get their images, with none that did since, mean the registry itself is
#: broken: two if Krater saw itself fail, four if it didn't, since a host's own network can fail too. Krater then rents
#: no machine that needs a copy for `FAULT_PAUSE`, and after that one at a time until one gets its image.
FAULT_PROJECTS = 2
FAULT_SEEN = 2
FAULT_MACHINES = 4
FAULT_PAUSE = timedelta(minutes=30)
FAULT_WINDOW = timedelta(hours=24)


def blob_key(project_id: uuid.UUID, digest: str) -> str:
    return f"{blobs_prefix(project_id)}{digest.removeprefix('sha256:')}"


def blobs_prefix(project_id: uuid.UUID) -> str:
    return f"{image_import.project_prefix(project_id)}blobs/"


def registry_host(settings: Settings) -> str:
    """The registry's name as Docker writes it: where machines reach Krater, with no path."""
    return settings.compute_image_registry_host or urlsplit(settings.compute_runner_url or settings.base_url).netloc


def pull_hosts(settings: Settings) -> set[str]:
    """The hosts a machine talks to for its image, as they stand in Docker's errors: Krater's, and the storage's."""
    storage = settings.compute_image_s3_public_endpoint_url or settings.compute_image_s3_endpoint_url
    return {registry_host(settings).lower(), urlsplit(storage or settings.s3_public_endpoint_url).netloc.lower()} - {""}


def reference(copy: ImageCopy, settings: Settings) -> str:
    """What a machine pulls. It names neither the project nor the member's image: the machine's host sees it."""
    return f"{registry_host(settings)}/images/{copy.id.hex}@{copy.source_digest}"


def request(session: Session, project_id: uuid.UUID, image: str, digest: str, *, now: datetime) -> ImageCopy:
    """The project's copy of `digest`, made if there is none; a failed one is tried again (`image_import.request`)."""
    return image_import.request_row(session, ImageCopy, project_id, image, digest, now=now)


def run_next(
    session: Session,
    store: ObjectStore,
    registry: Registry,
    settings: Settings,
    *,
    clock: Callable[[], datetime],
    prepare: Callable[[], None] = lambda: None,
    should_stop: Callable[[], bool] = lambda: False,
    room: Room | None = None,
    scan: Callable[[ImageCopy, bytes], None] | None = None,
) -> ImageCopy | None:
    """Make the oldest pending copy, if any (`image_import.run_one`). When `should_stop`, the copy waits for the next
    worker, which goes on from the layers that are stored. `scan` looks at the stored layers of a manifest before the
    copy is ready (`krater.compute.image_scan.ImageScans.copy`)."""
    room = room or room_for(settings)
    delete_leftovers(session, store)
    return image_import.run_one(
        session,
        ImageCopy,
        ComputeJob.image_copy_id,
        lambda row: _copy(session, row, store, registry, settings, room, should_stop, scan),
        clock=clock,
        prepare=prepare,
    )


def _copy(
    session: Session,
    row: ImageCopy,
    store: ObjectStore,
    registry: Registry,
    settings: Settings,
    room: Room,
    should_stop: Callable[[], bool],
    scan: Callable[[ImageCopy, bytes], None] | None,
) -> dict[str, object]:
    def going() -> None:
        if should_stop():
            raise image_import.ImportStopped

    image_import.require_private(store)
    source = parse_reference(row.source_image).pinned(row.source_digest)
    image = registry.pull_manifests(source)
    image_import.require_size(sum(blob.size for blob in image.blobs), settings)
    # Krater stores a blob only after checking its digest, so one of the right size is the right one.
    needed = [blob for blob in image.blobs if not _stored(store, row.project_id, blob.digest, blob.size)]
    size = sum(blob.size for blob in needed)
    image_import.require_room(session, room, size)
    if row.no_room:  # it has room now: its job doesn't wait for that any more
        row.no_room = False
        session.commit()
    allowed = min(TIMEOUT_SECONDS, SHORTEST_TIMEOUT_SECONDS + size / SLOWEST_BYTES_PER_SECOND)
    deadline = time.monotonic() + allowed
    for blob in needed:
        going()
        image_import.require_disk(blob.size, settings)
        with tempfile.TemporaryDirectory(prefix="krater-copy-", dir=settings.compute_image_work_dir or None) as work:
            path = os.path.join(work, "blob")
            registry.download_blob(source, blob, path, deadline=deadline, going=going)
            image_import.require_private(store)  # again: the copy may take hours
            image_import.require_room(session, room, blob.size)
            store.upload_file(blob_key(row.project_id, blob.digest), path)
    if scan is not None:
        scan(row, image.platform.body)
    # Held until the copy is committed as ready, so `delete_leftovers` can't take a part of it in between.
    _lock_blobs(session, row.project_id)
    for manifest in image.manifests:
        store.put_bytes(blob_key(row.project_id, manifest.digest), manifest.body)
    if not all(_stored(store, row.project_id, blob.digest, blob.size) for blob in image.blobs):
        raise image_import.ImportFailed("A layer went away while the image was being copied.")
    return {
        "manifests": {each.digest: each.media_type for each in image.manifests},
        "blobs": {each.digest: each.size for each in image.blobs},
    }


def _stored(store: ObjectStore, project_id: uuid.UUID, digest: str, size: int) -> bool:
    found = store.head(blob_key(project_id, digest))
    return found is not None and found.size_bytes == size


def stored_key(row: ImageImport | ImageCopy) -> str:
    """The one file that says whether a ready image is still in the storage. For a copy that is the manifest its digest
    names: a store that was changed or lost has none of it, and one lost layer is found by the machines (`give_up`)."""
    return row.sif_key if isinstance(row, ImageImport) else blob_key(row.project_id, row.source_digest)


def _lock_blobs(session: Session, project_id: uuid.UUID) -> None:
    key = int.from_bytes(project_id.bytes[:8], signed=True)
    session.execute(sa.select(sa.func.pg_advisory_xact_lock(key)))


def used_blobs(session: Session, project_id: uuid.UUID) -> set[str]:
    """The keys that the project's ready copies use. No other copy of it becomes ready until the caller commits."""
    _lock_blobs(session, project_id)
    ready = sa.select(ImageCopy.manifests, ImageCopy.blobs).where(
        ImageCopy.project_id == project_id, ImageCopy.state == IMPORT_READY
    )
    return {
        blob_key(project_id, digest) for manifests, blobs in session.execute(ready) for digest in [*manifests, *blobs]
    }


def delete_leftovers(session: Session, store: ObjectStore) -> None:
    """Delete what copies that failed, or that no job needs any more, stored, except what a ready copy of the same
    project uses: else a few big ones would fill the images' share of the storage for every project. Such a copy has no
    `blobs` until this is done. For right before a copy, to make room; `krater.compute.image_cleanup` does the rest.
    Commits."""
    abandoned = sa.and_(
        ImageCopy.state == IMPORT_PENDING,
        ~sa.exists().where(ComputeJob.image_copy_id == ImageCopy.id, ComputeJob.state.not_in(FINISHED_JOB_STATES)),
    )
    failed = sa.select(ImageCopy).where(sa.or_(ImageCopy.state == IMPORT_FAILED, abandoned), ImageCopy.blobs.is_(None))
    for row in session.scalars(failed).all():
        used = used_blobs(session, row.project_id)
        try:
            for item in store.list_prefix(blobs_prefix(row.project_id)):
                if item.key not in used:
                    store.delete(item.key)
        except StorageError:
            session.rollback()
            logger.warning("krater.image_copy: couldn't delete the leftovers of a failed copy; trying again later")
            return
        row.blobs = {}
        session.commit()


def _machines() -> sa.ColumnElement[int]:
    """How many machines, one host counting once: a host's own network can be what fails. Where a machine id names no
    host (Lambda), each rental is another machine."""
    hosts = [name for name, info in providers.registered().items() if info.machine_is_host]
    host = sa.case((ComputeInstance.provider.in_(hosts), ComputeInstance.provider_machine_id))
    return sa.func.count(sa.distinct(sa.func.coalesce(host, sa.cast(ComputeInstance.id, sa.String))))


def refusals(session: Session, copy: ImageCopy) -> int:
    """How many machines in a row couldn't get `copy`: since it was made, and since the last one that did."""
    pulled = _last_pulled(session, ComputeJob.image_copy_id == copy.id)
    since = max(each for each in (copy.finished_at, copy.created_at, pulled) if each is not None)
    return session.scalar(
        sa.select(_machines())
        .join(ComputeInstance.job)
        .where(
            ComputeJob.image_copy_id == copy.id,
            ComputeInstance.destroy_reason == COPY_REFUSED,
            ComputeInstance.destroy_requested_at >= since,
        )
    )


def give_up(session: Session, copy: ImageCopy, *, now: datetime) -> bool:
    """End a copy that `MAX_REFUSALS` machines in a row couldn't get, and whether it did. Its jobs then fail, and what
    it stored is deleted (`delete_leftovers`), so the next job makes it anew."""
    session.flush()
    session.refresh(copy, with_for_update=True)
    if copy.state != IMPORT_READY or refusals(session, copy) < MAX_REFUSALS:
        return False
    copy.state, copy.error, copy.finished_at, copy.blobs = IMPORT_FAILED, NOT_PULLED, now, None
    return True


def _last_pulled(session: Session, *where: sa.ColumnElement[bool]) -> datetime | None:
    return session.scalar(sa.select(sa.func.max(ComputeInstance.pulled_at)).join(ComputeInstance.job).where(*where))


def registry_fault(session: Session, *, now: datetime) -> datetime | None:
    """When a machine last couldn't get its image, if Krater's registry looks broken (`FAULT_PROJECTS`)."""
    since = max(now - FAULT_WINDOW, _last_pulled(session) or now - FAULT_WINDOW)
    projects, seen, machines, last = session.execute(
        sa.select(
            sa.func.count(sa.distinct(ComputeJob.project_id)),
            _machines().filter(ComputeInstance.pull_failed_at.is_not(None)),
            _machines(),
            sa.func.max(ComputeInstance.destroy_requested_at),
        )
        .join(ComputeInstance.job)
        .where(ComputeInstance.destroy_reason == COPY_REFUSED, ComputeInstance.destroy_requested_at > since)
    ).one()
    broken = projects >= FAULT_PROJECTS and (seen >= FAULT_SEEN or machines >= FAULT_MACHINES)
    return last if broken else None
