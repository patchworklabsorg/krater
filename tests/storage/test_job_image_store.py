"""Where job images and job files are kept (`krater.storage.places`): on the main storage, or on services of their
own."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from krater import storage
from krater.config import Settings
from krater.storage import places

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


COMPUTE_APART = {
    "compute_s3_endpoint_url": "https://files.example.com",
    "compute_s3_access_key_id": "files-key",
    "compute_s3_secret_access_key": "files-secret",
    "compute_s3_capacity_gb": 100,
}


def test_images_stay_on_the_main_storage_when_the_job_files_leave(store_for) -> None:
    images = store_for(compute_image_s3_bucket="images", **COMPUTE_APART).presign_download("images/x")
    assert images.startswith("https://storage.example.org/images/images/x?") and "main-key" in images
    files = storage.get_compute_store().presign_download("projects/x")
    assert files.startswith("https://files.example.com/krater-compute/projects/x?")
    assert "files-key" in files and "main-key" not in files


def test_job_files_dont_leave_while_images_would_go_along() -> None:
    with pytest.raises(ValidationError, match="Set KRATER_COMPUTE_IMAGE_S3_BUCKET"):
        Settings(**COMPUTE_APART)
    Settings(**COMPUTE_APART, compute_image_s3_bucket="images", **APART)


@pytest.mark.parametrize("missing", ["access_key_id", "secret_access_key", "capacity_gb"])
def test_another_service_for_job_files_needs_its_own_keys_and_size(missing) -> None:
    values = {name: value for name, value in COMPUTE_APART.items() if name != f"compute_s3_{missing}"}
    with pytest.raises(
        ValidationError, match=f"KRATER_COMPUTE_S3_ENDPOINT_URL needs KRATER_COMPUTE_S3_{missing.upper()}"
    ):
        Settings(**values, compute_image_s3_bucket="images")


def test_the_keys_alone_change_nothing(store_for) -> None:
    """They can be on the server before the rest."""
    keys = {name: value for name, value in COMPUTE_APART.items() if "key" in name}
    assert "main-key" in store_for(**keys).presign_download("projects/x")
    for name in ("public_endpoint_url", "move"):
        with pytest.raises(ValidationError, match="needs KRATER_COMPUTE_S3_ENDPOINT_URL"):
            Settings(**{f"compute_s3_{name}": "new"})


def test_a_place_never_shows_its_key() -> None:
    assert "main-secret" not in repr(places.home(Settings(**LIVE), places.GALLERY))
