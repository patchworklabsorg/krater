"""The SIF built from a job's image for a provider that runs SIF files (`krater.compute.image_import`,
`KRATER_COMPUTE_IMAGE_IMPORTS`): it stays private to the project, and the job waits for it."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import stat
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from krater import providers
from krater.compute import image_import, scheduler
from krater.config import Settings, get_settings
from krater.models import ComputeEscalation, ComputeJobState, ImageImport
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import FakeRegistry, ImageDetails
from krater.services import compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, RUNNER_SHA, _events, _instance

DIGEST = "sha256:" + "d" * 64
IMAGE = "ghcr.io/alice/train:v3"
PINNED = f"ghcr.io/alice/train@{DIGEST}"
SETTINGS = Settings(
    compute_providers=["vast", "cloud"],
    compute_max_hourly_cost_cents=500,
    compute_image_imports=True,
    compute_pin_image_digest=True,
    compute_store_capacity_gb=100,
)
DETAILS = ImageDetails(
    digest=DIGEST, platform_digest=None, platform="linux/amd64", created=None, size_bytes=0, layers=0
)


@pytest.fixture
def imports_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    monkeypatch.setattr(get_settings(), "compute_pin_image_digest", True)


@pytest.fixture
def registry() -> FakeRegistry:
    registry = FakeRegistry()
    registry.add(IMAGE, DETAILS)
    return registry


@pytest.fixture
def sif_cloud(monkeypatch):
    vast = providers.registered()["vast"]
    cloud = dataclasses.replace(
        vast,
        name="cloud",
        title="Test Cloud",
        capabilities=dataclasses.replace(vast.capabilities, bids=False, outbid_pauses=False, ssh=False),
        runs_sif=True,
    )
    monkeypatch.setitem(providers._REGISTRY, "cloud", cloud)
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])
    return cloud


def _submit(db_session, member, project, registry, **overrides):
    spec = {
        "name": "train",
        "image": IMAGE,
        "command": "python train.py",
        "gpu_names": ("RTX 3060",),
        "target_microusd": 70_000,
        "max_microusd": 100_000,
        "provider": "cloud",
        **overrides,
    }
    return compute_jobs.submit_job(
        db_session,
        member,
        project=project,
        spec=JobSpec(**spec),
        cap_cents=500,
        now=NOW,
        weave_client=current_weave[0],
        registry=registry,
    )


def _pass(db_session, fake, registry, *, provider="cloud", settings=SETTINGS, now=NOW, image_store=None) -> None:
    scheduler.Scheduler(
        db_session,
        fake.client(),
        settings,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=registry,
        image_store=image_store,
        provider=providers.registered()[provider],
    ).run()


def _import(db_session, registry, builder=None, store=None, now=NOW) -> ImageImport | None:
    return image_import.run_next(
        db_session,
        builder or image_import.FakeBuilder(),
        store or FakeObjectStore(),
        registry,
        SETTINGS,
        clock=lambda: now,
    )


def test_imports_need_pinning() -> None:
    with pytest.raises(ValidationError, match="KRATER_COMPUTE_PIN_IMAGE_DIGEST"):
        Settings(compute_image_imports=True)


# -- Submit ------------------------------------------------------------------------------------------------


def test_a_sif_provider_takes_jobs_only_with_imports_on(db_session, member, project, registry, sif_cloud) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, registry)
    assert refused.value.errors["provider"] == (
        "Test Cloud runs only Apptainer images, and Krater doesn't build them here."
    )


def test_a_sif_provider_needs_the_images_digest(db_session, member, project, registry, sif_cloud, imports_on) -> None:  # noqa: F811
    registry.fail = "registry down"
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, registry)
    assert refused.value.errors["image"].startswith(f"Krater couldn't look up {IMAGE} in its registry")


def test_a_projects_jobs_on_one_digest_share_one_import(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    first = _submit(db_session, member, project, registry)
    second = _submit(db_session, member, project, registry, name="again")

    assert first.image_import_id is not None and first.image_import_id == second.image_import_id
    row = db_session.get(ImageImport, first.image_import_id)
    assert (row.state, row.source_digest, row.source_image) == (IMPORT_PENDING, DIGEST, IMAGE)
    assert row.project_id == project.id and row.needs_sif is True


def test_another_project_never_gets_a_projects_sif(
    db_session,
    member,
    project,
    other_project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    mine = _submit(db_session, member, project, registry).image_import
    _import(db_session, registry)
    assert mine.state == IMPORT_READY

    # The same digest, named by someone who may only have seen it written down.
    registry.add(f"ghcr.io/mallory/x@{DIGEST}", DETAILS)
    theirs = _submit(db_session, member, other_project, registry, image=f"ghcr.io/mallory/x@{DIGEST}").image_import

    assert theirs.id != mine.id and theirs.state == IMPORT_PENDING and theirs.sif_key is None
    builder = image_import.FakeBuilder()
    _import(db_session, registry, builder)
    assert builder.builds == [f"ghcr.io/mallory/x@{DIGEST}"]  # from their own source, never from the stored SIF
    assert theirs.sif_key != mine.sif_key


# -- The import --------------------------------------------------------------------------------------------


def test_the_import_builds_the_sif_into_the_private_bucket(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    _submit(db_session, member, project, registry)
    builder, store = image_import.FakeBuilder(sif=b"a sif"), FakeObjectStore()

    row = _import(db_session, registry, builder, store)

    assert row.state == IMPORT_READY and builder.builds == [PINNED]
    assert row.sif_key == f"{image_import.project_prefix(project.id)}{'d' * 64}/{row.sif_sha256}.sif"
    assert str(project.id) not in row.sif_key
    # The machine refuses a file whose checksum differs, so both describe exactly what is stored.
    stored = store.read_prefix(row.sif_key, 100)
    assert stored == b"a sif"
    assert row.sif_sha256 == hashlib.sha256(stored).hexdigest() and row.sif_bytes == len(stored)


def test_nothing_is_built_or_stored_while_the_bucket_is_public(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    _submit(db_session, member, project, registry)
    builder, store = image_import.FakeBuilder(), FakeObjectStore()
    store.public = True

    row = _import(db_session, registry, builder, store)

    assert row.state == IMPORT_PENDING and "without a login" in row.error
    assert builder.builds == [] and store.list_prefix("") == []


def test_a_bucket_made_public_during_the_build_gets_no_sif(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    _submit(db_session, member, project, registry)
    store = FakeObjectStore()

    class Slow(image_import.FakeBuilder):
        def build_sif(self, source: str, path: str) -> None:
            super().build_sif(source, path)
            store.public = True

    row = _import(db_session, registry, Slow(), store)
    assert row.state == IMPORT_PENDING and store.list_prefix("") == []


def test_an_import_whose_storage_refuses_is_tried_again(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    class Down(FakeObjectStore):
        def upload_file(self, key: str, path: str) -> None:
            raise StorageUnavailableError("storage down")

    _submit(db_session, member, project, registry)
    row = _import(db_session, registry, store=Down())
    assert row.state == IMPORT_PENDING and "storage down" in row.error


def test_an_internal_host_is_never_fetched(db_session, member, project, registry, sif_cloud, imports_on) -> None:  # noqa: F811
    _submit(db_session, member, project, registry)
    registry.unsafe.add("ghcr.io")
    builder = image_import.FakeBuilder()

    row = _import(db_session, registry, builder)

    assert builder.builds == [] and "isn't a public address" in row.error


def test_any_error_counts_as_a_try_and_the_log_names_no_image(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,
    monkeypatch,  # noqa: F811
) -> None:
    logged = []
    # Alembic's logging config switches loggers off in tests, so `caplog` would see nothing.
    monkeypatch.setattr(image_import.logger, "warning", lambda said, *args: logged.append(said % args))

    class Broken(image_import.FakeBuilder):
        def build_sif(self, source: str, path: str) -> None:
            raise OSError(f"no space left for {source}\x00")

    _submit(db_session, member, project, registry)
    row = _import(db_session, registry, Broken())
    assert row.state == IMPORT_PENDING and row.error == f"OSError: no space left for {PINNED}"
    assert str(row.id) in logged[0] and "alice" not in logged[0]


def test_a_try_that_never_finished_counts(db_session, member, project, registry, sif_cloud, imports_on) -> None:  # noqa: F811
    job = _submit(db_session, member, project, registry)
    row = db_session.get(ImageImport, job.image_import_id)
    row.attempts = image_import.MAX_ATTEMPTS  # the worker was stopped during each try
    db_session.commit()

    builder = image_import.FakeBuilder()
    row = _import(db_session, registry, builder)

    assert row.state == IMPORT_FAILED and builder.builds == []


# -- The scheduler -----------------------------------------------------------------------------------------


def test_a_build_the_worker_stopped_uses_no_try(db_session, member, project, registry, sif_cloud, imports_on) -> None:  # noqa: F811
    _submit(db_session, member, project, registry)

    class Stopping(image_import.FakeBuilder):
        def build_sif(self, source: str, path: str) -> None:
            raise image_import.ImportStopped

    for _ in range(image_import.MAX_ATTEMPTS + 1):
        assert _import(db_session, registry, Stopping()) is None
    row = db_session.scalars(sa.select(ImageImport)).one()
    assert (row.state, row.attempts, row.error) == (IMPORT_PENDING, 0, None)
    assert _import(db_session, registry).state == IMPORT_READY


def test_a_worker_that_isnt_ready_uses_no_try(db_session, member, project, registry, sif_cloud, imports_on) -> None:  # noqa: F811
    _submit(db_session, member, project, registry)
    builder = image_import.FakeBuilder()

    def prepare() -> None:
        raise image_import.NotReady("no")

    with pytest.raises(image_import.NotReady):
        image_import.run_next(
            db_session, builder, FakeObjectStore(), registry, SETTINGS, clock=lambda: NOW, prepare=prepare
        )
    row = db_session.scalars(sa.select(ImageImport)).one()
    assert (row.state, row.attempts, builder.builds) == (IMPORT_PENDING, 0, [])


def test_a_job_waits_for_its_sif_then_launches_with_it(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,
    monkeypatch,  # noqa: F811
) -> None:
    launches = []

    def create_request(launch):
        launches.append(launch)
        return sif_cloud.create_request(launch)  # the cloud here is Vast under another name

    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(sif_cloud, create_request=create_request))
    job = _submit(db_session, member, project, registry)

    _pass(db_session, fake, registry)
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED and job.instances == []
    assert job.state_reason == "Waiting: Krater is building its image for this provider."

    _import(db_session, registry)
    # The member's tag moving on changes nothing: the job keeps the digest it was queued with.
    registry.digests[IMAGE] = "sha256:" + "e" * 64
    _pass(db_session, fake, registry)

    db_session.refresh(job)
    assert job.state is ComputeJobState.STARTING
    assert [(launch.image, launch.sif_key) for launch in launches] == [(PINNED, job.image_import.sif_key)]
    instance = _instance(db_session, job)
    assert instance.image_digest == DIGEST and instance.image_pinned is True


def test_the_wait_for_the_sif_doesnt_count_toward_the_max_wait(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry, max_wait_minutes=10, on_max_wait=ComputeEscalation.CANCEL)
    clock = [NOW]

    class Slow(image_import.FakeBuilder):
        def build_sif(self, source: str, path: str) -> None:
            super().build_sif(source, path)
            clock[0] += timedelta(minutes=45)

    row = image_import.run_next(db_session, Slow(), FakeObjectStore(), registry, SETTINGS, clock=lambda: clock[0])
    assert row.finished_at == NOW + timedelta(minutes=45)  # when the build ended, not when it began

    _pass(db_session, fake, registry, now=clock[0] + timedelta(minutes=1))

    db_session.refresh(job)
    assert job.state is ComputeJobState.STARTING


def test_a_compute_halt_after_the_build_doesnt_use_up_the_max_wait(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry)
    _import(db_session, registry, now=NOW + timedelta(hours=2))
    db_session.refresh(job)
    # The halt moves `queued_at` on, so the wait must already count from the build's end there.
    assert job.queued_at == NOW + timedelta(hours=2)


def test_jobs_that_waited_for_one_import_start_in_the_order_they_were_submitted(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    later = _submit(db_session, member, project, registry, name="later")
    first = _submit(db_session, member, project, registry, name="first")
    _import(db_session, registry, now=NOW + timedelta(hours=1))
    # Written in the other order, one at a time, so that a query without the tie-breaker can't pass by luck.
    for job, submitted in ((later, NOW + timedelta(minutes=1)), (first, NOW)):
        db_session.refresh(job)
        job.created_at = submitted
        db_session.commit()
    assert later.queued_at == first.queued_at

    started = []

    class Recorder(scheduler.Scheduler):
        def _start_one(self, job, taken):
            started.append(job.name)
            return False

    Recorder(
        db_session,
        fake.client(),
        SETTINGS,
        now=NOW + timedelta(hours=1),
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=registry,
        provider=providers.registered()["cloud"],
    )._start_queued()
    assert started == ["first", "later"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_run_that_another_took_over_from_changes_nothing(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,
    fails,  # noqa: F811
) -> None:
    _submit(db_session, member, project, registry)
    store, done = FakeObjectStore(), []

    class Overtaken(image_import.FakeBuilder):
        """Its worker looked dead, so a second run built the same image while this one was still going."""

        def build_sif(self, source: str, path: str) -> None:
            done.append(_import(db_session, registry, image_import.FakeBuilder(sif=b"second"), store))
            if fails:
                raise OSError("late")
            super().build_sif(source, path)

    assert _import(db_session, registry, Overtaken(sif=b"first"), store) is None

    row = done[0]
    db_session.refresh(row)
    assert row.state == IMPORT_READY and row.error is None
    assert row.sif_sha256 == hashlib.sha256(b"second").hexdigest()
    assert store.read_prefix(row.sif_key, 100) == b"second"


def test_an_import_that_keeps_failing_fails_its_jobs(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry)
    builder = image_import.FakeBuilder(fail="apptainer build failed: dial tcp 10.0.0.5:443: refused")

    now = NOW
    for attempt in range(1, image_import.MAX_ATTEMPTS + 1):
        row = _import(db_session, registry, builder, now=now)
        assert row.attempts == attempt
        if attempt < image_import.MAX_ATTEMPTS:
            # Not every minute: an outage of a few minutes would use up every try.
            assert _import(db_session, registry, builder, now=row.next_try_at - timedelta(seconds=1)) is None
            now = row.next_try_at
        assert row.state == (IMPORT_FAILED if attempt == image_import.MAX_ATTEMPTS else IMPORT_PENDING)
    assert row.error == "apptainer build failed: dial tcp 10.0.0.5:443: refused"
    assert _import(db_session, registry, builder, now=now + timedelta(days=1)) is None  # nothing left to try
    assert now - NOW > timedelta(hours=1)

    _pass(db_session, fake, registry)
    db_session.refresh(job)
    assert job.state is ComputeJobState.FAILED and job.instances == []
    # The tool's words stay with admins.
    assert job.state_reason == "Krater couldn't build its image for this provider. An admin has been told."
    assert "image_import_failed" in _events(db_session, job)

    # A new job on the same digest tries again, from its own image: the outage, or the first image, may be the problem.
    registry.add("docker.io/bob/train:v1", DETAILS)
    again = _submit(db_session, member, project, registry, name="again", image="docker.io/bob/train:v1")
    assert again.image_import_id == row.id
    db_session.refresh(row)
    assert (row.state, row.attempts, row.error, row.source_image) == (
        IMPORT_PENDING,
        0,
        None,
        "docker.io/bob/train:v1",
    )


def test_with_imports_turned_off_a_waiting_job_fails(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry)
    off = Settings(compute_providers=["vast", "cloud"], compute_max_hourly_cost_cents=500)

    _pass(db_session, fake, registry, settings=off)

    db_session.refresh(job)
    assert job.state is ComputeJobState.FAILED and job.instances == []
    assert job.state_reason == "Test Cloud runs only Apptainer images, and Krater doesn't build them here."


# -- The tool ----------------------------------------------------------------------------------------------


def _tool(folder, name: str, body: str) -> None:
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
def test_apptainer_gets_the_pinned_image_and_none_of_the_workers_secrets(tmp_path, monkeypatch) -> None:
    bin_dir, log = tmp_path / "bin", tmp_path / "log"
    bin_dir.mkdir()
    _tool(bin_dir, "apptainer", f'echo "$*" > {log}\nenv >> {log}\nprintf SIF > "$5"\n')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("KRATER_VAST_API_KEY", "s3cret")
    monkeypatch.setenv("https_proxy", "http://egress:3128")
    monkeypatch.setenv("HOME", "/home/with-a-docker-login")

    image_import.ApptainerBuilder(work_dir=str(tmp_path)).build_sif(PINNED, str(tmp_path / "out.sif"))

    said = log.read_text()
    assert said.splitlines()[0] == f"build --force --arch amd64 {tmp_path / 'out.sif'} docker://{PINNED}"
    assert "https_proxy=http://egress:3128" in said
    assert "s3cret" not in said and "/home/with-a-docker-login" not in said
    assert (tmp_path / "out.sif").read_bytes() == b"SIF"


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
def test_a_tool_that_fails_or_is_missing_says_so(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    builder = image_import.ApptainerBuilder(work_dir=str(tmp_path))

    with pytest.raises(image_import.ImportFailed, match="apptainer isn't installed"):
        builder.build_sif(PINNED, str(tmp_path / "out.sif"))
    _tool(bin_dir, "apptainer", 'printf "UNAUTHORIZED: authentication required \\377" >&2\nexit 1\n')
    with pytest.raises(image_import.ImportFailed, match="apptainer build failed: UNAUTHORIZED"):
        builder.build_sif(PINNED, str(tmp_path / "out.sif"))


def test_a_ready_sif_that_left_the_storage_is_built_again_before_a_machine_is_rented(
    db_session, member, project, registry, imports_on, sif_cloud, fake
) -> None:
    job = _submit(db_session, member, project, registry)
    row = _import(db_session, registry, store=FakeObjectStore())
    assert row.state == IMPORT_READY
    current = FakeObjectStore()  # the settings name another store now

    _pass(db_session, fake, registry, image_store=current)
    db_session.refresh(row)
    assert (row.state, job.state, fake.instances) == (IMPORT_PENDING, ComputeJobState.QUEUED, {})
    assert "building its image" in job.state_reason

    _import(db_session, registry, store=current)
    assert row.state == IMPORT_READY and row.error is None and current.head(row.sif_key) is not None
    _pass(db_session, fake, registry, image_store=current)
    assert job.state is ComputeJobState.STARTING


def test_a_sif_that_goes_away_each_time_fails_in_the_end(
    db_session, member, project, registry, imports_on, sif_cloud, fake
) -> None:
    # As when the import worker stores in another place than the scheduler looks.
    job = _submit(db_session, member, project, registry)
    for _ in range(image_import.MAX_ATTEMPTS + 1):
        row = _import(db_session, registry, store=FakeObjectStore())
        _pass(db_session, fake, registry, image_store=FakeObjectStore())
    db_session.refresh(job)
    assert row.state == IMPORT_FAILED and "not in the storage" in row.error
    assert job.state is ComputeJobState.FAILED and fake.instances == {}


@pytest.mark.parametrize("problem", ["error", "silence"])
def test_storage_that_doesnt_answer_doesnt_mean_the_sif_is_gone(
    db_session, member, project, registry, imports_on, sif_cloud, fake, monkeypatch, problem
) -> None:
    for name in ("one", "two"):
        _submit(db_session, member, project, registry, name=name)
    row = _import(db_session, registry)
    asked, over = [], threading.Event()

    def head(key):
        asked.append(key)
        if problem == "silence":
            over.wait(20)
        raise StorageUnavailableError("down")

    monkeypatch.setattr(scheduler, "STORED_CHECK_SECONDS", 0.2)
    _pass(db_session, fake, registry, image_store=SimpleNamespace(head=head))
    over.set()
    db_session.refresh(row)
    assert row.state == IMPORT_READY and len(asked) == 1  # asked once in the pass
