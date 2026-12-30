"""Patchwork's private copy of a job's image on a Docker provider (`krater.compute.image_copy`,
`KRATER_COMPUTE_IMAGE_IMPORTS`): it stays private to the project, and its machines pull it with their own login."""

from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
import re
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from krater.compute import image_copy, image_import, image_room, scheduler
from krater.compute.pull_login import REFUSED
from krater.config import Settings, get_settings
from krater.lambda_cloud.fake import FakeLambda
from krater.models import (
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import Blob, FakeRegistry, ImageUnavailable, PulledImage, PulledManifest, RegistryError
from krater.services import ops_alerts
from krater.services.errors import ValidationFailed
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from tests.compute.conftest import _approved
from tests.compute.test_image_import import DETAILS, DIGEST, IMAGE, PINNED, SETTINGS, _pass, _submit
from tests.compute.test_image_import import imports_on as imports_on
from tests.compute.test_image_import import registry as registry
from tests.compute.test_scheduler import NOW, _instance

GB = 1024**3
LAYERS = [b"config", b"layer one", b"layer two"]
CHILD = "sha256:" + "c" * 64
HOST = "krater.example.org"
ON = SETTINGS.model_copy(update={"compute_runner_url": f"https://{HOST}"})


def _digest(content: bytes) -> str:
    return "sha256:" + hashlib.sha256(content).hexdigest()


def add_image(registry: FakeRegistry, pinned: str = PINNED, layers: list[bytes] = LAYERS) -> None:
    index = PulledManifest(pinned.split("@")[1], "application/vnd.oci.image.index.v1+json", b'{"manifests": []}')
    child = PulledManifest(CHILD, "application/vnd.oci.image.manifest.v1+json", b'{"layers": []}')
    registry.images[pinned] = PulledImage([index, child], [Blob(_digest(each), len(each)) for each in layers])
    registry.blobs |= {_digest(each): each for each in layers}


@pytest.fixture(autouse=True)
def vast_only(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast"])


@pytest.fixture
def images(registry) -> FakeRegistry:
    add_image(registry)
    return registry


def make_copy(db_session, registry, store=None, now=NOW, **kwargs) -> ImageCopy | None:
    return image_copy.run_next(db_session, store or FakeObjectStore(), registry, ON, clock=lambda: now, **kwargs)


def _vast(db_session, member, project, registry, **overrides):
    return _submit(db_session, member, project, registry, provider="vast", **overrides)


# -- At submit ---------------------------------------------------------------------------------------------


def test_with_imports_on_a_docker_job_gets_its_projects_copy(
    db_session, member, project, other_project, images, imports_on
) -> None:
    first = _vast(db_session, member, project, images)
    second = _vast(db_session, member, project, images)

    assert first.image_copy_id is not None and first.image_copy_id == second.image_copy_id
    assert first.image_import_id is None
    other = _vast(db_session, member, other_project, images)
    assert other.image_copy_id != first.image_copy_id


def test_with_imports_off_nothing_is_copied(db_session, member, project, images) -> None:
    assert _vast(db_session, member, project, images).image_copy_id is None


def test_with_imports_on_an_image_whose_digest_is_unknown_is_refused(db_session, member, project, imports_on) -> None:
    with pytest.raises(ValidationFailed) as refused:
        _vast(db_session, member, project, FakeRegistry())
    assert "private copy" in refused.value.errors["image"]


# -- The copy ----------------------------------------------------------------------------------------------


def test_the_copy_holds_every_manifest_and_blob_under_the_project(
    db_session, member, project, images, imports_on
) -> None:
    job = _vast(db_session, member, project, images)
    store = FakeObjectStore()

    row = make_copy(db_session, images, store, now=NOW + timedelta(minutes=9))

    assert row.state == IMPORT_READY
    assert row.manifests == {
        DIGEST: "application/vnd.oci.image.index.v1+json",
        CHILD: "application/vnd.oci.image.manifest.v1+json",
    }
    assert row.blobs == {_digest(each): len(each) for each in LAYERS}
    for digest in [*row.manifests, *row.blobs]:
        assert store.head(image_copy.blob_key(project.id, digest)) is not None
    # One folder for the project, which doesn't say whose it is: a machine's host sees the keys.
    (folder,) = {item.key.split("/")[1] for item in store.list_prefix("images/")}
    assert re.fullmatch("[0-9a-f]{32}", folder) and folder not in project.id.hex
    db_session.refresh(job)
    assert job.queued_at == NOW + timedelta(minutes=9)  # its max wait starts now


def test_a_projects_images_share_layers_and_two_projects_never_do(
    db_session, member, project, other_project, images, imports_on
) -> None:
    second = "sha256:" + "2" * 64
    images.add("ghcr.io/alice/other:v1", dataclasses.replace(DETAILS, digest=second))
    add_image(images, f"ghcr.io/alice/other@{second}", [*LAYERS, b"one more"])
    store = FakeObjectStore()
    _vast(db_session, member, project, images)
    make_copy(db_session, images, store)
    images.calls.clear()

    _vast(db_session, member, project, images, image="ghcr.io/alice/other:v1")
    make_copy(db_session, images, store)
    assert [call for call in images.calls if call[0] == "blob"] == [("blob", _digest(b"one more"))]

    images.calls.clear()
    _vast(db_session, member, other_project, images)
    make_copy(db_session, images, store)
    assert len([call for call in images.calls if call[0] == "blob"]) == len(LAYERS)


def test_nothing_is_copied_while_the_bucket_is_public(db_session, member, project, images, imports_on) -> None:
    _vast(db_session, member, project, images)
    store = FakeObjectStore()
    store.public = True

    row = make_copy(db_session, images, store)

    assert row.state == IMPORT_PENDING and "without a login" in row.error
    assert store.list_prefix("") == [] and not any(call[0] == "blob" for call in images.calls)


def test_an_image_the_registry_wont_give_fails_after_the_last_try(
    db_session, member, project, images, imports_on, fake
) -> None:
    job = _vast(db_session, member, project, images)
    images.images.clear()
    for hours in range(image_import.MAX_ATTEMPTS):
        row = make_copy(db_session, images, now=NOW + timedelta(hours=2 * hours))
    assert row.state == IMPORT_FAILED

    _pass(db_session, fake, images, provider="vast", settings=ON, now=NOW + timedelta(hours=12))

    assert job.state is ComputeJobState.FAILED
    assert job.state_reason == "Krater couldn't make its private copy of the image. An admin has been told."
    assert fake.instances == {}


# -- Room --------------------------------------------------------------------------------------------------


def _room(*sizes: int, capacity: int = 100, reserve: int = 40) -> image_room.Room:
    stores = []
    for size in sizes:
        store = FakeObjectStore()
        store.put("projects/x", content_type="x", size_bytes=size)
        stores.append(store)
    return image_room.Room(stores, capacity, reserve)


def test_images_leave_the_reserve_to_running_jobs(db_session) -> None:
    image_room.require(db_session, _room(20, 30), 10)
    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, _room(20, 30), 11)


def test_no_image_goes_in_when_the_size_is_unknown(db_session) -> None:
    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, _room(0, capacity=0), 0)


def test_an_image_that_can_never_fit_isnt_waited_for(db_session) -> None:
    with pytest.raises(image_room.TooBig):
        image_room.require(db_session, _room(0), 61)


def test_the_room_counts_every_bucket_of_the_shared_store_but_not_another_service(monkeypatch) -> None:
    stores = {"screens": FakeObjectStore(), "compute": FakeObjectStore(), "images": FakeObjectStore()}
    monkeypatch.setattr(image_room, "get_object_store", lambda: stores["screens"])
    monkeypatch.setattr(image_room, "get_compute_store", lambda: stores["compute"])
    monkeypatch.setattr(image_room, "get_job_image_store", lambda: stores["compute"])
    assert image_room.room_for(ON).stores == [stores["screens"], stores["compute"]]

    monkeypatch.setattr(image_room, "get_job_image_store", lambda: stores["images"])
    own_bucket = ON.model_copy(update={"compute_image_s3_bucket": "images"})
    assert image_room.room_for(own_bucket).stores == list(stores.values())

    apart = ON.model_copy(
        update={"compute_image_s3_endpoint_url": "https://s3.example.com", "compute_image_store_capacity_gb": 7}
    )
    assert image_room.room_for(apart) == image_room.Room([stores["images"]], 7 * GB, 0)
    # What isn't an image, a model for one, still goes where the checkpoints are.
    assert image_room.compute_room(apart).stores == [stores["screens"], stores["compute"]]

    # And with a service of its own for the compute store, the pictures take none of its space.
    apart = own_bucket.model_copy(update={"compute_s3_endpoint_url": "https://s3.example.com"})
    assert image_room.compute_room(apart).stores == [stores["compute"]]
    assert image_room.room_for(apart).stores == [stores["screens"], stores["images"]]


def _upload_that_goes_on(db_session, project, member, size: int) -> DefinitionBuild:
    definition = DefinitionFile(
        project_id=project.id,
        version=1,
        content="x",
        content_sha256="c" * 64,
        state="approved",
        submitted_by_id=member.user.id,
        created_at=NOW,
    )
    build = DefinitionBuild(
        definition=definition,
        state="waiting",
        expires_at=NOW,
        upload_id="u",
        upload_bytes=size,
        started_by_id=member.user.id,
        created_at=NOW,
    )
    db_session.add(build)
    db_session.commit()
    return build


def test_an_upload_that_ends_while_the_store_is_counted_is_not_missed(db_session, project, member) -> None:
    build = _upload_that_goes_on(db_session, project, member, 41)

    class Ends(FakeObjectStore):
        def list_prefix(self, prefix):
            build.upload_id = None
            db_session.flush()
            return []

    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, image_room.Room([Ends()], 100, 40), 20)


def test_only_one_image_at_a_time_asks_for_room(db_session, engine) -> None:
    image_room.require(db_session, _room(0), 1, lock=False)
    with engine.connect() as other:
        free = sa.select(sa.func.pg_try_advisory_xact_lock(*image_room._LOCK))
        assert other.scalar(free)
        other.rollback()
        image_room.require(db_session, _room(0), 1)
        assert not other.scalar(free)


@pytest.mark.parametrize("kind", ["copy", "sif"])
def test_a_full_store_makes_the_job_wait_and_opens_an_alert(
    db_session, member, project, images, sif_cloud, imports_on, fake, kind
) -> None:
    provider = "vast" if kind == "copy" else "cloud"
    job = _submit(db_session, member, project, images, provider=provider)
    store, builder = FakeObjectStore(), image_import.FakeBuilder()

    def run(now, room):
        if kind == "copy":
            return make_copy(db_session, images, store, now=now, room=room)
        return image_import.run_next(db_session, builder, store, images, ON, clock=lambda: now, room=room)

    upload = _upload_that_goes_on(db_session, project, member, 41)
    row = run(NOW, _room(20))

    assert (row.state, row.no_room, row.attempts) == (IMPORT_PENDING, True, 0)
    assert store.list_prefix("") == [] and builder.builds == []
    _pass(db_session, fake, images, provider=provider, settings=ON)
    assert job.state is ComputeJobState.QUEUED
    assert job.state_reason == "Waiting: Krater's storage is too full for its image. An admin has been told."
    on = Settings(compute_image_imports=True, compute_pin_image_digest=True)
    assert "1 job image(s)" in ops_alerts._images_no_room(db_session, on, NOW)
    assert ops_alerts._images_no_room(db_session, Settings(), NOW) is None  # imports are off: nothing waits for it
    assert run(NOW + timedelta(minutes=1), _room(0)) is None  # not before the wait is over

    upload.upload_id = None
    db_session.commit()
    row = run(NOW + image_import.NO_ROOM_RETRY, _room(0))

    assert (row.state, row.no_room) == (IMPORT_READY, False)
    assert ops_alerts._images_no_room(db_session, on, NOW) is None


def test_a_store_that_cant_be_counted_stores_nothing(db_session, member, project, images, imports_on) -> None:
    class Broken(FakeObjectStore):
        def list_prefix(self, prefix):
            raise StorageUnavailableError("could not list")

    _vast(db_session, member, project, images)
    store = FakeObjectStore()
    row = make_copy(db_session, images, store, room=image_room.Room([Broken()], 100, 0))
    assert row.state == IMPORT_PENDING and "could not list" in row.error
    assert store.list_prefix("") == []


# -- The scheduler -----------------------------------------------------------------------------------------


def test_a_docker_job_waits_for_the_copy_then_pulls_it_with_its_own_login(
    db_session, member, project, images, imports_on, fake, caplog
) -> None:
    job = _vast(db_session, member, project, images)
    _pass(db_session, fake, images, provider="vast", settings=ON)
    assert job.state is ComputeJobState.QUEUED and fake.instances == {}
    assert job.state_reason == "Waiting: Krater is making its private copy of the image."

    copy = make_copy(db_session, images)
    images.digests[IMAGE] = "sha256:" + "e" * 64  # the tag moves on
    with caplog.at_level(logging.DEBUG):
        _pass(db_session, fake, images, provider="vast", settings=ON)

    row = _instance(db_session, job)
    body = fake.instances[row.provider_instance_id]
    assert body["image"] == f"{HOST}/images/{copy.id.hex}@{DIGEST}"
    login = re.fullmatch(rf"-u {row.id.hex} -p (kpull_[\w-]+) {re.escape(HOST)}", body["image_login"])
    assert login is not None
    assert row.pull_token_hash == hashlib.sha256(login[1].encode()).hexdigest()
    assert row.image_digest == DIGEST and row.image_pinned is True
    # The password is nowhere but in the request to the provider.
    for table in ("compute_instances", "compute_events", "compute_jobs"):
        rows = db_session.execute(sa.text(f"SELECT t::text FROM {table} t")).scalars().all()
        assert not any(login[1] in each for each in rows)
    assert login[1] not in caplog.text


def test_a_job_queued_without_a_copy_gets_one_before_it_rents(db_session, member, project, images, fake) -> None:
    job = _vast(db_session, member, project, images)  # before imports were turned on, or from a shell
    assert job.image_copy_id is None

    _pass(db_session, fake, images, provider="vast", settings=ON)
    assert job.image_copy is not None and fake.instances == {}

    make_copy(db_session, images)
    _pass(db_session, fake, images, provider="vast", settings=ON)
    assert next(iter(fake.instances.values()))["image"].startswith(f"{HOST}/images/")


def test_a_registry_that_cant_say_keeps_such_a_job_waiting(db_session, member, project, images, fake) -> None:
    job = _vast(db_session, member, project, images)
    _pass(db_session, fake, FakeRegistry(), provider="vast", settings=ON)
    assert job.state is ComputeJobState.QUEUED and fake.instances == {}
    assert "couldn't look up" in job.state_reason


def test_with_imports_turned_off_again_the_members_image_runs(
    db_session, member, project, images, imports_on, fake
) -> None:
    job = _vast(db_session, member, project, images)
    make_copy(db_session, images)
    off = ON.model_copy(update={"compute_image_imports": False})
    _pass(db_session, fake, images, provider="vast", settings=off)
    row = _instance(db_session, job)
    body = fake.instances[row.provider_instance_id]
    assert body["image"] == PINNED and body.get("image_login") is None and row.pull_token_hash is None


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ("loading", f'Error response from daemon: Head "https://{HOST}/v2/images/x/manifests/y": unauthorized'),
        ("created", f'Error response from daemon: Get "https://{HOST}/v2/": net/http: TLS handshake timeout'),
        # Docker 29
        ("loading", "Error response from daemon: error from registry: This login can't pull that image."),
    ],
)
def test_a_refusal_by_kraters_own_registry_means_another_machine(
    db_session, member, project, images, imports_on, fake, status, said
) -> None:
    job = _vast(db_session, member, project, images)
    make_copy(db_session, images)
    _pass(db_session, fake, images, provider="vast", settings=ON)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, status, status_msg=said)

    _pass(db_session, fake, images, provider="vast", settings=ON, now=NOW + timedelta(minutes=1))
    assert job.state is ComputeJobState.STARTING  # it may still get through

    _pass(db_session, fake, images, provider="vast", settings=ON, now=NOW + timedelta(minutes=6))
    db_session.refresh(row)
    assert row.destroy_reason == image_copy.COPY_REFUSED
    assert job.state is not ComputeJobState.FAILED


def test_images_can_have_a_registry_host_of_their_own() -> None:
    assert image_copy.registry_host(ON) == HOST
    assert (
        image_copy.registry_host(ON.model_copy(update={"compute_runner_url": "", "base_url": "https://k.org"}))
        == "k.org"
    )
    own = ON.model_copy(update={"compute_image_registry_host": "images.k.org"})
    assert image_copy.registry_host(own) == "images.k.org"


@pytest.mark.parametrize(
    ("registry_host", "storage", "ok"),
    [
        ("", "https://storage.krater.example.org", False),  # below the registry's host: Docker would send the login
        ("", "https://krater.example.org", False),
        ("images.krater.example.org", "https://storage.krater.example.org", True),
        ("images.krater.example.org:443", "https://x.images.krater.example.org", False),
        ("", "https://otherkrater.example.org", True),
        ("", "https://s3.example.com", True),
    ],
)
def test_storage_never_gets_a_machines_login(registry_host, storage, ok) -> None:
    values = {
        "compute_image_imports": True,
        "compute_pin_image_digest": True,
        "compute_runner_url": "https://krater.example.org",
        "compute_image_registry_host": registry_host,
        "s3_mode": "live",
        "s3_public_endpoint_url": storage,
    }
    if ok:
        assert Settings(**values)
    else:
        with pytest.raises(ValidationError, match="KRATER_COMPUTE_IMAGE_REGISTRY_HOST"):
            Settings(**values)
    assert Settings(**values | {"compute_image_imports": False})


@pytest.mark.parametrize("host", ["https://images.k.org", "images.k.org/v2", "images.k.org:x", "a b"])
def test_the_registry_host_is_only_a_host(host) -> None:
    with pytest.raises(ValidationError, match="is a host name"):
        Settings(
            compute_image_imports=True, compute_pin_image_digest=True, s3_mode="live", compute_image_registry_host=host
        )


# -- What a bad image or a stopped worker leaves -------------------------------------------------------------


@pytest.mark.parametrize("kind", ["copy", "sif"])
@pytest.mark.parametrize("limit", ["share", "size"])
def test_an_image_that_can_never_fit_fails_its_job_at_once_with_the_sizes(
    db_session, member, project, images, sif_cloud, imports_on, fake, kind, limit
) -> None:
    provider = "vast" if kind == "copy" else "cloud"
    job = _submit(db_session, member, project, images, provider=provider)
    images.add(PINNED, dataclasses.replace(DETAILS, size_bytes=11))
    room, settings = image_room.Room([FakeObjectStore()], 10, 0), ON
    if limit == "size":
        room = image_room.Room([FakeObjectStore()], 100 * GB, 0)
        settings = ON.model_copy(update={"compute_image_max_gb": 0})
    if kind == "copy":
        row = image_copy.run_next(db_session, FakeObjectStore(), images, settings, clock=lambda: NOW, room=room)
    else:
        builder = image_import.FakeBuilder()
        row = image_import.run_next(
            db_session, builder, FakeObjectStore(), images, settings, clock=lambda: NOW, room=room
        )
        assert builder.builds == []
    assert (row.state, row.attempts) == (IMPORT_FAILED, 1)
    assert ops_alerts._images_no_room(db_session, ON, NOW) is None

    _pass(db_session, fake, images, provider=provider, settings=ON)
    assert job.state is ComputeJobState.FAILED
    assert job.state_reason.startswith("The image is too big for Krater. It ") and " GB" in job.state_reason


def test_a_layer_isnt_downloaded_onto_a_nearly_full_disk(
    db_session, member, project, images, imports_on, monkeypatch
) -> None:
    _vast(db_session, member, project, images)
    monkeypatch.setattr(image_import.shutil, "disk_usage", lambda path: SimpleNamespace(free=10 * 10**9))
    row = make_copy(db_session, images)
    assert row.state == IMPORT_PENDING and "disk free" in row.error
    assert row.no_room and row.attempts == 0  # it waits for the disk, as for the storage
    assert not any(call[0] == "blob" for call in images.calls)


def test_a_failed_copy_leaves_only_what_a_ready_one_uses(
    db_session, member, project, other_project, images, imports_on
) -> None:
    second = "sha256:" + "2" * 64
    images.add("ghcr.io/alice/other:v1", dataclasses.replace(DETAILS, digest=second))
    add_image(images, f"ghcr.io/alice/other@{second}", [*LAYERS, b"one more", b"never"])
    del images.blobs[_digest(b"never")]
    store = FakeObjectStore()
    for each in (project, other_project):
        _vast(db_session, member, each, images)
        make_copy(db_session, images, store)
    kept = {item.key for item in store.list_prefix("images/")}

    _vast(db_session, member, project, images, image="ghcr.io/alice/other:v1")
    for tries in range(image_import.MAX_ATTEMPTS):
        row = make_copy(db_session, images, store, now=NOW + timedelta(hours=2 * tries))
    assert row.state == IMPORT_FAILED
    assert store.head(image_copy.blob_key(project.id, _digest(b"one more"))) is not None

    assert make_copy(db_session, images, store, now=NOW + timedelta(days=1)) is None
    assert {item.key for item in store.list_prefix("images/")} == kept
    assert row.blobs == {}  # done, so not looked at every minute


def test_a_layer_deleted_during_the_copy_is_noticed(db_session, member, project, images, imports_on) -> None:
    _vast(db_session, member, project, images)

    class Losing(FakeObjectStore):
        def put_bytes(self, key, content, **kwargs):  # the manifests, stored last
            super().put_bytes(key, content, **kwargs)
            self.delete(image_copy.blob_key(project.id, _digest(LAYERS[1])))

        def upload_file(self, key, path):
            with open(path, "rb") as file:
                FakeObjectStore.put_bytes(self, key, file.read())

    row = make_copy(db_session, images, Losing())
    assert row.state == IMPORT_PENDING and "went away" in row.error


def test_a_copy_that_stops_with_its_worker_uses_no_try_and_goes_on_from_there(
    db_session, member, project, images, imports_on
) -> None:
    _vast(db_session, member, project, images)
    store = FakeObjectStore()
    stopping = lambda: any(call[0] == "blob" for call in images.calls)  # noqa: E731 - after the first layer

    assert make_copy(db_session, images, store, should_stop=stopping) is None
    row = db_session.scalars(sa.select(ImageCopy)).one()
    assert row.state == IMPORT_PENDING and row.attempts == 0 and row.error is None

    images.calls.clear()
    assert make_copy(db_session, images, store).state == IMPORT_READY
    assert len([call for call in images.calls if call[0] == "blob"]) == len(LAYERS) - 1


def test_a_copy_waits_when_its_worker_isnt_guarded(db_session, member, project, images, imports_on) -> None:
    _vast(db_session, member, project, images)

    def prepare() -> None:
        raise image_import.NotReady("no")

    with pytest.raises(image_import.NotReady):
        make_copy(db_session, images, prepare=prepare)
    row = db_session.scalars(sa.select(ImageCopy)).one()
    assert row.state == IMPORT_PENDING and row.attempts == 0 and not any(call[0] == "blob" for call in images.calls)


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
def test_a_layer_that_a_killed_copy_left_on_the_disk_is_deleted(tmp_path) -> None:
    (tmp_path / "krater-copy-old").mkdir()
    with image_import.work_folder(str(tmp_path)):
        assert not (tmp_path / "krater-copy-old").exists()


def test_unfinished_uploads_of_imports_are_aborted_and_members_ones_arent() -> None:
    store = FakeObjectStore()
    store.create_multipart_upload("images/abc/blobs/def")
    theirs = [store.create_multipart_upload(key) for key in ("images/abc/definitions/x.sif", "projects/a/b")]
    image_import.abort_unfinished_uploads(store)
    assert sorted(store.multipart_uploads) == sorted(theirs)


def test_what_an_abandoned_copy_stored_is_deleted(db_session, member, project, images, imports_on) -> None:
    store = FakeObjectStore()
    job = _vast(db_session, member, project, images)
    last = images.blobs.pop(_digest(LAYERS[2]))
    row = make_copy(db_session, images, store)
    assert row.state == IMPORT_PENDING and len(list(store.list_prefix("images/"))) == 2
    make_copy(db_session, images, store)
    assert len(list(store.list_prefix("images/"))) == 2  # the job still waits for it

    job.state = ComputeJobState.CANCELLED
    db_session.commit()
    make_copy(db_session, images, store)
    assert list(store.list_prefix("images/")) == [] and row.blobs == {}

    images.blobs[_digest(LAYERS[2])] = last
    _vast(db_session, member, project, images, name="again")
    make_copy(db_session, images, store, now=NOW + timedelta(hours=1))
    db_session.refresh(row)
    assert row.ready


def test_a_copy_that_stops_after_it_waited_for_room_doesnt_blame_the_room(
    db_session, member, project, images, imports_on, fake
) -> None:
    job = _vast(db_session, member, project, images)
    row = make_copy(db_session, images, room=_room(60))
    assert row.no_room
    row.attempts, row.next_try_at = image_import.MAX_ATTEMPTS, None  # the worker died in every try since
    db_session.commit()
    make_copy(db_session, images)
    assert row.state == IMPORT_FAILED and not row.no_room and "GB" not in row.error
    _pass(db_session, fake, images, provider="vast", settings=ON)
    assert "private copy" in job.state_reason


def test_an_image_no_unfinished_job_needs_is_left_alone(db_session, member, project, images, imports_on, fake) -> None:
    job = _vast(db_session, member, project, images)
    job.state = ComputeJobState.CANCELLED
    db_session.commit()
    assert make_copy(db_session, images) is None


# -- Krater's registry in trouble --------------------------------------------------------------------------


def _refuse(db_session, fake, images, job, now) -> None:
    """The job's machine can't pull, and Krater gives up on it."""
    row = _instance(db_session, job)
    fake.set_status(
        row.provider_instance_id, "created", status_msg=f"Error response from daemon: {REFUSED} that image."
    )
    _pass(db_session, fake, images, provider="vast", settings=ON, now=now)
    db_session.refresh(row)
    assert row.destroy_reason == image_copy.COPY_REFUSED


def test_a_host_isnt_blamed_for_kraters_registry(db_session, member, project, images, imports_on, fake) -> None:
    job = _vast(db_session, member, project, images)
    make_copy(db_session, images)
    _pass(db_session, fake, images, provider="vast", settings=ON)
    _refuse(db_session, fake, images, job, NOW + timedelta(minutes=6))
    _vast(db_session, member, project, images, name="next")  # looks for a machine, so the pass asks which are bad
    assert scheduler_bad_machines(db_session, fake, images, NOW + timedelta(minutes=7)) == set()


def test_a_machine_confirmed_gone_later_leaves_the_job_its_place_and_says_why(
    db_session, member, project, images, imports_on, fake, monkeypatch
) -> None:
    job = _vast(db_session, member, project, images)
    make_copy(db_session, images)
    _pass(db_session, fake, images, provider="vast", settings=ON)
    before = job.queued_at, job.wait_started_at
    confirm = scheduler.Scheduler._destroy_and_confirm
    monkeypatch.setattr(scheduler.Scheduler, "_destroy_and_confirm", lambda self, instance_id: False)
    _refuse(db_session, fake, images, job, NOW + timedelta(minutes=6))
    db_session.refresh(job)
    assert job.state is ComputeJobState.STARTING

    monkeypatch.setattr(scheduler.Scheduler, "_destroy_and_confirm", confirm)
    monkeypatch.setattr(scheduler.Scheduler, "_start_queued", lambda self: None)
    _pass(db_session, fake, images, provider="vast", settings=ON, now=NOW + timedelta(minutes=9))
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED
    assert (job.queued_at, job.wait_started_at) == before
    assert "couldn't get the image from Krater" in job.state_reason


def test_a_ready_copy_that_left_the_storage_is_made_again(
    db_session, member, project, images, imports_on, fake
) -> None:
    job = _vast(db_session, member, project, images)
    row = make_copy(db_session, images)
    current = FakeObjectStore()
    _pass(db_session, fake, images, provider="vast", settings=ON, image_store=current)
    db_session.refresh(row)
    assert row.state == IMPORT_PENDING and fake.instances == {}

    assert make_copy(db_session, images, current).state == IMPORT_READY
    _pass(db_session, fake, images, provider="vast", settings=ON, image_store=current)
    assert job.state is ComputeJobState.STARTING


@pytest.fixture
def market(fake) -> None:
    """Enough hosts at one price that a job always finds another."""
    for n in range(30):
        fake.add_offer(
            2000 + n, 3000 + n, "RTX 3060", dph_base=0.060, min_bid=0.050, storage_cost=0.20, gpu_ram_mb=12288
        )


def _go(db_session, fake, images, minutes, provider="vast") -> None:
    _pass(db_session, fake, images, provider=provider, settings=ON, now=NOW + timedelta(minutes=minutes))


def test_a_copy_no_machine_can_pull_ends_with_its_job_and_the_next_job_gets_a_new_one(
    db_session, member, project, images, imports_on, fake, market
) -> None:
    store = FakeObjectStore()
    job = _vast(db_session, member, project, images)
    copy = make_copy(db_session, images, store)
    _go(db_session, fake, images, 0)
    for n in range(1, image_copy.MAX_REFUSALS + 1):
        assert job.state is ComputeJobState.STARTING and len(job.instances) == n
        _refuse(db_session, fake, images, job, NOW + timedelta(minutes=6 * n))
        _go(db_session, fake, images, 6 * n)
        db_session.refresh(job)
    assert job.state is ComputeJobState.FAILED and "Krater's fault" in job.state_reason
    assert len(job.instances) == image_copy.MAX_REFUSALS
    on = Settings(compute_image_imports=True, compute_pin_image_digest=True)
    assert "1 job image(s)" in ops_alerts._image_registry(db_session, on, NOW + timedelta(hours=1))

    _vast(db_session, member, project, images, name="again")
    images.calls.clear()
    make_copy(db_session, images, store, now=NOW + timedelta(hours=1))
    db_session.refresh(copy)
    assert copy.ready and image_copy.refusals(db_session, copy) == 0


def _refused_machine(db_session, job, *, host: str, at, seen: bool) -> None:
    job.attempts += 1
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=job.attempts,
            label=f"krater-{job.id.hex[:12]}-{job.attempts}",
            state=ComputeInstanceState.DESTROYED,
            provider_offer_id="1",
            provider_machine_id=host,
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=1,
            disk_microusd=1,
            created_at=at,
            pull_expires_at=at,
            provider=job.provider,
            pull_failed_at=at if seen else None,
            destroy_requested_at=at,
            destroy_reason=image_copy.COPY_REFUSED,
        )
    )
    db_session.commit()


def test_the_registry_looks_broken_only_when_two_projects_cant_pull(
    db_session, member, project, other_project, images, imports_on, fake
) -> None:
    on = Settings(compute_image_imports=True, compute_pin_image_digest=True)
    first = _vast(db_session, member, project, images)
    second = _vast(db_session, member, other_project, images)
    make_copy(db_session, images)
    make_copy(db_session, images)

    def fault():
        return image_copy.registry_fault(db_session, now=NOW + timedelta(minutes=5))

    for host in ("901", "902"):
        _refused_machine(db_session, first, host=host, at=NOW, seen=True)
    assert fault() is None  # one project's copy may be the bad one
    _refused_machine(db_session, second, host="902", at=NOW, seen=False)
    assert fault() == NOW
    assert "can't pull job images from Krater" in ops_alerts._image_registry(db_session, on, NOW)
    assert ops_alerts._image_registry(db_session, Settings(), NOW) is None

    # Every job waits, then the one whose copy didn't fail goes first; neither's max wait runs on.
    third = _vast(db_session, member, project, images, name="third", max_wait_minutes=30, on_max_wait="cancel")
    _go(db_session, fake, images, 29)
    for job in (first, second, third):
        db_session.refresh(job)
        assert job.state is ComputeJobState.QUEUED and "can't get images from Krater" in job.state_reason

    row = first.instances[0]
    row.pulled_at = NOW + timedelta(minutes=30)  # one machine did get its image, after the failures
    db_session.commit()
    assert image_copy.registry_fault(db_session, now=NOW + timedelta(minutes=31)) is None
    _go(db_session, fake, images, 59)
    db_session.refresh(third)
    assert third.state is not ComputeJobState.CANCELLED
    assert third.queued_at == NOW + timedelta(minutes=30) and third.held_since is None


def test_hosts_with_bad_networks_alone_dont_stop_everyone_at_once(
    db_session, member, project, other_project, images, imports_on
) -> None:
    jobs = [_vast(db_session, member, each, images) for each in (project, other_project)]
    make_copy(db_session, images)
    make_copy(db_session, images)
    for host in range(3):
        _refused_machine(db_session, jobs[host % 2], host=str(host), at=NOW, seen=False)
    assert image_copy.registry_fault(db_session, now=NOW) is None
    _refused_machine(db_session, jobs[1], host="3", at=NOW, seen=False)
    assert image_copy.registry_fault(db_session, now=NOW) == NOW


def test_waiting_for_other_machines_pulls_doesnt_use_up_the_max_wait(
    db_session, member, project, images, imports_on, fake
) -> None:
    one = ON.model_copy(update={"compute_image_max_pulls": 1})
    first = _vast(db_session, member, project, images)
    first.created_at = NOW  # first in the queue: one transaction gives both the same time
    second = _vast(db_session, member, project, images, name="second", max_wait_minutes=30, on_max_wait="cancel")
    make_copy(db_session, images)
    for minutes in (0, 10, 25, 29):
        _pass(db_session, fake, images, provider="vast", settings=one, now=NOW + timedelta(minutes=minutes))
    row = _instance(db_session, first)
    row.runner_starts, row.pull_token_hash = 1, None
    row.runner_started_at = row.last_heartbeat_at = NOW + timedelta(minutes=40)
    db_session.commit()
    _pass(db_session, fake, images, provider="vast", settings=one, now=NOW + timedelta(minutes=40))
    db_session.refresh(second)
    assert second.state is ComputeJobState.STARTING


# -- On Lambda, which says nothing about a pull --------------------------------------------------------------


@pytest.fixture
def cloud(monkeypatch) -> FakeLambda:
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda"])
    return FakeLambda()


def _lambda(db_session, member, project, registry, **overrides):
    price = {"target_microusd": 5_000_000, "max_microusd": 5_000_000, "gpu_names": ("A10",)}
    return _submit(
        db_session, member, project, registry, provider="lambda", interruptible=False, **{**price, **overrides}
    )


@pytest.mark.parametrize("why", ["never reached", "krater failed"])
def test_a_lambda_machine_without_its_image_is_kraters_fault_and_the_job_ends_after_three(
    db_session, member, project, images, imports_on, cloud, why
) -> None:
    job = _lambda(db_session, member, project, images)
    make_copy(db_session, images)
    minutes = 0
    while job.state not in FINISHED_JOB_STATES and minutes < 600:
        _go(db_session, cloud, images, minutes, "lambda")
        cloud.tick()
        db_session.refresh(job)
        row = job.instances[-1] if job.instances else None
        if why == "krater failed" and row is not None and row.pull_failed_at is None:
            row.pull_failed_at = NOW + timedelta(minutes=minutes)
            db_session.commit()
        minutes += 1
    assert job.state is ComputeJobState.FAILED and "Krater's fault" in job.state_reason
    assert [each.destroy_reason for each in job.instances] == [image_copy.COPY_REFUSED] * 3
    if why == "krater failed":
        assert minutes < 40  # it doesn't bill until the start deadline


def test_a_lambda_job_whose_runner_never_starts_ends_after_three_machines(
    db_session, member, project, images, imports_on, cloud
) -> None:
    job = _lambda(db_session, member, project, images)
    make_copy(db_session, images)
    for minutes in range(600):
        _go(db_session, cloud, images, minutes, "lambda")
        cloud.tick()
        db_session.refresh(job)
        if job.state in FINISHED_JOB_STATES:
            break
        for row in job.instances:
            row.pull_served_at = row.pull_served_at or NOW + timedelta(minutes=minutes)
        db_session.commit()
    assert job.state is ComputeJobState.FAILED and "runner didn't start" in job.state_reason
    assert [each.destroy_reason for each in job.instances] == [scheduler.RUNNER_NOT_STARTED] * 3


#: Minutes between the passes below. The worker's is 1.
STEP = int(os.environ.get("KRATER_TEST_SIMULATION_STEP", "5"))


@pytest.mark.parametrize("bad_provider", ["vast", "lambda"])
def test_one_bad_copy_never_stops_other_projects(
    db_session, member, admin, weave, project, other_project, images, imports_on, fake, market, cloud, bad_provider
) -> None:
    """Three hours: one project's copy can't be pulled, and two other projects start a job every hour."""
    fakes = {"vast": fake, "lambda": cloud}
    submit = {"vast": _vast, "lambda": _lambda}
    store = FakeObjectStore()
    healthy = {"vast": other_project, "lambda": _approved(db_session, member, admin, weave, "Third Test")}
    bad = submit[bad_provider](db_session, member, project, images, name="bad")
    good = []
    make_copy(db_session, images, store)
    for minutes in range(0, 3 * 60, STEP):
        now = NOW + timedelta(minutes=minutes)
        if minutes % 60 == 0:
            for name, each in healthy.items():
                good.append((now, submit[name](db_session, member, each, images, name=f"good {name} {minutes}")))
            make_copy(db_session, images, store, now=now)
            make_copy(db_session, images, store, now=now)
        for name, each in fakes.items():
            _go(db_session, each, images, minutes, name)
        cloud.tick(STEP)
        for row in db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.destroy_requested_at.is_(None))):
            if row.job_id == bad.id:
                row.pull_failed_at = row.pull_failed_at or now
                if bad_provider == "vast":
                    said = "Error response from daemon: error from registry: Krater can't read the image now."
                    fake.set_status(row.provider_instance_id, "created", status_msg=said)
            elif row.runner_starts == 0:
                if row.provider == "vast":
                    fake.set_status(row.provider_instance_id, "running")
                row.pull_served_at = now
                row.runner_starts, row.pull_token_hash, row.pulled_at = 1, None, now
                row.runner_started_at = row.last_heartbeat_at = now
            else:
                row.job.state, row.job.ended_at = ComputeJobState.SUCCEEDED, now
        db_session.commit()

    db_session.refresh(bad)
    assert bad.state is ComputeJobState.FAILED and len(bad.instances) == image_copy.MAX_REFUSALS
    waits = [min(each.created_at for each in job.instances) - at for at, job in good]
    print(f"\nbad on {bad_provider}: {len(bad.instances)} rentals, ended after {bad.ended_at - NOW}")
    print(f"good: {len(good)} jobs, all started, longest wait {max(waits)}")
    assert max(waits) <= timedelta(minutes=STEP)


def scheduler_bad_machines(db_session, fake, images, now) -> set[str]:
    seen = []
    original = scheduler.Scheduler._bad_machines

    def spy(self):
        seen.append(original(self))
        return seen[-1]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(scheduler.Scheduler, "_bad_machines", spy)
        _pass(db_session, fake, images, provider="vast", settings=ON, now=now)
    assert seen
    return set().union(*seen)


def test_two_bad_copies_hold_a_third_project_up_only_for_a_pause(
    db_session, member, admin, weave, project, other_project, images, imports_on, fake, market
) -> None:
    bad = [_vast(db_session, member, each, images) for each in (project, other_project)]
    make_copy(db_session, images)
    make_copy(db_session, images)
    good, rentals = None, 0
    for minutes in range(0, 4 * 60, STEP):
        now = NOW + timedelta(minutes=minutes)
        if good is None and image_copy.registry_fault(db_session, now=now) is not None:
            began = now
            good = _vast(db_session, member, _approved(db_session, member, admin, weave, "Third Test"), images)
            make_copy(db_session, images, now=now)
        _go(db_session, fake, images, minutes)
        for row in db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.destroy_requested_at.is_(None))):
            if row.job in bad:
                row.pull_failed_at = row.pull_failed_at or now
            else:
                row.pulled_at, row.runner_starts, row.pull_token_hash = row.pulled_at or now, 1, None
                row.runner_started_at = row.last_heartbeat_at = now
        db_session.commit()
        rentals = sum(len(job.instances) for job in bad)
    assert min(row.created_at for row in good.instances) - began <= image_copy.FAULT_PAUSE + timedelta(minutes=10)
    assert [job.state for job in bad] == [ComputeJobState.FAILED] * 2 and rentals == 2 * image_copy.MAX_REFUSALS


def test_only_so_many_machines_pull_at_once(db_session, member, project, images, imports_on, fake) -> None:
    one = ON.model_copy(update={"compute_image_max_pulls": 1})
    first = _vast(db_session, member, project, images)
    first.created_at = NOW  # first in the queue: one transaction gives both the same time
    second = _vast(db_session, member, project, images, name="second")
    make_copy(db_session, images)
    _pass(db_session, fake, images, provider="vast", settings=one)
    db_session.refresh(second)
    assert first.state is ComputeJobState.STARTING and second.state is ComputeJobState.QUEUED
    assert "still getting their images" in second.state_reason

    row = _instance(db_session, first)
    row.runner_starts, row.pull_token_hash = 1, None  # it has its image
    db_session.commit()
    _pass(db_session, fake, images, provider="vast", settings=one, now=NOW + timedelta(minutes=1))
    db_session.refresh(second)
    assert second.state is ComputeJobState.STARTING


def test_a_job_whose_image_is_gone_fails_and_one_whose_registry_is_down_waits_a_while(
    db_session, member, project, images, fake
) -> None:
    class Down(FakeRegistry):
        said: Exception = RegistryError("Couldn't reach ghcr.io")

        def resolve_digest(self, image):
            raise self.said

    registry = Down()
    waits = _vast(db_session, member, project, images)
    late = waits.max_wait_minutes + 59
    for minutes in (0, 5, *range(late, late + scheduler.DIGEST_LOOKUPS - 2)):
        _pass(db_session, fake, registry, provider="vast", settings=ON, now=NOW + timedelta(minutes=minutes))
        if minutes < late + scheduler.DIGEST_LOOKUPS - 3:  # it asked too few times, however long ago the first was
            assert waits.state is ComputeJobState.QUEUED and "couldn't look up" in waits.state_reason
    assert waits.state is ComputeJobState.FAILED and "didn't answer" in waits.state_reason

    gone = _vast(db_session, member, project, images, name="gone")
    registry.said = ImageUnavailable("ghcr.io has no alice/train:v3.")
    _pass(db_session, fake, registry, provider="vast", settings=ON)
    assert gone.state is ComputeJobState.FAILED and gone.state_reason == "ghcr.io has no alice/train:v3."
