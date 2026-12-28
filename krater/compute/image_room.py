"""Whether the storage has room for one more image (docs/compute/images.md, "Room for images").

Images share the store with checkpoints and outputs, and one CUDA image can be tens of GB. A full store fails every
running job's uploads, so an image may never take the last `KRATER_COMPUTE_IMAGE_RESERVE_PERCENT` of it. The use is
counted from the buckets at that moment, not from the hourly count (models ask that one first: `last_count`). When
Krater can't tell how big or how full the store is, no image goes in.

The files that build machines and members are uploading are in no listing yet. `require` counts them too, whole.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import DefinitionBuild, SifUpload, StorageUsage
from krater.models.sif_upload import SIF_UPLOADING
from krater.storage import ObjectStore, get_compute_store, get_job_image_store, get_object_store, places

GB = 1024**3
#: The transaction lock of `require`. Two numbers, so it is never `image_copy._lock_blobs`' one.
_LOCK = (144, 1)
#: How old the hourly count may be for `last_count`. On a slow disk the count itself can take a quarter of an hour.
COUNT_LASTS = timedelta(hours=3)


class NoRoom(Exception):
    """The store is too full now, or its size isn't known. Trying later can work; the message is for admins."""


class TooBig(Exception):
    """The image is bigger than the share of the store that images may use, however empty it is."""


@dataclass(frozen=True)
class Room:
    #: Every bucket that shares the space.
    stores: Sequence[ObjectStore]
    capacity_bytes: int
    reserve_percent: int

    def used(self) -> int:
        """The bytes in the buckets. `StorageError` when they can't be counted."""
        return sum(item.size_bytes for store in self.stores for item in store.list_prefix(""))

    def allowed(self, more_bytes: int) -> int:
        """The bytes that images may fill the store up to. Raises when `more_bytes` can never fit."""
        if self.capacity_bytes <= 0:
            raise NoRoom(
                "Krater doesn't know how big the storage for images is, so it stores none. Set its size in GB."
            )
        allowed = self.capacity_bytes * (100 - self.reserve_percent) // 100
        if more_bytes > allowed:
            raise TooBig(f"It needs {more_bytes / GB:.1f} GB, and all images together may use {allowed / GB:.1f} GB.")
        return allowed


def last_count(session: Session, settings: Settings, *, now: datetime) -> tuple[int, datetime] | None:
    """The bytes in the compute store's space (`compute_room`) by the hourly count (`compute_watch.record_storage`), and
    when that was. `None` without a recent one."""
    from krater.services import compute_watch  # it needs this package

    size, _, _ = compute_watch.storage_totals(session, settings)
    at = session.scalar(sa.select(sa.func.min(StorageUsage.observed_at)))
    return None if at is None or at < now - COUNT_LASTS else (size, at)


def require(
    session: Session,
    room: Room,
    more_bytes: int,
    *,
    besides: DefinitionBuild | None = None,
    lock: bool = True,
    used: int | None = None,
) -> None:
    """Raise unless `more_bytes` fit beside what is stored and what is being uploaded (without the upload of
    `besides`). `StorageError` when the buckets can't be counted.

    It returns with a lock that lasts until the caller commits, so of two uploads that ask at once the second counts the
    first. So a caller writes its `upload_bytes` and commits, or only commits, and calls no storage before that. The
    storage is listed before the lock. An upload that ends during the listing may not be in it, so the uploads are read
    before it too. `lock` is off for a first look that promises nothing. With `used`, the caller's own count, nothing is
    listed."""
    allowed = room.allowed(more_bytes)
    before = _coming(session, besides)
    used = room.used() if used is None else used
    if lock:
        session.execute(sa.select(sa.func.pg_advisory_xact_lock(*_LOCK)))
    used += sum((before | _coming(session, besides)).values())
    if used + more_bytes > allowed:
        raise NoRoom(
            f"The image needs {more_bytes / GB:.1f} GB. The storage holds {used / GB:.1f} GB with the uploads that go "
            f"on, and takes images only up to {allowed / GB:.1f} GB, to keep room for checkpoints and outputs."
        )


def _coming(session: Session, besides: DefinitionBuild | None) -> dict[uuid.UUID, int]:
    """The size of each upload that a build machine or a member began and didn't end, by its row."""
    found = sa.select(DefinitionBuild.id, DefinitionBuild.upload_bytes).where(DefinitionBuild.upload_id.is_not(None))
    if besides is not None:
        found = found.where(DefinitionBuild.id != besides.id)
    # A member's counts from its row on, before the storage knows of it (`sif_upload.begin`).
    # One that ended counts too while its parts are stored: no listing of the store shows them (`Room.used`).
    coming = sa.or_(SifUpload.state == SIF_UPLOADING, SifUpload.upload_id.is_not(None))
    uploads = sa.select(SifUpload.id, SifUpload.upload_bytes).where(coming)
    return {row.id: int(row.upload_bytes) for query in (found, uploads) for row in session.execute(query)}


def room_for(settings: Settings) -> Room:
    """The room that images go into."""
    return _room(settings, places.written(settings, places.IMAGES))


def compute_room(settings: Settings) -> Room:
    """The room that checkpoints, outputs and models go into, with whatever else shares it."""
    return _room(settings, places.written(settings, places.COMPUTE))


def _room(settings: Settings, wanted: places.Place) -> Room:
    stores: dict[tuple[str, str], ObjectStore] = {}
    getters = {
        places.GALLERY: get_object_store,
        places.COMPUTE: get_compute_store,
        places.IMAGES: get_job_image_store,
    }
    for name, get in getters.items():
        sides = places.sides(settings, name)
        for at, side in enumerate(sides):
            if side.space == wanted.space:
                store = get()
                # A store that moves is on two services: count the bucket on this one.
                one = store if len(sides) == 1 else (store.write, store.other)[at]
                stores.setdefault((side.endpoint_url, side.bucket), one)
    # On a service of their own, images have nothing to keep room for.
    reserve = 0 if wanted.space == places.IMAGES else settings.compute_image_reserve_percent
    return Room(list(stores.values()), wanted.capacity_gb * GB, reserve)
