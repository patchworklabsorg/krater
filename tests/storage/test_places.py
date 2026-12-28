"""Which service each store is on while the compute files move (`krater.storage.places`, `KRATER_COMPUTE_S3_MOVE`)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from krater import storage
from krater.compute import image_room, model_fetch
from krater.compute.image_copy import pull_hosts
from krater.config import Settings
from krater.storage import places
from krater.storage.moving import MovingObjectStore
from krater.web.security_headers import build_csp

GB = 1024**3
MOVING = {
    "s3_mode": "live",
    "s3_endpoint_url": "http://storage:8333",
    "s3_public_endpoint_url": "https://storage.example.org",
    "s3_access_key_id": "main-key",
    "s3_secret_access_key": "main-secret",
    "compute_store_capacity_gb": 100,
    "compute_s3_endpoint_url": "https://account.example.com",
    "compute_s3_bucket": "moved",
    "compute_s3_access_key_id": "new-key",
    "compute_s3_secret_access_key": "new-secret",
    "compute_s3_capacity_gb": 500,
    "compute_s3_old_bucket": "files",
    # Where they were: in the compute bucket.
    "compute_image_s3_bucket": "files",
}


def _moving(use: str = "old", **more) -> Settings:
    return Settings(**{**MOVING, "compute_s3_move": use, **more})


@pytest.fixture
def stores(monkeypatch):
    getters = (storage.get_object_store, storage.get_compute_store, storage.get_job_image_store)

    def build(settings: Settings) -> list:
        for getter in getters:
            getter.cache_clear()
        monkeypatch.setattr(storage, "get_settings", lambda: settings)
        return [getter() for getter in getters]

    yield build
    for getter in getters:
        getter.cache_clear()


@pytest.mark.parametrize(("use", "write", "other"), [("old", "files", "moved"), ("new", "moved", "files")])
def test_only_the_compute_files_move(stores, use, write, other) -> None:
    gallery, compute, images = stores(_moving(use))
    assert isinstance(compute, MovingObjectStore)
    assert (compute.write.bucket, compute.other.bucket) == (write, other)
    # Job images are in the same old bucket, and stay.
    assert compute.scope.has("projects/x") and compute.scope.has("models/x") and not compute.scope.has("images/x")
    assert images.bucket == "files" and images.client.meta.endpoint_url == "http://storage:8333"
    assert gallery.bucket == "krater-screenshots"


def test_when_the_move_is_over_only_the_new_service_counts(stores) -> None:
    _, compute, images = stores(_moving(""))
    assert compute.bucket == "moved" and compute.client.meta.endpoint_url == "https://account.example.com"
    assert images.bucket == "files"


def test_both_sides_are_open_to_browsers_from_the_start() -> None:
    """A page keeps the policy that it was loaded with, so the new address must be in it before the switch."""
    for use in ("old", "new"):
        settings = _moving(use, compute_runner_url="https://krater.example.org")
        connect = next(part for part in build_csp(settings).split("; ") if part.startswith("connect-src"))
        assert {"https://storage.example.org", "https://account.example.com"} <= set(connect.split())
        assert pull_hosts(settings) == {"krater.example.org", "storage.example.org"}


def test_each_space_counts_every_bucket_on_it_once(stores, monkeypatch) -> None:
    def rooms(settings: Settings) -> list[tuple[int, list[str]]]:
        built = stores(settings)
        for name, store in zip(("get_object_store", "get_compute_store", "get_job_image_store"), built, strict=True):
            monkeypatch.setattr(image_room, name, lambda store=store: store)
        found = (image_room.room_for(settings), image_room.compute_room(settings))
        return [(room.capacity_bytes // GB, [store.bucket for store in room.stores]) for room in found]

    here, there = (100, ["krater-screenshots", "files"]), (500, ["moved"])
    assert rooms(_moving("old")) == [here, here]
    # The old copy still takes space beside the images.
    assert rooms(_moving("new")) == rooms(_moving("")) == [here, there]
    assert model_fetch.limit_bytes(_moving("old")) == 100 * GB * 40 // 100
    assert model_fetch.limit_bytes(_moving("new")) == 500 * GB * 40 // 100


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"compute_s3_old_bucket": ""}, "needs KRATER_COMPUTE_S3_OLD_BUCKET"),
        ({"compute_s3_endpoint_url": ""}, "KRATER_COMPUTE_S3_MOVE needs KRATER_COMPUTE_S3_ENDPOINT_URL"),
        ({"compute_s3_endpoint_url": "http://storage:8333/", "compute_s3_bucket": "files"}, "are the same"),
    ],
)
def test_half_a_move_is_refused(change, says) -> None:
    with pytest.raises(ValidationError, match=says):
        _moving(**change)


def test_the_prefix_is_the_one_that_images_have() -> None:
    from krater.compute.image_import import IMAGES_PREFIX

    assert places.IMAGES_PREFIX == IMAGES_PREFIX
