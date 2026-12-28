"""`krater.storage`: the only place that talks to object storage (gallery screenshots).

Nothing outside this package should import `boto3`/know the bucket's endpoints or credentials -- go
through `ObjectStore` (via `get_object_store`). See `docs/dev/storage.md` for the SeaweedFS container
this backs in dev, and `docs/SPEC.md` ("Completion flow & public gallery") for the feature.
`krater.storage.places` says which service each of the three stores is on, and `krater.storage.moving` is what the
compute store is while it moves to another one.
"""

from __future__ import annotations

from functools import lru_cache

from krater.config import get_settings
from krater.storage import places
from krater.storage.client import ObjectStore
from krater.storage.errors import StorageError, StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from krater.storage.live import S3ObjectStore
from krater.storage.moving import MovingObjectStore, Scope
from krater.storage.places import COMPUTE, GALLERY, IMAGES
from krater.storage.types import ObjectMeta

__all__ = [
    "FakeObjectStore",
    "ObjectMeta",
    "ObjectStore",
    "S3ObjectStore",
    "StorageError",
    "StorageUnavailableError",
    "get_compute_store",
    "get_job_image_store",
    "get_object_store",
]


def _build(store: str) -> ObjectStore:
    settings = get_settings()
    if settings.s3_mode == "fake":
        return FakeObjectStore()
    found = [S3ObjectStore(side.settings(settings), bucket=side.bucket) for side in places.sides(settings, store)]
    if len(found) == 1:
        return found[0]
    return MovingObjectStore(*found, Scope(without=(places.IMAGES_PREFIX,)))


@lru_cache
def get_object_store() -> ObjectStore:
    """The process-wide `ObjectStore`, chosen by `settings.s3_mode`.

    Cached like `krater.slack.get_slack_client`; override in tests by passing a `FakeObjectStore`
    directly to the service functions instead of going through this factory.
    """
    return _build(GALLERY)


@lru_cache
def get_compute_store() -> ObjectStore:
    """The store for Krater Compute's files: a bucket on the main storage, or on a service of its own."""
    return _build(COMPUTE)


@lru_cache
def get_job_image_store() -> ObjectStore:
    """Where Krater keeps the images it runs jobs from (`krater.compute.image_import`, `krater.compute.image_copy`):
    the compute bucket, unless images have a bucket on the main storage or a whole S3 service of their own."""
    settings = get_settings()
    if settings.s3_mode == "fake" or places.sides(settings, IMAGES) == places.sides(settings, COMPUTE):
        return get_compute_store()
    return _build(IMAGES)
