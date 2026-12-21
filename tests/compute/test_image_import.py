"""Patchwork's copy of each job's image (`krater.compute.image_import`, `KRATER_COMPUTE_IMAGE_IMPORTS`): the job waits
for the copy, runs only the copy, and fails when the copy can't be made."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import stat
from datetime import timedelta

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
COPY = f"ghcr.io/patchworklabsorg/jobs/ghcr.io/alice/train@{DIGEST}"
SETTINGS = Settings(
    compute_mode="vast",
    compute_max_hourly_cost_cents=500,
    compute_image_imports=True,
    compute_pin_image_digest=True,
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
    registry.details[COPY] = DETAILS  # the copy is public: a machine can pull it
    return registry


def _submit(db_session, member, project, registry, **overrides):
    spec = {
        "name": "train",
        "image": IMAGE,
        "command": "python train.py",
        "gpu_names": ("RTX 3060",),
        "target_microusd": 70_000,
        "max_microusd": 100_000,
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


def _pass(db_session, client, registry, *, settings=SETTINGS, now=NOW):
    return scheduler.run_pass(
        db_session,
        client,
        settings,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=registry,
    )


def _import(db_session, registry, importer=None, store=None, settings=SETTINGS, now=NOW) -> ImageImport | None:
    return image_import.run_next(
        db_session, importer or image_import.FakeImporter(), store or FakeObjectStore(), registry, settings, now=now
    )


def test_imports_need_pinning() -> None:
    with pytest.raises(ValidationError, match="KRATER_COMPUTE_PIN_IMAGE_DIGEST"):
        Settings(compute_image_imports=True)


# -- Submit ------------------------------------------------------------------------------------------------


def test_with_imports_off_a_job_runs_its_image_as_named(db_session, member, project, registry) -> None:  # noqa: F811
    job = _submit(db_session, member, project, registry)
    assert job.image_import_id is None
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ImageImport)) == 0


def test_jobs_on_one_digest_share_one_import(db_session, member, project, registry, imports_on) -> None:  # noqa: F811
    first = _submit(db_session, member, project, registry)
    second = _submit(db_session, member, project, registry, name="again")

    assert first.image_import_id is not None and first.image_import_id == second.image_import_id
    row = db_session.get(ImageImport, first.image_import_id)
    assert (row.state, row.source_digest, row.source_image) == (IMPORT_PENDING, DIGEST, IMAGE)


def test_an_image_the_registry_cant_resolve_runs_as_named_on_docker_providers(
    db_session,
    member,
    project,
    registry,
    imports_on,  # noqa: F811
) -> None:
    registry.fail = "registry down"
    assert _submit(db_session, member, project, registry).image_import_id is None


# -- The scheduler -----------------------------------------------------------------------------------------


def test_a_job_waits_for_its_copy_then_runs_only_the_copy(
    db_session,
    member,
    project,
    client,
    fake,
    registry,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry)

    _pass(db_session, client, registry)
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED and job.instances == []
    assert job.state_reason == "Waiting: Krater is copying its image into Patchwork's registry."
    assert fake.instances == {}

    importer, store = image_import.FakeImporter(), FakeObjectStore()
    row = _import(db_session, registry, importer, store)
    assert row.state == IMPORT_READY and row.patchwork_ref == COPY
    assert importer.copies == [(f"ghcr.io/alice/train@{DIGEST}", COPY)]
    # Only Docker providers are enabled: no SIF is built.
    assert importer.builds == [] and row.sif_key is None and store.list_prefix("") == []

    # The member's tag moving on changes nothing: the machine gets the copy, at the digest it was queued with.
    registry.digests[IMAGE] = "sha256:" + "e" * 64
    _pass(db_session, client, registry)
    instance = _instance(db_session, job)
    assert fake.instances[instance.provider_instance_id]["image"] == COPY
    assert instance.image_digest == DIGEST and instance.image_pinned is True


def test_the_wait_for_the_copy_doesnt_count_toward_the_max_wait(
    db_session,
    member,
    project,
    client,
    registry,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry, max_wait_minutes=10, on_max_wait=ComputeEscalation.CANCEL)
    later = NOW + timedelta(minutes=45)
    _import(db_session, registry, now=later)

    _pass(db_session, client, registry, now=later + timedelta(minutes=1))

    db_session.refresh(job)
    assert job.state is ComputeJobState.STARTING


def test_with_imports_turned_off_a_waiting_job_runs_its_image(
    db_session,
    member,
    project,
    client,
    fake,
    registry,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry)

    _pass(db_session, client, registry, settings=Settings(compute_mode="vast", compute_max_hourly_cost_cents=500))

    instance = _instance(db_session, job)
    assert fake.instances[instance.provider_instance_id]["image"] == IMAGE


def test_a_copy_that_keeps_failing_fails_its_jobs(db_session, member, project, client, registry, imports_on) -> None:  # noqa: F811
    job = _submit(db_session, member, project, registry)
    importer = image_import.FakeImporter(fail="crane copy failed: dial tcp 10.0.0.5:443: refused")

    for attempt in range(1, image_import.MAX_ATTEMPTS + 1):
        row = _import(db_session, registry, importer)
        assert row.attempts == attempt
        assert row.state == (IMPORT_FAILED if attempt == image_import.MAX_ATTEMPTS else IMPORT_PENDING)
    assert row.error == "crane copy failed: dial tcp 10.0.0.5:443: refused"
    assert _import(db_session, registry, importer) is None  # nothing left to try

    _pass(db_session, client, registry)
    db_session.refresh(job)
    assert job.state is ComputeJobState.FAILED and job.instances == []
    # The tool's words stay with admins.
    assert job.state_reason == "Krater couldn't copy its image into Patchwork's registry. An admin has been told why."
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


def test_a_copy_machines_cant_pull_isnt_ready(db_session, member, project, registry, imports_on) -> None:  # noqa: F811
    _submit(db_session, member, project, registry)
    registry.missing.add(COPY)  # a new package on ghcr.io is private

    row = _import(db_session, registry)

    assert row.state == IMPORT_PENDING
    assert row.error.startswith(f"{COPY} can't be pulled without a login")
    assert "make the package public" in row.error


def test_an_internal_host_is_never_fetched(db_session, member, project, registry, imports_on) -> None:  # noqa: F811
    _submit(db_session, member, project, registry)
    registry.unsafe.add("ghcr.io")
    importer = image_import.FakeImporter()

    row = _import(db_session, registry, importer)

    assert importer.copies == [] and "isn't a public address" in row.error


def test_any_error_counts_as_a_try(db_session, member, project, registry, imports_on) -> None:  # noqa: F811
    class Broken(image_import.FakeImporter):
        def copy(self, source: str, target: str) -> None:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    _submit(db_session, member, project, registry)
    row = _import(db_session, registry, Broken())
    assert row.state == IMPORT_PENDING and row.error.startswith("UnicodeDecodeError")


def test_a_try_that_never_finished_counts(db_session, member, project, registry, imports_on) -> None:  # noqa: F811
    job = _submit(db_session, member, project, registry)
    row = db_session.get(ImageImport, job.image_import_id)
    row.attempts = image_import.MAX_ATTEMPTS  # the worker was stopped during each try
    db_session.commit()

    importer = image_import.FakeImporter()
    row = _import(db_session, registry, importer)

    assert row.state == IMPORT_FAILED and importer.copies == []


# -- Providers that run only SIF files ---------------------------------------------------------------------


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


SIF_SETTINGS = Settings(
    compute_providers=["vast", "cloud"],
    compute_max_hourly_cost_cents=500,
    compute_image_imports=True,
    compute_pin_image_digest=True,
)


def test_a_sif_provider_takes_jobs_only_with_imports_on(db_session, member, project, registry, sif_cloud) -> None:  # noqa: F811
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, registry, provider="cloud")
    assert refused.value.errors["provider"] == (
        "Test Cloud runs only Apptainer images, and Krater doesn't build them here."
    )


def test_a_sif_provider_needs_the_images_digest(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    assert _submit(db_session, member, project, registry, provider="cloud").image_import_id is not None

    registry.fail = "registry down"
    with pytest.raises(ValidationFailed) as refused:
        _submit(db_session, member, project, registry, provider="cloud", name="again")
    assert refused.value.errors["image"].startswith(f"Krater couldn't look up {IMAGE} in its registry")


def test_with_a_sif_provider_on_the_import_builds_and_stores_the_sif(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    _submit(db_session, member, project, registry, provider="cloud")
    importer, store = image_import.FakeImporter(sif=b"a sif"), FakeObjectStore()

    row = _import(db_session, registry, importer, store, settings=SIF_SETTINGS)

    assert row.state == IMPORT_READY and importer.builds == [COPY]
    assert row.sif_key == f"images/{'d' * 64}.sif"
    assert row.sif_sha256 == hashlib.sha256(b"a sif").hexdigest() and row.sif_bytes == 5
    assert store.read_prefix(row.sif_key, 100) == b"a sif"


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

    _submit(db_session, member, project, registry, provider="cloud")
    row = _import(db_session, registry, store=Down(), settings=SIF_SETTINGS)
    assert row.state == IMPORT_PENDING and "storage down" in row.error


def test_a_sif_providers_machine_is_launched_with_the_sif(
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
        return vast_request(launch)  # the cloud here is Vast under another name

    vast_request = sif_cloud.create_request
    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(sif_cloud, create_request=create_request))
    job = _submit(db_session, member, project, registry, provider="cloud")
    _import(db_session, registry, settings=SIF_SETTINGS)

    scheduler.Scheduler(
        db_session,
        fake.client(),
        SIF_SETTINGS,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=registry,
        provider=providers.registered()["cloud"],
    ).run()

    db_session.refresh(job)
    assert job.state is ComputeJobState.STARTING
    assert [(launch.image, launch.sif_key) for launch in launches] == [(COPY, f"images/{'d' * 64}.sif")]


def test_a_sif_job_on_a_copy_made_without_a_sif_builds_it(
    db_session,
    member,
    project,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    first = _submit(db_session, member, project, registry, provider="vast")  # the copy only
    row = _import(db_session, registry, settings=SIF_SETTINGS)
    assert row.state == IMPORT_READY and row.sif_key is None and row.ready_for(True) is False

    again = _submit(db_session, member, project, registry, provider="cloud", name="again")
    assert again.image_import_id == first.image_import_id
    db_session.refresh(row)
    assert (row.state, row.needs_sif) == (IMPORT_PENDING, True)

    importer = image_import.FakeImporter()
    row = _import(db_session, registry, importer, settings=SIF_SETTINGS)
    assert row.state == IMPORT_READY and row.sif_key is not None and importer.builds == [COPY]


def test_with_imports_turned_off_a_waiting_sif_job_fails(
    db_session,
    member,
    project,
    fake,
    registry,
    sif_cloud,
    imports_on,  # noqa: F811
) -> None:
    job = _submit(db_session, member, project, registry, provider="cloud")
    off = Settings(compute_providers=["vast", "cloud"], compute_max_hourly_cost_cents=500)

    scheduler.Scheduler(
        db_session,
        fake.client(),
        off,
        now=NOW,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=registry,
        provider=providers.registered()["cloud"],
    ).run()

    db_session.refresh(job)
    assert job.state is ComputeJobState.FAILED and job.instances == []
    assert job.state_reason == "Test Cloud runs only Apptainer images, and Krater doesn't build them here."


# -- Names -------------------------------------------------------------------------------------------------


def test_copies_keep_the_source_registry_and_repository() -> None:
    assert image_import.target_ref("ghcr.io/patchworklabsorg/jobs/", "ubuntu:24.04", DIGEST) == (
        f"ghcr.io/patchworklabsorg/jobs/docker.io/library/ubuntu@{DIGEST}"
    )
    assert image_import.target_ref("ghcr.io/patchworklabsorg/jobs", "nvcr.io/nvidia/pytorch:24.05-py3", DIGEST) == (
        f"ghcr.io/patchworklabsorg/jobs/nvcr.io/nvidia/pytorch@{DIGEST}"
    )
    assert image_import.target_ref("ghcr.io/patchworklabsorg/jobs", "reg.example.com:5000/a/b:v1", DIGEST) == (
        f"ghcr.io/patchworklabsorg/jobs/reg.example.com_5000/a/b@{DIGEST}"
    )


# -- The tools ---------------------------------------------------------------------------------------------


def _tool(folder, name: str, body: str) -> None:
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def test_the_tools_get_the_login_without_it_on_a_command_line(tmp_path, monkeypatch) -> None:
    bin_dir, log = tmp_path / "bin", tmp_path / "log"
    bin_dir.mkdir()
    _tool(bin_dir, "crane", f'echo "crane $* stdin=$(cat) config=${{DOCKER_CONFIG:+set}}" >> {log}\n')
    _tool(
        bin_dir,
        "apptainer",
        f'echo "apptainer $* user=$APPTAINER_DOCKER_USERNAME pass=$APPTAINER_DOCKER_PASSWORD" >> {log}\n'
        'printf SIF > "$5"\n',
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    tools = image_import.ToolImporter(user="bot", token="s3cret", work_dir=str(tmp_path))

    tools.copy(f"ghcr.io/alice/train@{DIGEST}", COPY)
    tools.build_sif(COPY, str(tmp_path / "out.sif"))

    lines = log.read_text().splitlines()
    assert lines[0] == "crane auth login ghcr.io -u bot --password-stdin stdin=s3cret config=set"
    assert lines[1].startswith(f"crane copy ghcr.io/alice/train@{DIGEST} {COPY}")
    assert lines[2] == (
        f"apptainer build --force --arch amd64 {tmp_path / 'out.sif'} docker://{COPY} user=bot pass=s3cret"
    )
    assert all("s3cret" not in line.split(" stdin=")[0].split(" user=")[0] for line in lines)
    assert (tmp_path / "out.sif").read_bytes() == b"SIF"


def test_a_tool_that_fails_or_is_missing_says_so(tmp_path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _tool(bin_dir, "crane", 'printf "UNAUTHORIZED: authentication required \\377" >&2\nexit 1\n')
    monkeypatch.setenv("PATH", str(bin_dir))
    tools = image_import.ToolImporter(user="bot", token="t", work_dir=str(tmp_path))

    with pytest.raises(image_import.ImportFailed, match="crane auth failed: UNAUTHORIZED"):
        tools.copy(f"ghcr.io/alice/train@{DIGEST}", COPY)
    with pytest.raises(image_import.ImportFailed, match="apptainer isn't installed"):
        tools.build_sif(COPY, str(tmp_path / "out.sif"))
