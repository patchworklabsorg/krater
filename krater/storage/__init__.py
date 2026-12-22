"""`krater.storage`: the only place that talks to object storage (gallery screenshots).

Nothing outside this package should import `boto3`/know the bucket's endpoints or credentials -- go
through `ObjectStore` (via `get_object_store`). See `docs/dev/storage.md` for the SeaweedFS container
this backs in dev, and `docs/SPEC.md` ("Completion flow & public gallery") for the feature.
"""

from __future__ import annotations

from functools import lru_cache

from krater.config import get_settings
from krater.storage.client import ObjectStore
from krater.storage.errors import StorageError, StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from krater.storage.live import S3ObjectStore
from krater.storage.types import ObjectMeta, PresignedPost

__all__ = [
    "FakeObjectStore",
    "ObjectMeta",
    "ObjectStore",
    "PresignedPost",
    "S3ObjectStore",
    "StorageError",
    "StorageUnavailableError",
    "get_compute_store",
    "get_job_image_store",
    "get_object_store",
]


@lru_cache
def get_object_store() -> ObjectStore:
    """The process-wide `ObjectStore`, chosen by `settings.s3_mode`.

    Cached like `krater.slack.get_slack_client`; override in tests by passing a `FakeObjectStore`
    directly to the service functions instead of going through this factory.
    """
    settings = get_settings()
    if settings.s3_mode == "fake":
        return FakeObjectStore()
    return S3ObjectStore(settings)


@lru_cache
def get_compute_store() -> ObjectStore:
    """The store for Krater Compute's checkpoints and outputs: the same storage, its own bucket."""
    settings = get_settings()
    if settings.s3_mode == "fake":
        return FakeObjectStore()
    return S3ObjectStore(settings, bucket=settings.compute_s3_bucket)


@lru_cache
def get_job_image_store() -> ObjectStore:
    """Where Krater keeps the images it runs jobs from (`krater.compute.image_import`, `krater.compute.image_copy`):
    the compute bucket, unless images have a bucket or a whole S3 service of their own."""
    settings = get_settings()
    endpoint = settings.compute_image_s3_endpoint_url
    own_bucket = settings.compute_image_s3_bucket not in ("", settings.compute_s3_bucket)
    if settings.s3_mode == "fake" or not (endpoint or own_bucket):
        return get_compute_store()
    if endpoint:
        settings = settings.model_copy(
            update={
                "s3_endpoint_url": endpoint,
                "s3_public_endpoint_url": settings.compute_image_s3_public_endpoint_url or endpoint,
                "s3_region": settings.compute_image_s3_region,
                "s3_access_key_id": settings.compute_image_s3_access_key_id,
                "s3_secret_access_key": settings.compute_image_s3_secret_access_key,
            }
        )
    return S3ObjectStore(settings, bucket=settings.compute_image_s3_bucket)
