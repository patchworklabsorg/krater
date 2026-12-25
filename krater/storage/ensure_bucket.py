"""Deploy-time entry point: make sure the screenshot bucket exists and has its CORS rule, then exit.

    uv run python -m krater.storage.ensure_bucket

`docker-compose.yml`'s one-shot `migrate` service runs this right after `alembic upgrade head`, so the
bucket is ready before `portal`/`worker` start. Does nothing with `KRATER_S3_MODE=fake`. Retries while
the `storage` container is still starting. See `docs/dev/storage.md`.
"""

from __future__ import annotations

import logging
import time
from urllib.parse import urlsplit

from krater.config import get_settings
from krater.storage import get_job_image_store
from krater.storage.errors import StorageUnavailableError
from krater.storage.live import S3ObjectStore

logger = logging.getLogger(__name__)

DEFAULT_ATTEMPTS = 30
DEFAULT_DELAY_SECONDS = 2.0


def main(*, attempts: int = DEFAULT_ATTEMPTS, delay_seconds: float = DEFAULT_DELAY_SECONDS) -> None:
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if settings.s3_mode != "live":
        logger.info("KRATER_S3_MODE=%s: no bucket to set up", settings.s3_mode)
        return

    buckets = [settings.s3_bucket, settings.compute_s3_bucket]
    if settings.compute_image_s3_bucket and not settings.compute_image_s3_endpoint_url:
        buckets.append(settings.compute_image_s3_bucket)
    stores = [S3ObjectStore(settings), *(S3ObjectStore(settings, bucket=bucket) for bucket in buckets[1:])]
    for attempt in range(1, attempts + 1):
        try:
            for store in stores:
                store.ensure_bucket()
        except StorageUnavailableError as exc:
            if attempt == attempts:
                raise
            logger.warning("storage not ready (attempt %d/%d): %s", attempt, attempts, exc)
            time.sleep(delay_seconds)
        else:
            logger.info("buckets %s are ready", ", ".join(buckets))
            break
    if settings.compute_image_s3_endpoint_url:
        # Images have storage of their own. While it's down only their jobs wait, so a deploy doesn't.
        try:
            images = get_job_image_store()
            images.ensure_exists()
            if settings.compute_image_scans or settings.compute_sif_uploads_unscanned:
                # Only then can a team upload a SIF from its browser (`krater.compute.sif_upload`).
                portal = urlsplit(settings.base_url)
                images.allow_uploads_from(f"{portal.scheme}://{portal.netloc}")
            logger.info("bucket %s is ready", settings.compute_image_s3_bucket)
        except StorageUnavailableError as exc:
            logger.warning("the storage for images isn't ready: %s", exc)


if __name__ == "__main__":
    main()
