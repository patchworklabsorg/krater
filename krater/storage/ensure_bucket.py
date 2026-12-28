"""Deploy-time entry point: make sure the screenshot bucket exists and has its CORS rule, then exit.

    uv run python -m krater.storage.ensure_bucket

`docker-compose.yml`'s one-shot `migrate` service runs this right after `alembic upgrade head`, so the
bucket is ready before `portal`/`worker` start. Does nothing with `KRATER_S3_MODE=fake`. Retries while
the `storage` container is still starting. See `docs/dev/storage.md`.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from urllib.parse import urlsplit

from krater.config import get_settings
from krater.storage import places
from krater.storage.errors import StorageUnavailableError
from krater.storage.live import S3ObjectStore

logger = logging.getLogger(__name__)

STORES = (places.GALLERY, places.COMPUTE, places.IMAGES)
DEFAULT_ATTEMPTS = 30
DEFAULT_DELAY_SECONDS = 2.0


def main(*, attempts: int = DEFAULT_ATTEMPTS, delay_seconds: float = DEFAULT_DELAY_SECONDS) -> None:
    logging.basicConfig(level=logging.INFO)
    settings = get_settings()
    if settings.s3_mode != "live":
        logger.info("KRATER_S3_MODE=%s: no bucket to set up", settings.s3_mode)
        return

    mine = [side for store in STORES for side in places.sides(settings, store) if side.space == places.MAIN]
    buckets = list(dict.fromkeys(side.bucket for side in mine))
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
    compute, images = places.home(settings, places.COMPUTE), places.home(settings, places.IMAGES)
    if compute.space != places.MAIN:
        # Whoever runs that service makes the bucket and sets its CORS rules (docs/dev/r2.md). Krater changes neither,
        # and its login may not.
        with _apart("compute files"):
            S3ObjectStore(compute.settings(settings), bucket=compute.bucket).check_access()
            logger.info("bucket %s takes files", compute.bucket)
    if images.space != places.MAIN:
        with _apart("images"):
            store = S3ObjectStore(images.settings(settings), bucket=images.bucket)
            store.ensure_exists()
            if settings.compute_image_scans or settings.compute_sif_uploads_unscanned:
                # Only then can a team upload a SIF from its browser (`krater.compute.sif_upload`).
                portal = urlsplit(settings.base_url)
                store.allow_uploads_from(f"{portal.scheme}://{portal.netloc}")
            logger.info("bucket %s is ready", images.bucket)


@contextmanager
def _apart(what: str) -> Iterator[None]:
    """For a store on a service of its own: while that is down only what needs it waits, so a deploy doesn't."""
    try:
        yield
    except StorageUnavailableError as exc:
        logger.warning("the storage for %s isn't ready: %s", what, exc)


if __name__ == "__main__":
    main()
