"""`krater.storage.ensure_bucket`: the deploy-time entry point the `migrate` service runs."""

from __future__ import annotations

import pytest

from krater.config import Settings
from krater.storage import ensure_bucket
from krater.storage.errors import StorageUnavailableError


class _FlakyStore:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.calls = 0

    def ensure_bucket(self) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise StorageUnavailableError("not up yet")


def _patch(monkeypatch: pytest.MonkeyPatch, settings: Settings, store: _FlakyStore | None) -> list:
    monkeypatch.setattr(ensure_bucket, "get_settings", lambda: settings)
    buckets: list = []

    def _build(_settings: Settings, *, bucket: str | None = None) -> _FlakyStore:
        if store is None:
            raise AssertionError("no store should be built in fake mode")
        buckets.append(bucket)
        return store

    monkeypatch.setattr(ensure_bucket, "S3ObjectStore", _build)
    return buckets


def test_skips_in_fake_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, Settings(s3_mode="fake"), None)
    ensure_bucket.main(delay_seconds=0)


def test_retries_until_storage_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FlakyStore(failures=2)
    buckets = _patch(monkeypatch, Settings(s3_mode="live"), store)
    ensure_bucket.main(attempts=5, delay_seconds=0)
    # Two failed attempts, then the screenshot bucket and the compute bucket.
    assert store.calls == 4
    assert buckets == [None, "krater-compute"]


def test_gives_up_after_the_last_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _FlakyStore(failures=10)
    _patch(monkeypatch, Settings(s3_mode="live"), store)
    with pytest.raises(StorageUnavailableError):
        ensure_bucket.main(attempts=3, delay_seconds=0)
    assert store.calls == 3


def test_an_image_bucket_on_the_main_storage_is_set_up_with_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    buckets = _patch(monkeypatch, Settings(s3_mode="live", compute_image_s3_bucket="images"), _FlakyStore(failures=0))
    ensure_bucket.main(delay_seconds=0)
    assert buckets == [None, "krater-compute", "images"]


def _apart(prefix: str) -> dict[str, str | int]:
    return {
        f"{prefix}_bucket": f"{prefix}-bucket",
        f"{prefix}_endpoint_url": f"https://{prefix.replace('_', '-')}.example.com",
        f"{prefix}_access_key_id": "key",
        f"{prefix}_secret_access_key": "secret",
        **({"compute_s3_capacity_gb": 1} if prefix == "compute_s3" else {}),
    }


class _Service:
    """Counts what each bucket was asked for. `down`: buckets that answer nothing."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, down: tuple[str, ...] = ()) -> None:
        self.calls: dict[str, list] = {}
        service = self

        class Store:
            def __init__(self, settings: Settings, *, bucket: str | None = None) -> None:
                self.name = bucket or settings.s3_bucket

            def _did(self, *what) -> None:
                service.calls.setdefault(self.name, []).append(what if len(what) > 1 else what[0])
                if self.name in down:
                    raise StorageUnavailableError("down")

            def ensure_bucket(self) -> None:
                self._did("whole")

            def ensure_exists(self) -> None:
                self._did("exists")

            def allow_uploads_from(self, origin: str) -> None:
                self._did("uploads", origin)

            def check_access(self) -> None:
                self._did("access")

        monkeypatch.setattr(ensure_bucket, "S3ObjectStore", Store)


@pytest.mark.parametrize("uploads", ["compute_image_scans", "compute_sif_uploads_unscanned", None])
def test_stores_on_services_of_their_own_are_set_up_apart(monkeypatch: pytest.MonkeyPatch, uploads) -> None:
    settings = Settings(
        s3_mode="live", base_url="https://krater.example.org/", **_apart("compute_s3"), **_apart("compute_image_s3")
    )
    if uploads:
        settings = settings.model_copy(update={uploads: True})
    monkeypatch.setattr(ensure_bucket, "get_settings", lambda: settings)
    service = _Service(monkeypatch)
    ensure_bucket.main(delay_seconds=0)
    portal = "https://krater.example.org"
    assert service.calls == {
        "krater-screenshots": ["whole"],
        # Krater's login there may not make the bucket or set its CORS rules, and must not try.
        "compute_s3-bucket": ["access"],
        # A browser uploads to it only while a team can upload a SIF.
        "compute_image_s3-bucket": ["exists", *([("uploads", portal)] if uploads else [])],
    }


def test_a_service_of_its_own_that_is_down_stops_no_deploy(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(s3_mode="live", **_apart("compute_s3"), compute_image_s3_bucket="images")
    monkeypatch.setattr(ensure_bucket, "get_settings", lambda: settings)
    service = _Service(monkeypatch, down=("compute_s3-bucket",))
    ensure_bucket.main(delay_seconds=0)
    # The images' bucket is on the main storage.
    assert service.calls == {"krater-screenshots": ["whole"], "images": ["whole"], "compute_s3-bucket": ["access"]}


@pytest.mark.parametrize("use", ["old", "new"])
def test_both_buckets_are_looked_at_while_the_compute_files_move(monkeypatch: pytest.MonkeyPatch, use) -> None:
    settings = Settings(
        s3_mode="live",
        compute_s3_move=use,
        compute_s3_old_bucket="files",
        compute_image_s3_bucket="files",
        **_apart("compute_s3"),
    )
    monkeypatch.setattr(ensure_bucket, "get_settings", lambda: settings)
    service = _Service(monkeypatch)
    ensure_bucket.main(delay_seconds=0)
    assert service.calls == {"krater-screenshots": ["whole"], "files": ["whole"], "compute_s3-bucket": ["access"]}
