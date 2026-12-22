"""Where job images are kept (`krater.storage.get_job_image_store`): the compute bucket, a bucket of their own, or
another S3 service."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from krater import storage
from krater.config import Settings

LIVE = {
    "s3_mode": "live",
    "s3_endpoint_url": "http://storage:8333",
    "s3_public_endpoint_url": "https://storage.example.org",
    "s3_access_key_id": "main-key",
    "s3_secret_access_key": "main-secret",
}
APART = {
    "compute_image_s3_endpoint_url": "https://s3.example.com",
    "compute_image_s3_region": "auto",
    "compute_image_s3_access_key_id": "image-key",
    "compute_image_s3_secret_access_key": "image-secret",
}


@pytest.fixture
def store_for(monkeypatch):
    caches = (storage.get_compute_store, storage.get_job_image_store)

    def _store(**values):
        for cached in caches:
            cached.cache_clear()
        monkeypatch.setattr(storage, "get_settings", lambda: Settings(**LIVE, **values))
        return storage.get_job_image_store()

    yield _store
    for cached in caches:
        cached.cache_clear()


def test_images_share_the_compute_bucket_by_default(store_for) -> None:
    assert store_for() is storage.get_compute_store()
    assert store_for(compute_image_s3_bucket="krater-compute") is storage.get_compute_store()


def test_images_can_have_a_bucket_of_their_own(store_for) -> None:
    url = store_for(compute_image_s3_bucket="images").presign_download("images/x")
    assert url.startswith("https://storage.example.org/images/images/x?") and "main-key" in url


def test_images_can_be_on_another_service_with_only_settings(store_for) -> None:
    url = store_for(compute_image_s3_bucket="images", **APART).presign_download("images/x")
    assert url.startswith("https://s3.example.com/images/images/x?")
    assert "image-key" in url and "auto" in url and "main-key" not in url


@pytest.mark.parametrize(
    "missing",
    ["compute_image_s3_bucket", "compute_image_s3_access_key_id", "compute_image_s3_secret_access_key"],
)
def test_another_service_needs_its_own_bucket_and_keys(missing) -> None:
    values = {"compute_image_s3_bucket": "images", **APART}
    del values[missing]
    with pytest.raises(ValidationError, match="KRATER_COMPUTE_IMAGE_S3_ENDPOINT_URL needs"):
        Settings(**values)


def test_a_public_address_needs_the_service_it_belongs_to() -> None:
    with pytest.raises(ValidationError, match="_PUBLIC_ENDPOINT_URL needs"):
        Settings(compute_image_s3_public_endpoint_url="https://images.example.com")
