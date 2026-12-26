"""Building a SIF from an approved definition file (`krater.compute.definition_build`), and the jobs that run it."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import io
import os
import subprocess
import urllib.error
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import (
    build_machine,
    definition_build,
    image_cleanup,
    image_import,
    image_room,
    offers,
    runner_api,
    scheduler,
    sif,
)
from krater.compute.image_import import project_prefix
from krater.compute.image_room import Room
from krater.config import Settings, get_settings
from krater.models import (
    AuditEvent,
    ComputeInstance,
    ComputeJobKind,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
    ImageImport,
    Project,
    ProjectStatus,
    StorageUsage,
    User,
)
from krater.models.definition_file import BUILD_FAILED, BUILD_READY, BUILD_UPLOADED, BUILD_WAITING
from krater.models.image_import import IMPORT_PENDING, IMPORT_READY
from krater.registry import FakeRegistry
from krater.services import (
    compute_inputs,
    compute_jobs,
    compute_settings,
    compute_watch,
    definition_files,
    funding_holds,
    project_files,
)
from krater.services.actor import Actor
from krater.services.compute_jobs import JobSpec
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed, VerificationRequired
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from tests.compute.conftest import current_weave, new_project
from tests.compute.test_scheduler import NOW, RUNNER_SHA, _events

TEXT = "Bootstrap: docker\nFrom: ubuntu@sha256:" + "a" * 64 + "\n%post\n    true\n"
SETTINGS = Settings(
    compute_providers=["vast", "cloud"], compute_max_hourly_cost_cents=500, compute_definition_files=True
)
SIF = b"#!/usr/bin/env run-singularity\n".ljust(32, b"\0") + b"SIF_MAGIC\0" + b"01\0" + b"02\0" + b"content"


class FakeDefinitionBuilder:
    def __init__(self) -> None:
        self.started: list[definition_build.BuildRequest] = []
        self.stopped: list[str] = []

    def start(self, request):
        self.started.append(request)
        return f"vm-{len(self.started)}"

    def stop(self, ref):
        self.stopped.append(ref)


@pytest.fixture(autouse=True)
def sif_cloud(monkeypatch):
    """Definition files on, and a provider that runs SIF files beside Vast."""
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
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)


@pytest.fixture
def store() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def builder() -> FakeDefinitionBuilder:
    return FakeDefinitionBuilder()


@pytest.fixture
def approved(db_session, member, admin, project):
    return _approved(db_session, member, admin, project)


def _approved(db_session, member, admin, project, text=TEXT):
    definition = definition_files.submit(db_session, member, project=project, content=text, now=NOW)
    definition_files.decide(db_session, admin, definition=definition, approve=True, reason="ok", now=NOW)
    return definition


def _room(*stores, capacity=10**15) -> Room:
    return Room(stores, capacity, 40)


def _start(db_session, admin, definition, store, builder, now=NOW, room=None, files=None):
    return definition_build.start(
        db_session,
        admin,
        definition=definition,
        weave_client=current_weave[0],
        store=store,
        files=files or store,
        room=room or _room(store),
        builder=builder,
        now=now,
    )


def _begin(db_session, store, build, size, now=NOW, files=None, room=None):
    return definition_build.begin_upload(
        db_session, store, build, size, files=files or store, room=room or _room(store), now=now
    )


def _upload(db_session, store, ticket, content=SIF, now=NOW):
    build = definition_build.authenticate(db_session, ticket, now=now)
    _begin(db_session, store, build, len(content), now=now)
    definition_build.complete(db_session, store, build, ["etag"])
    store.put_bytes(definition_build.key_for(build), content)
    return build


def _ready(db_session, admin, definition, store, builder, *, content=SIF, now=NOW):
    _, ticket = _start(db_session, admin, definition, store, builder, now=now)
    _upload(db_session, store, ticket, content, now=now)
    build = definition_build.check_next(db_session, store, builder, clock=lambda: now)
    assert build.state == BUILD_READY, build.error
    return build


def _submit(db_session, member, project, definition, **overrides):
    spec = {
        "name": "train",
        "image": "",
        "command": "llama-server",
        "gpu_names": ("RTX 3060",),
        "target_microusd": 70_000,
        "max_microusd": 100_000,
        "provider": "cloud",
        "interruptible": False,
        "definition_id": definition.id,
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
        registry=FakeRegistry(),
    )


def _pass(db_session, fake, settings=SETTINGS, now=NOW, image_store=None) -> None:
    scheduler.Scheduler(
        db_session,
        fake.client(),
        settings,
        now=now,
        runner_sha256=RUNNER_SHA,
        weave_client=current_weave[0],
        registry=FakeRegistry(),
        provider=providers.registered()["cloud"],
        image_store=image_store,
    ).run()


# -- Starting ------------------------------------------------------------------------------------------------------


def test_a_build_opens_with_a_ticket_that_is_kept_only_as_a_hash(db_session, admin, approved, store, builder) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)

    assert (build.state, build.expires_at, build.builder_ref) == (BUILD_WAITING, NOW + timedelta(hours=6), "vm-1")
    assert build.ticket_hash == hashlib.sha256(ticket.encode()).hexdigest()
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "definition_build_started")).one()
    assert event.payload["content_sha256"] == approved.content_sha256
    assert ticket not in str(event.payload) + repr(builder.started[0]) + repr(build)


def test_only_an_admin_starts_a_build(db_session, member, make_actor, approved, store, builder) -> None:
    from krater.services.actor import GROUP_MEMBER, GROUP_REVIEWER

    for actor in (member, make_actor(groups=frozenset({GROUP_MEMBER, GROUP_REVIEWER}))):
        with pytest.raises(NotAllowed):
            _start(db_session, actor, approved, store, builder)
    assert builder.started == []


def test_a_build_needs_an_approved_version(db_session, member, admin, project, store, builder) -> None:
    definition = definition_files.submit(db_session, member, project=project, content=TEXT, now=NOW)
    with pytest.raises(InvalidState, match="only an approved one"):
        _start(db_session, admin, definition, store, builder)


def test_a_build_needs_what_a_job_needs(db_session, member, admin, project, approved, store, builder, weave) -> None:
    for status in (ProjectStatus.PENDING_REVIEW, ProjectStatus.CHANGES_REQUESTED, ProjectStatus.WITHDRAWN):
        project.status = status
        db_session.flush()
        with pytest.raises(InvalidState, match="can't have a build"):
            _start(db_session, admin, approved, store, builder)
    project.status = ProjectStatus.APPROVED
    project.funding_hold = next(iter(funding_holds.LABELS))
    db_session.flush()
    with pytest.raises(funding_holds.FundingHeld):
        _start(db_session, admin, approved, store, builder)
    project.funding_hold = None
    db_session.flush()
    weave.set_verification_status(member.user.weave_sub, "pending")
    with pytest.raises(VerificationRequired):
        _start(db_session, admin, approved, store, builder)
    assert builder.started == []


def test_no_build_while_the_bucket_is_public(db_session, admin, approved, store, builder) -> None:
    store.public = True
    with pytest.raises(InvalidState, match="answers without a login"):
        _start(db_session, admin, approved, store, builder)


def test_one_open_build_at_a_time(db_session, admin, approved, store, builder) -> None:
    build, _ = _start(db_session, admin, approved, store, builder)
    with pytest.raises(InvalidState, match="already has an open build"):
        _start(db_session, admin, approved, store, builder)
    definition_build.cancel(db_session, admin, build=build, builder=builder, now=NOW)
    db_session.expire_all()
    _start(db_session, admin, approved, store, builder)


# -- The ticket ----------------------------------------------------------------------------------------------------


def test_a_ticket_ends_with_its_time_its_upload_a_cancel_and_a_revoked_approval(
    db_session, admin, approved, store, builder
) -> None:
    def refused(ticket, now=NOW) -> str:
        with pytest.raises(NotAllowed) as exc:
            definition_build.authenticate(db_session, ticket, now=now)
        return exc.value.message

    answers = {refused(""), refused("x" * 300), refused("unknown")}
    build, ticket = _start(db_session, admin, approved, store, builder)
    assert definition_build.authenticate(db_session, ticket, now=NOW) is build
    answers.add(refused(ticket, now=build.expires_at))
    definition_build.cancel(db_session, admin, build=build, builder=builder, now=NOW)
    answers.add(refused(ticket))

    db_session.expire_all()
    _, ticket = _start(db_session, admin, approved, store, builder)
    _upload(db_session, store, ticket)
    answers.add(refused(ticket))
    definition_build.check_next(db_session, store, builder, clock=lambda: NOW)

    db_session.expire_all()
    _, ticket = _start(db_session, admin, approved, store, builder)
    definition_files.revoke(db_session, admin, definition=approved, reason="bad", now=NOW)
    answers.add(refused(ticket))
    assert len(answers) == 1  # nobody learns which it was


@pytest.mark.parametrize("change", ["withdrawn", "held"])
def test_a_ticket_ends_with_the_projects_right_to_compute(
    db_session, admin, project, approved, store, builder, change
) -> None:
    _, ticket = _start(db_session, admin, approved, store, builder)
    if change == "held":
        project.funding_hold = next(iter(funding_holds.LABELS))
    else:
        project.status = ProjectStatus.WITHDRAWN
    with pytest.raises(NotAllowed):
        definition_build.authenticate(db_session, ticket, now=NOW)


def test_an_upload_is_always_in_parts_and_its_urls_end_with_the_ticket(
    db_session, admin, approved, store, builder
) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)
    size = runner_api.PART_BYTES + 5
    urls = _begin(db_session, store, build, size, now=NOW + timedelta(hours=1))
    assert [f"partNumber={n}&length={length}&expires=18000" in url for (n, length), url in zip(
        ((1, runner_api.PART_BYTES), (2, 5)), urls, strict=True
    )] == [True, True]  # fmt: skip
    [url] = _begin(db_session, store, build, 10, now=NOW)
    assert "uploadId=" in url
    assert list(store.multipart_uploads) == [build.upload_id]  # the first one was ended
    assert f"{project_prefix(approved.project_id)}definitions/{build.id}.sif" in url


def test_a_size_krater_cant_take_changes_nothing(db_session, admin, approved, store, builder) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)
    for size in (0, -1, None, "10", True, 1.5, definition_build.MAX_SIF_BYTES + 1):
        with pytest.raises(ValidationFailed, match="up to 20 GB"):
            _begin(db_session, store, build, size, now=NOW)
            pytest.fail(f"size {size!r} was accepted")
        assert store.multipart_uploads == {}, size
        assert definition_build.authenticate(db_session, ticket, now=NOW) is build, size


def test_an_upload_counts_against_the_projects_quota_with_its_other_builds(
    db_session, admin, member, project, approved, store, builder
) -> None:
    quota = compute_settings.effective_policy(db_session, project).storage_quota_gb * 1024**3
    store.put(f"projects/{project.id}/inputs/a", content_type="x", size_bytes=quota - 3000)
    db_session.add(
        ImageImport(
            project_id=project.id,
            source_digest="sha256:" + "d" * 64,
            source_image="a",
            state=IMPORT_READY,
            sif_key="a",
            sif_sha256="a",
            sif_bytes=1000,
            created_at=NOW,
        )
    )
    first = _ready(db_session, admin, approved, store, builder, content=SIF.ljust(1000, b"x"))
    assert (sif.built(db_session, project.id), sif.imported(db_session, project.id)) == ([1000], [1000])

    db_session.expire_all()
    build, _ = _start(db_session, admin, approved, store, builder)
    with pytest.raises(ValidationFailed, match="1,000 of them by the project's own SIFs"):
        _begin(db_session, store, build, 2001, now=NOW)
    _begin(db_session, store, build, 2000, now=NOW)
    _begin(db_session, store, build, 2000, now=NOW)  # again: its own space isn't counted twice
    assert first.sif_bytes == 1000


def test_the_file_goes_to_the_store_for_images_and_the_quota_counts_the_projects_own(
    db_session, admin, project, approved, store, builder
) -> None:
    files, quota = FakeObjectStore(), compute_settings.effective_policy(db_session, project).storage_quota_gb * 1024**3
    files.put(f"projects/{project.id}/inputs/a", content_type="x", size_bytes=quota - 100)
    build, _ = _start(db_session, admin, approved, store, builder)
    with pytest.raises(ValidationFailed, match="quota"):
        _begin(db_session, store, build, 101, files=files)
    _begin(db_session, store, build, 100, files=files)
    assert files.multipart_uploads == {} and list(store.multipart_uploads.values()) == [definition_build.key_for(build)]
    assert str(project.id) not in definition_build.key_for(build)  # a machine's host sees it

    # The import worker clears its own unfinished uploads, and not this one.
    image_import.abort_unfinished_uploads(store)
    assert len(store.multipart_uploads) == 1


def test_no_build_starts_when_the_quota_is_used_up(db_session, admin, project, approved, store, builder) -> None:
    files, quota = FakeObjectStore(), compute_settings.effective_policy(db_session, project).storage_quota_gb * 1024**3
    files.put(f"projects/{project.id}/inputs/a", content_type="x", size_bytes=quota)
    with pytest.raises(InvalidState, match="storage quota"):
        _start(db_session, admin, approved, store, builder, files=files)
    assert approved.builds == [] and builder.started == []


def test_no_build_starts_or_uploads_without_room(db_session, member, admin, project, approved, store, builder) -> None:
    store.put("projects/x/a", content_type="x", size_bytes=601)
    for room in (_room(store, capacity=0), _room(store, capacity=1000)):  # unknown, and over the 60% for images
        with pytest.raises(InvalidState, match="how big the storage|only up to"):
            _start(db_session, admin, approved, store, builder, room=room)
    assert builder.started == []

    other = _approved(db_session, member, admin, project, TEXT + "    echo 2\n")
    first, second = (_start(db_session, admin, each, store, builder)[0] for each in (approved, other))
    room = _room(store, capacity=2000)  # 1,200 bytes for images and all else, of which 601 are used
    with pytest.raises(ValidationFailed, match="all images together"):
        _begin(db_session, store, first, 1201, room=room)
    _begin(db_session, store, first, 500, room=room)
    _begin(db_session, store, first, 500, room=room)  # again: not counted twice
    with pytest.raises(ValidationFailed, match="only up to"):
        _begin(db_session, store, second, 100, room=room)  # the first one's parts are in no listing yet
    assert second.upload_id is None
    _begin(db_session, store, second, 99, room=room)


def test_no_storage_is_called_while_an_upload_holds_the_lock_for_room(
    db_session, admin, approved, store, builder, monkeypatch
) -> None:
    build, _ = _start(db_session, admin, approved, store, builder)
    _begin(db_session, store, build, 10)
    late, require = [], image_room.require

    def locked(*args, **kwargs):
        require(*args, **kwargs)
        for call in ("abort_multipart_upload", "create_multipart_upload", "list_prefix"):
            monkeypatch.setattr(store, call, lambda *a, **k: late.append(a))

    monkeypatch.setattr(image_room, "require", locked)
    _begin(db_session, store, build, 20)
    assert late == [] and build.upload_bytes == 20


def test_an_upload_without_room_leaves_no_parts_open(db_session, admin, approved, store, builder) -> None:
    build, _ = _start(db_session, admin, approved, store, builder)
    with pytest.raises(ValidationFailed):
        _begin(db_session, store, build, 700, room=_room(store, capacity=1000))
    assert store.multipart_uploads == {} and build.upload_id is None


def test_complete_needs_an_upload_and_every_part(db_session, admin, approved, store, builder) -> None:
    build, _ = _start(db_session, admin, approved, store, builder)
    with pytest.raises(ValidationFailed):
        definition_build.complete(db_session, store, build, ["etag"])
    _begin(db_session, store, build, runner_api.PART_BYTES + 1, now=NOW)
    for etags in (None, "ab", [], ["one"], ["one", ""], ["one", 2]):
        with pytest.raises(ValidationFailed):
            definition_build.complete(db_session, store, build, etags)
    assert build.state == BUILD_WAITING


# -- The check -----------------------------------------------------------------------------------------------------


def test_a_checked_file_has_kraters_own_sha256(db_session, admin, approved, store, builder) -> None:
    build = _ready(db_session, admin, approved, store, builder)

    assert (build.sif_sha256, build.sif_bytes) == (hashlib.sha256(SIF).hexdigest(), len(SIF))
    assert build.sif_key == f"{project_prefix(approved.project_id)}definitions/{build.id}.sif"
    assert builder.stopped == ["vm-1"]


@pytest.mark.parametrize(
    ("content", "said"),
    [
        (b"x" * len(SIF), "isn't a SIF"),
        (b"", "another size"),
        (SIF.replace(b"01\x0002\0", b"01\x0004\0"), "isn't for amd64"),
        (SIF + b"more", "another size"),
    ],
)
def test_a_file_that_isnt_what_it_should_be_fails_and_goes(
    db_session, admin, approved, store, builder, content, said
) -> None:
    _, ticket = _start(db_session, admin, approved, store, builder)
    build = _upload(db_session, store, ticket)
    store.put_bytes(definition_build.key_for(build), content)

    definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert build.state == BUILD_FAILED and said in build.error
    assert definition_build.clean_up(db_session, store) == 0
    assert store.head(definition_build.key_for(build)) is None
    assert definition_build.clean_up(db_session, store) == 0
    assert sif.built(db_session, approved.project_id) == []


def test_a_missing_file_fails(db_session, admin, approved, store, builder) -> None:
    _, ticket = _start(db_session, admin, approved, store, builder)
    build = _upload(db_session, store, ticket)
    store.delete(definition_build.key_for(build))
    definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert "isn't in storage" in build.error


def test_storage_that_fails_leaves_the_build_for_the_next_run(
    db_session, admin, approved, store, builder, monkeypatch
) -> None:
    _, ticket = _start(db_session, admin, approved, store, builder)
    build = _upload(db_session, store, ticket)

    def broken(key):
        yield SIF[:10]
        raise StorageUnavailableError("gone")

    with monkeypatch.context() as patched:
        patched.setattr(store, "iter_bytes", broken)
        with pytest.raises(StorageUnavailableError):
            definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert build.state == BUILD_UPLOADED
    definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert build.state == BUILD_READY


def test_a_build_cancelled_while_krater_reads_it_stays_cancelled(
    db_session, admin, approved, store, builder, monkeypatch
) -> None:
    _, ticket = _start(db_session, admin, approved, store, builder)
    build = _upload(db_session, store, ticket)

    def cancelled_meanwhile(key):
        definition_build.cancel(db_session, admin, build=build, builder=builder, now=NOW)
        db_session.commit()
        yield SIF

    monkeypatch.setattr(store, "iter_bytes", cancelled_meanwhile)
    assert definition_build.check_next(db_session, store, builder, clock=lambda: NOW) is None
    assert (build.state, build.sif_key) == (BUILD_FAILED, None)


def test_a_build_with_no_upload_ends_with_its_ticket(db_session, admin, approved, store, builder) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)
    _begin(db_session, store, build, 10, now=NOW)
    assert definition_build.end_expired(db_session, builder, now=build.expires_at - timedelta(seconds=1)) == 0
    assert definition_build.end_expired(db_session, builder, now=build.expires_at) == 1
    assert (build.state, build.ticket_hash, builder.stopped) == (BUILD_FAILED, None, ["vm-1"])
    db_session.commit()
    definition_build.clean_up(db_session, store)
    assert store.multipart_uploads == {}


# -- Jobs ----------------------------------------------------------------------------------------------------------


def test_many_jobs_run_one_build_and_keep_it_when_a_newer_one_is_ready(
    db_session, member, admin, project, approved, store, builder, fake
) -> None:
    first = _ready(db_session, admin, approved, store, builder)
    jobs = [_submit(db_session, member, project, approved, name=f"run-{n}") for n in range(15)]
    db_session.expire_all()
    second = _ready(db_session, admin, approved, store, builder, now=NOW + timedelta(hours=1))
    later = _submit(db_session, member, project, approved)

    assert {job.definition_build_id for job in jobs} == {first.id}
    assert later.definition_build_id == second.id
    assert first.sif_key != second.sif_key
    assert {sif.for_job(job) for job in jobs} == {sif.Sif(first.sif_key, first.sif_sha256, first.sif_bytes)}
    assert jobs[0].image == f"Definition file v1 (sha256 {approved.content_sha256[:12]})"
    assert jobs[0].image_bytes == first.sif_bytes


def test_a_job_starts_from_its_builds_file(
    db_session, member, admin, project, approved, store, builder, fake, monkeypatch
) -> None:
    from krater.compute import launch

    launched = []
    real = launch.launch_for
    monkeypatch.setattr(launch, "launch_for", lambda *a, **k: launched.append(real(*a, **k)) or launched[-1])
    build = _ready(db_session, admin, approved, store, builder)
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = _submit(db_session, member, project, approved)
    _pass(db_session, fake)

    assert job.state is ComputeJobState.STARTING, job.state_reason
    [each] = launched
    assert (each.sif_key, each.image) == (build.sif_key, approved.label)
    row = db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.job_id == job.id)).one()
    assert (row.image_bytes, row.image_digest, row.image_pinned) == (build.sif_bytes, None, False)


def _offer(fake) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)


def test_with_image_imports_on_a_definition_job_waits_for_no_copy_and_gets_no_login(
    db_session, member, admin, project, approved, store, builder, fake, monkeypatch
) -> None:
    _ready(db_session, admin, approved, store, builder)
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    job = _submit(db_session, member, project, approved)
    _offer(fake)
    on = SETTINGS.model_copy(update={"compute_image_imports": True, "compute_pin_image_digest": True})
    _pass(db_session, fake, settings=on, image_store=store)

    assert job.state is ComputeJobState.STARTING, job.state_reason
    assert (job.image_import, job.image_copy) == (None, None)
    for model in (ImageImport, ImageCopy):
        assert db_session.scalar(sa.select(sa.func.count()).select_from(model)) == 0
    row = db_session.scalars(sa.select(ComputeInstance).where(ComputeInstance.job_id == job.id)).one()
    assert row.pull_token_hash is None


def test_a_job_whose_built_file_is_lost_fails_before_a_machine_is_rented(
    db_session, member, admin, project, approved, store, builder, fake
) -> None:
    build = _ready(db_session, admin, approved, store, builder)
    job, other = (_submit(db_session, member, project, approved, name=name) for name in ("a", "b"))
    _offer(fake)
    _pass(db_session, fake, image_store=FakeObjectStore())

    for each in (job, other):
        assert each.state is ComputeJobState.FAILED
        assert "Ask an admin to build that version again" in each.state_reason
        assert "definition_file_lost" in _events(db_session, each)
        assert each.instances == []
    assert build.ready  # a wrong storage setting must not end every build


def _finish(db_session, project) -> None:
    project.status, project.finished_at, project.files_delete_on = ProjectStatus.COMPLETED, NOW, NOW
    db_session.commit()


def test_built_files_go_with_a_finished_projects_other_files(
    db_session, member, admin, project, approved, store, builder
) -> None:
    other = _approved(db_session, member, admin, project, TEXT + "    echo 2\n")
    built = _ready(db_session, admin, approved, store, builder)
    open_build, ticket = _start(db_session, admin, other, store, builder)
    _begin(db_session, store, open_build, 100)
    sha256 = built.sif_sha256
    compute_watch.record_storage(db_session, store, None, now=NOW)
    assert dict(db_session.execute(sa.select(StorageUsage.scope, StorageUsage.bytes)).all()) == {
        f"job-images:{project.id}": len(SIF)
    }
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, FakeObjectStore(), store, now=NOW) == [project.id]
    assert list(store.list_prefix("")) == [] and store.multipart_uploads == {}
    for build in (built, open_build):
        assert (build.state, build.sif_key, build.error) == (BUILD_FAILED, None, image_cleanup.BUILD_DELETED)
    assert built.sif_sha256 == sha256  # what its jobs ran
    assert sif.built(db_session, project.id) == [100]  # until `clean_up`
    definition_build.clean_up(db_session, store)
    assert sif.built(db_session, project.id) == []
    with pytest.raises(NotAllowed):
        definition_build.authenticate(db_session, ticket, now=NOW)


def test_built_files_that_an_earlier_release_left_go_too(
    db_session, member, admin, project, approved, store, builder
) -> None:
    built = _ready(db_session, admin, approved, store, builder)
    project.files_deleted_at = NOW
    _finish(db_session, project)
    compute_watch.delete_due_files(db_session, FakeObjectStore(), store, now=NOW)
    assert built.state == BUILD_FAILED and list(store.list_prefix("")) == []
    assert compute_watch.delete_due_files(db_session, FakeObjectStore(), store, now=NOW) == []


def test_a_job_that_has_not_ended_keeps_its_built_file(
    db_session, member, admin, project, approved, store, builder
) -> None:
    unused = _ready(db_session, admin, approved, store, builder)
    db_session.expire_all()
    used = _ready(db_session, admin, approved, store, builder, now=NOW + timedelta(hours=1))
    job = _submit(db_session, member, project, approved)
    job.state = ComputeJobState.RUNNING
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, FakeObjectStore(), store, now=NOW) == []
    assert (used.state, unused.state, project.files_deleted_at) == (BUILD_READY, BUILD_FAILED, None)
    assert [item.key for item in store.list_prefix("")] == [used.sif_key]
    job.state = ComputeJobState.SUCCEEDED
    db_session.commit()
    assert compute_watch.delete_due_files(db_session, FakeObjectStore(), store, now=NOW) == [project.id]
    assert list(store.list_prefix("")) == []


def _two_builds(db_session, admin, approved, store, builder) -> list:
    first = _ready(db_session, admin, approved, store, builder)
    db_session.expire_all()
    second = _ready(db_session, admin, approved, store, builder, now=NOW + timedelta(hours=1))
    db_session.commit()
    return [first, second]


def test_a_build_that_a_newer_one_replaced_goes_once_no_job_runs_it(
    db_session, member, admin, project, approved, store, builder
) -> None:
    first = _ready(db_session, admin, approved, store, builder)
    job = _submit(db_session, member, project, approved)
    job.state = ComputeJobState.PAUSED
    db_session.expire_all()
    second = _ready(db_session, admin, approved, store, builder, now=NOW + timedelta(hours=1))
    db_session.commit()
    assert image_cleanup.release_builds(db_session, now=NOW) == 0
    assert (first.state, second.state) == (BUILD_READY, BUILD_READY)

    job.state = ComputeJobState.SUCCEEDED
    db_session.commit()
    assert image_cleanup.release_builds(db_session, now=NOW) == 1
    assert (first.state, first.sif_key, first.error) == (BUILD_FAILED, None, image_cleanup.BUILD_REPLACED)
    assert first.sif_sha256  # what its jobs ran
    assert sif.built(db_session, project.id) == [second.sif_bytes]
    image_cleanup.delete_unused(db_session, store)
    assert [item.key for item in store.list_prefix("")] == [second.sif_key]
    assert image_cleanup.release_builds(db_session, now=NOW) == 0  # the newest one stays


def test_the_builds_of_a_revoked_version_go(db_session, admin, project, approved, store, builder) -> None:
    builds = _two_builds(db_session, admin, approved, store, builder)
    definition_files.revoke(db_session, admin, definition=approved, reason="no", now=NOW)
    db_session.commit()
    assert image_cleanup.release_builds(db_session, now=NOW) == 2
    assert {build.error for build in builds} == {image_cleanup.BUILD_REVOKED}
    image_cleanup.delete_unused(db_session, store)
    assert store.list_prefix("") == [] and sif.built(db_session, project.id) == []


def test_a_build_stays_while_a_job_on_it_is_being_submitted(engine) -> None:
    """Two sessions, so with rows of its own (`tests/services/test_concurrency.py`)."""
    with Session(engine) as setup:
        user = User(weave_sub=f"BUILD-{uuid.uuid4()}")
        setup.add(user)
        setup.flush()
        project = Project(title="Race", submitter_id=user.id)
        setup.add(project)
        setup.flush()
        definition = DefinitionFile(
            project_id=project.id,
            version=1,
            content=TEXT,
            content_sha256="c" * 64,
            state="approved",
            submitted_by_id=user.id,
            created_at=NOW,
        )
        same = {"definition": definition, "state": BUILD_READY, "expires_at": NOW, "started_by_id": user.id}
        same |= {"sif_key": "x", "sif_sha256": "a" * 64, "sif_bytes": 1, "created_at": NOW}
        old = DefinitionBuild(finished_at=NOW, **same)
        setup.add(old)
        setup.commit()
        ids = (user.id, project.id, definition.id, old.id)
        try:
            with Session(engine) as submitting, Session(engine) as cleaning:
                picked = definition_files.build_for_job(submitting, submitting.get(Project, ids[1]), ids[2])
                assert picked.id == ids[3]
                setup.add(DefinitionBuild(finished_at=NOW + timedelta(hours=1), **same))
                setup.commit()
                assert image_cleanup.release_builds(cleaning, now=NOW) == 0
                submitting.commit()  # with no job in the end
                assert image_cleanup.release_builds(cleaning, now=NOW) == 1
        finally:
            setup.rollback()
            setup.execute(sa.delete(DefinitionBuild).where(DefinitionBuild.definition_id == ids[2]))
            setup.execute(sa.delete(DefinitionFile).where(DefinitionFile.id == ids[2]))
            setup.execute(sa.delete(Project).where(Project.id == ids[1]))
            setup.execute(sa.delete(User).where(User.id == ids[0]))
            setup.commit()


def test_an_import_can_never_name_a_built_file(db_session, admin, project, approved, store, builder) -> None:
    built = _ready(db_session, admin, approved, store, builder)
    with pytest.raises(ValueError, match="definition build"):
        ImageImport(project_id=project.id, sif_key=built.sif_key)


def test_the_hourly_cleanup_keeps_built_files_and_uploads_that_go_on(
    db_session, member, admin, project, approved, store, builder
) -> None:
    built = _ready(db_session, admin, approved, store, builder)
    leftover = f"{definition_build.folder(project.id)}old.sif"
    store.put(leftover, content_type="", size_bytes=5)
    open_build, _ = _start(db_session, admin, approved, store, builder)
    _begin(db_session, store, open_build, 100)
    db_session.commit()

    assert image_cleanup.delete_unused(db_session, store).objects == 0  # the open build's upload goes on
    assert len(store.multipart_uploads) == 1
    definition_build.cancel(db_session, admin, build=open_build, builder=builder, now=NOW)
    db_session.commit()
    assert image_cleanup.delete_unused(db_session, store).objects == 1
    assert store.multipart_uploads == {} and [item.key for item in store.list_prefix("")] == [built.sif_key]


def test_a_queued_job_never_starts_on_a_deleted_file(
    db_session, member, admin, project, approved, store, builder, fake
) -> None:
    build = _ready(db_session, admin, approved, store, builder)
    job = _submit(db_session, member, project, approved)
    build.state, build.sif_key = BUILD_FAILED, None
    db_session.commit()
    _offer(fake)
    _pass(db_session, fake, image_store=store)
    assert job.state is ComputeJobState.FAILED and job.instances == []
    assert "Ask an admin to build that version again" in job.state_reason


def test_storage_that_doesnt_answer_says_nothing_about_a_built_file(
    db_session, member, admin, project, approved, store, builder, fake, monkeypatch
) -> None:
    _ready(db_session, admin, approved, store, builder)
    job = _submit(db_session, member, project, approved)
    _offer(fake)

    def down(key):
        raise StorageUnavailableError("no")

    monkeypatch.setattr(store, "head", down)
    _pass(db_session, fake, image_store=store)
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_private_copies_count_as_images_krater_made_and_a_shared_layer_counts_once(db_session, project) -> None:
    for number, (state, blobs) in enumerate(
        ((IMPORT_READY, {"a": 100, "b": 5}), (IMPORT_READY, {"a": 100, "c": 7}), (IMPORT_PENDING, None))
    ):
        db_session.add(
            ImageCopy(
                project_id=project.id,
                source_digest=f"sha256:{number:064x}",
                source_image="a",
                state=state,
                blobs=blobs,
                created_at=NOW + timedelta(seconds=number),
            )
        )
    db_session.flush()
    assert sif.imported(db_session, project.id) == [105, 7]


def test_a_job_can_use_both_gpus_of_a_machine(db_session, member, admin, project, approved, store, builder) -> None:
    _ready(db_session, admin, approved, store, builder)
    assert _submit(db_session, member, project, approved, num_gpus=2).num_gpus == 2


def _refused(db_session, member, project, definition, **overrides) -> dict:
    with pytest.raises(ValidationFailed) as exc:
        _submit(db_session, member, project, definition, **overrides)
    return exc.value.errors


def test_a_job_needs_an_approved_and_built_version(db_session, member, admin, project, store, builder) -> None:
    definition = definition_files.submit(db_session, member, project=project, content=TEXT, now=NOW)
    assert "isn't approved" in _refused(db_session, member, project, definition)["definition"]
    definition_files.decide(db_session, admin, definition=definition, approve=True, reason="ok", now=NOW)
    assert "not built yet" in _refused(db_session, member, project, definition)["definition"]
    _, ticket = _start(db_session, admin, definition, store, builder)
    _upload(db_session, store, ticket)
    assert "not built yet" in _refused(db_session, member, project, definition)["definition"]


def test_a_job_cant_name_another_projects_file(
    db_session, member, admin, project, approved, store, builder, weave
) -> None:
    from krater.models import ReviewDecision
    from krater.services import projects

    _ready(db_session, admin, approved, store, builder)
    other = new_project(db_session, member, title="Other", write_up="w", budget_requested_cents=10_000)
    projects.submit(db_session, member, project=other, criteria_read=True)
    projects.admin_decide(
        db_session,
        admin,
        revision=other.current_revision,
        decision=ReviewDecision.APPROVE,
        reason="ok",
        weave_client=weave,
    )
    db_session.refresh(other)
    assert _refused(db_session, member, other, approved) == {"definition": "The project has no such definition file."}


def test_where_a_definition_job_cant_run(
    db_session, member, admin, project, approved, store, builder, monkeypatch
) -> None:
    build = _ready(db_session, admin, approved, store, builder)
    assert "only container images" in _refused(db_session, member, project, approved, provider="vast")["definition"]
    box = _refused(db_session, member, project, approved, kind=ComputeJobKind.BOX)
    assert "not boxes" in box["definition"]
    build.sif_bytes = 9 * 10**9
    db_session.flush()
    assert "19 GB" in _refused(db_session, member, project, approved, disk_gb=8)["disk_gb"]
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)
    assert "are off" in _refused(db_session, member, project, approved)["definition"]


@pytest.mark.parametrize("why", ["revoked", "off"])
def test_a_queued_job_fails_when_its_file_may_not_run_any_more(
    db_session, member, admin, project, approved, store, builder, fake, why
) -> None:
    _ready(db_session, admin, approved, store, builder)
    job = _submit(db_session, member, project, approved)
    settings = SETTINGS
    if why == "revoked":
        definition_files.revoke(db_session, admin, definition=approved, reason="bad", now=NOW)
    else:
        settings = SETTINGS.model_copy(update={"compute_definition_files": False})
    _pass(db_session, fake, settings=settings)

    assert job.state is ComputeJobState.FAILED
    assert "isn't approved to run" in job.state_reason
    assert "definition_not_approved" in _events(db_session, job)


def _cancelled_uploads(db_session, admin, approved, store, builder) -> list[str]:
    keys = []
    for _ in range(2):
        build, _ = _start(db_session, admin, approved, store, builder)
        _begin(db_session, store, build, 100, now=NOW)
        definition_build.cancel(db_session, admin, build=build, builder=builder, now=NOW)
        keys.append(definition_build.key_for(build))
    db_session.commit()
    return keys


def test_a_failed_build_that_storage_refuses_keeps_no_other(
    db_session, admin, approved, store, builder, monkeypatch
) -> None:
    keys = _cancelled_uploads(db_session, admin, approved, store, builder)
    abort = store.abort_multipart_upload

    def refuse(key, **kwargs):
        if key == keys[0]:
            raise StorageUnavailableError("no")
        abort(key, **kwargs)

    monkeypatch.setattr(store, "abort_multipart_upload", refuse)
    assert definition_build.clean_up(db_session, store) == 1
    assert list(store.multipart_uploads.values()) == [keys[0]]
    monkeypatch.setattr(store, "abort_multipart_upload", abort)
    assert definition_build.clean_up(db_session, store) == 0
    assert store.multipart_uploads == {}


def test_an_unreadable_file_doesnt_hold_up_the_next(
    db_session, member, admin, project, approved, store, builder, monkeypatch
) -> None:
    other = _approved(db_session, member, admin, project, TEXT + "    echo 2\n")
    builds = []
    for minutes, definition in enumerate((approved, other)):
        now = NOW + timedelta(minutes=minutes)
        _, ticket = _start(db_session, admin, definition, store, builder, now=now)
        builds.append(_upload(db_session, store, ticket, now=now))
    db_session.commit()
    read, bad = store.iter_bytes, definition_build.key_for(builds[0])

    def broken(key):
        if key == bad:
            raise StorageUnavailableError("no")
        return read(key)

    monkeypatch.setattr(store, "iter_bytes", broken)
    assert definition_build.check_next(db_session, store, builder, clock=lambda: NOW) is builds[1]
    with pytest.raises(StorageUnavailableError):
        definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert [build.state for build in builds] == [BUILD_UPLOADED, BUILD_READY]


def test_an_admin_on_the_team_or_who_submitted_starts_no_build(
    db_session, member, admin, make_actor, project, approved, store, builder
) -> None:
    lead = Actor(user=member.user, groups=admin.groups)
    with pytest.raises(NotAllowed, match="isn't on the project's team"):
        _start(db_session, lead, approved, store, builder)
    assert builder.started == [] and not approved.builds


def test_built_images_count_for_what_a_member_stores_and_never_for_a_jobs_own_files(
    db_session, fake, member, admin, project, approved, store, builder
) -> None:
    build = _ready(db_session, admin, approved, store, builder)
    db_session.add(
        ImageImport(
            project_id=project.id,
            source_digest="sha256:" + "d" * 64,
            source_image="a",
            state=IMPORT_READY,
            sif_key="a",
            sif_sha256="a",
            sif_bytes=5000,
            created_at=NOW,
        )
    )
    instance = SimpleNamespace(job=_submit(db_session, member, project, approved))
    quota = compute_settings.effective_policy(db_session, project).storage_quota_gb * 1024**3
    build.sif_bytes = quota  # the whole quota is one built image
    db_session.flush()

    def member_uploads(size):
        compute_inputs.begin_upload(db_session, store, member, project=project, name="a", size=size, now=NOW)

    with pytest.raises(ValidationFailed, match=f"{quota} of them the project's own SIFs"):
        member_uploads(1)
    for area in ("outputs", "checkpoints"):
        runner_api.begin_upload(db_session, store, instance, area, "a", 100, quota_bytes=quota, now=NOW)
        [answer] = runner_api.begin_uploads(
            db_session, store, instance, area, [{"name": "b", "size": 100}], quota_bytes=quota, now=NOW
        )
        assert "error" not in answer
    build.sif_bytes = quota - 500
    db_session.flush()
    member_uploads(100)
    db_session.flush()
    with pytest.raises(ValidationFailed, match="quota"):
        member_uploads(101)

    shown = project_files.summary(db_session, store, admin, project)
    assert (shown.images.files, shown.images.bytes) == (2, quota + 4500)
    assert (shown.imported.bytes, shown.total.bytes) == (5000, quota - 500)


def test_a_repeated_complete_is_known_until_the_build_fails(db_session, admin, approved, store, builder) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)
    assert not definition_build.is_completed(db_session, ticket)
    _upload(db_session, store, ticket, b"not a SIF")
    assert definition_build.is_completed(db_session, ticket) and not definition_build.is_completed(db_session, "x")
    with pytest.raises(NotAllowed):
        definition_build.authenticate(db_session, ticket, now=NOW)
    definition_build.check_next(db_session, store, builder, clock=lambda: NOW)
    assert build.state == BUILD_FAILED and not definition_build.is_completed(db_session, ticket)


def test_no_build_of_a_text_that_a_newer_rule_refuses(db_session, admin, approved, store, builder) -> None:
    approved.content += "    " + "x" * 2000 + "\n"
    with pytest.raises(InvalidState, match="refuse this text today"):
        _start(db_session, admin, approved, store, builder)
    assert builder.started == []


def test_the_script_can_try_again_with_the_network_checked_each_time(monkeypatch) -> None:
    codes, checks = [build_machine.RETRY, 0], []
    monkeypatch.setattr(build_machine, "check_network", checks.append)
    monkeypatch.setattr(
        build_machine.subprocess, "run", lambda command, **k: subprocess.CompletedProcess(command, codes.pop(0))
    )
    build_machine.with_ticket("upload", "x", rules="the rules")
    assert checks == ["the rules"] * 2 and codes == []
    codes.append(1)
    with pytest.raises(build_machine.Stop):
        build_machine.with_ticket("upload", "x", rules="the rules")


def _fetching(monkeypatch, status: int | None, headers: dict) -> list:
    """The script's calls for the definition file, with a storage that answers `status` to every part."""
    calls = []

    def call(url, ticket, body=None):
        calls.append((url, body))
        return {"content": "one", "sha256": hashlib.sha256(b"one").hexdigest(), "parts": ["https://s/1?secret"]}

    def urlopen(request, timeout):
        calls.append((request.get_method(), len(request.data)))
        if status is not None:
            raise urllib.error.HTTPError(request.full_url, status, "no", {}, None)
        return contextlib.nullcontext(SimpleNamespace(headers=headers))

    monkeypatch.setattr(build_machine, "call", call)
    monkeypatch.setattr(build_machine, "ask_ticket", lambda: "ticket")
    monkeypatch.setattr(build_machine.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(build_machine.time, "sleep", lambda _: None)
    return calls


def test_the_script_uploads_a_whole_part_before_it_builds(monkeypatch, tmp_path) -> None:
    calls = _fetching(monkeypatch, None, {"ETag": "x"})
    build_machine.fetch("https://k", str(tmp_path / "krater.def"))
    size = runner_api.PART_BYTES
    assert size == build_machine.TEST_BYTES
    assert calls == [
        ("https://k/build/v1/definition", None),
        ("https://k/build/v1/upload", {"size": size}),
        ("PUT", size),
    ]


@pytest.mark.parametrize(("status", "said"), [(405, "status 405"), (413, "status 413"), (None, "no ETag")])
def test_the_script_doesnt_build_when_storage_takes_no_part(monkeypatch, tmp_path, status, said) -> None:
    _fetching(monkeypatch, status, {"ETag": None})
    with pytest.raises(build_machine.Stop, match=said) as stopped:
        build_machine.fetch("https://k", str(tmp_path / "krater.def"))
    assert "The build didn't start" in str(stopped.value) and "secret" not in str(stopped.value)


def test_a_test_part_gives_way_to_the_real_upload(db_session, admin, approved, store, builder) -> None:
    build, ticket = _start(db_session, admin, approved, store, builder)
    _begin(db_session, store, build, build_machine.TEST_BYTES)
    _upload(db_session, store, ticket)
    assert build.state == BUILD_UPLOADED and store.multipart_uploads == {}


def test_the_script_gives_its_own_name_and_says_when_an_answer_has_no_reason(monkeypatch) -> None:
    """Cloudflare refuses urllib's own name with a 403 that isn't JSON."""
    names = []

    def urlopen(request, timeout):
        names.append(request.get_header("User-agent"))
        if request.get_method() == "PUT":
            return contextlib.nullcontext(SimpleNamespace(headers={"ETag": "x"}))
        raise urllib.error.HTTPError(request.full_url, 403, "no", {}, io.BytesIO(b"error code: 1010"))

    monkeypatch.setattr(build_machine.urllib.request, "urlopen", urlopen)
    with pytest.raises(build_machine.Stop, match="answered 403. It gave no reason"):
        build_machine.call("https://k/build/v1/definition", "ticket")
    build_machine.put("https://s/1", b"part")
    assert names == ["krater-build"] * 2


@pytest.mark.skipif(os.name == "nt", reason="the script runs on Linux machines")
def test_the_script_uploads_only_what_the_ticket_is_for(monkeypatch, tmp_path) -> None:
    (tmp_path / "krater.def").write_text("one")
    (tmp_path / "image.sif").write_bytes(SIF)
    calls = []

    def call(url, ticket, body=None):
        calls.append(url)
        return {"sha256": hashlib.sha256(b"another").hexdigest()}

    monkeypatch.setattr(build_machine, "call", call)
    monkeypatch.setattr(build_machine, "ask_ticket", lambda word: word)
    with pytest.raises(build_machine.Stop, match="another definition file"):
        build_machine.upload("https://k", str(tmp_path / "image.sif"), str(tmp_path / "krater.def"), "t")
    assert calls == ["https://k/build/v1/definition"]


@pytest.mark.skipif(os.name == "nt", reason="the script runs on Linux machines")
def test_the_script_points_to_the_page_when_the_end_of_an_upload_is_not_sure(monkeypatch, tmp_path) -> None:
    (tmp_path / "krater.def").write_text("one")
    (tmp_path / "image.sif").write_bytes(SIF)

    def call(url, ticket, body=None):
        if url.endswith("complete"):
            raise build_machine.Stop("Krater didn't answer.")
        return {"sha256": hashlib.sha256(b"one").hexdigest(), "part_bytes": 100, "parts": ["https://s/1"]}

    prompts = []
    monkeypatch.setattr(build_machine, "call", call)
    monkeypatch.setattr(build_machine, "put", lambda url, chunk: "etag")
    monkeypatch.setattr(build_machine.getpass, "getpass", lambda prompt: prompts.append(prompt) or "ticket")
    with pytest.raises(build_machine.Stop, match="version's page first"):
        build_machine.upload("https://k", str(tmp_path / "image.sif"), str(tmp_path / "krater.def"), "ab12cd34")
    assert prompts[0].startswith("[ab12cd34] Paste the build ticket")


def test_the_build_cant_print_a_line_that_looks_like_the_scripts(capsys) -> None:
    said = b"ok\rPaste\n\n\x1b[2J" + b" " * build_machine.WIDTH + b"Paste the build ticket: "
    build_machine.show(io.BytesIO(said))
    lines = capsys.readouterr().out.split("\n")
    assert lines.pop() == ""
    assert all(line.startswith("[build] ") and len(line) <= 68 for line in lines)
    assert lines[0] == "[build] okPaste"


def test_a_revoke_while_the_pass_searches_starts_nothing(
    db_session, fake, member, admin, project, approved, store, builder, monkeypatch
) -> None:
    _ready(db_session, admin, approved, store, builder)
    job = _submit(db_session, member, project, approved)
    choose = offers.choose

    def revoked_meanwhile(*args, **kwargs):
        # As another session would: the row changes, and the object this pass has loaded doesn't.
        db_session.execute(sa.text("UPDATE definition_files SET state = 'revoked'"))
        assert approved.state == "approved"
        return choose(*args, **kwargs)

    monkeypatch.setattr(offers, "choose", revoked_meanwhile)
    _pass(db_session, fake)
    assert job.state is ComputeJobState.FAILED and "isn't approved" in job.state_reason
    assert db_session.scalars(sa.select(ComputeInstance)).all() == []
