"""SIFs that a team uploads (`krater.compute.sif_upload`), and the jobs that run them."""

from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.compute import (
    image_cleanup,
    image_import,
    image_room,
    image_scan,
    offers,
    runner_api,
    sif,
    sif_upload,
)
from krater.compute.image_scanner import FakeScanner, Findings
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobState,
    FundingHold,
    ImageImport,
    Project,
    ProjectComputeSettings,
    ProjectStatus,
    SifUpload,
    User,
)
from krater.models.sif_upload import SIF_DELETED, SIF_FAILED, SIF_READY, SIF_UPLOADED, SIF_UPLOADING
from krater.services import compute_inputs, compute_settings, compute_watch, funding_holds, project_files
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from krater.worker import app as worker_app
from tests.compute import test_definition_build as definitions
from tests.compute.scan_tools import sif as make_sif
from tests.compute.scan_tools import tar
from tests.compute.test_definition_build import _room
from tests.compute.test_image_import import imports_on as imports_on
from tests.compute.test_image_import import registry as registry
from tests.compute.test_image_scan import SECRET_FOUND, Worker
from tests.compute.test_image_scan import fake as fake
from tests.compute.test_scheduler import NOW, _events

SIF = make_sif(tar(app__run=b"true"))
SHA = hashlib.sha256(SIF).hexdigest()
SIZE = len(SIF)
HOUR = timedelta(hours=1)


@pytest.fixture(autouse=True)
def on(imports_on, sif_cloud, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans", True)


@pytest.fixture
def store() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def allowed(db_session, admin, project) -> Project:
    sif_upload.allow(db_session, admin, project, True, reason="They build it in their own lab.")
    return project


def _begin(db_session, member, project, store, *, size=SIZE, name="image.sif", now=NOW, files=None, room=None):
    return sif_upload.begin(
        db_session,
        member,
        project=project,
        name=name,
        size=size,
        store=store,
        files=files or store,
        room=room or _room(store),
        now=now,
    )


def _complete(db_session, member, upload, store, *, now=NOW, **rest) -> None:
    sif_upload.complete(db_session, member, upload=upload, etags=["etag"], store=store, now=now, **rest)


def _upload(db_session, member, project, store, content=SIF, *, now=NOW, name="image.sif", **rest) -> SifUpload:
    """An upload whose file is stored and not yet checked."""
    upload = _begin(db_session, member, project, store, size=len(content), now=now, name=name).upload
    _complete(db_session, member, upload, store, now=now, **rest)
    store.put_bytes(sif_upload.key_for(upload), content)
    db_session.commit()
    return upload


def _ready(db_session, member, project, store, content=SIF, **rest) -> SifUpload:
    upload = _upload(db_session, member, project, store, content, **rest)
    assert sif_upload.check_next(db_session, store, now=NOW) is upload
    assert upload.state == SIF_READY, upload.error
    return upload


def _submit(db_session, member, project, upload, **overrides) -> ComputeJob:
    return definitions._submit(
        db_session,
        member,
        project,
        SimpleNamespace(id=None),
        **{"sif_id": getattr(upload, "id", upload), **overrides},
    )


def _refused(db_session, member, project, upload, **overrides) -> dict:
    with pytest.raises(ValidationFailed) as exc:
        _submit(db_session, member, project, upload, **overrides)
    return exc.value.errors


@pytest.fixture
def worker(db_session, registry, tmp_path, store) -> Worker:
    worker = Worker(db_session, registry, tmp_path, FakeScanner())
    worker.store = store
    return worker


def _machines(db_session) -> int:
    return db_session.scalar(sa.select(sa.func.count()).select_from(ComputeInstance))


# -- The switch ----------------------------------------------------------------------------------------------------


def test_a_project_has_no_uploads_until_an_admin_allows_them(db_session, member, admin, project, store) -> None:
    with pytest.raises(InvalidState, match="An admin has to allow"):
        _begin(db_session, member, project, store)
    for reason in ("", "  "):
        with pytest.raises(ValidationFailed):
            sif_upload.allow(db_session, admin, project, True, reason=reason)
    with pytest.raises(NotAllowed):
        sif_upload.allow(db_session, member, project, True, reason="please")
    sif_upload.allow(db_session, admin, project, True, reason="Their lab builds it.")
    sif_upload.allow(db_session, admin, project, True, reason="again")  # nothing to do, nothing to log
    assert _begin(db_session, member, project, store).parts
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "sif_uploads_allowed")).all()
    assert (event.reason, event.project_id) == ("Their lab builds it.", project.id)


def test_an_admin_on_the_team_can_only_stop_uploads(db_session, make_actor, member, allowed) -> None:
    from krater.services.actor import GROUP_ADMIN, GROUP_MEMBER, Actor

    lead = Actor(user=member.user, groups=frozenset({GROUP_MEMBER, GROUP_ADMIN}))
    sif_upload.allow(db_session, lead, allowed, False, reason="Not needed.")
    assert not sif_upload.allowed(db_session, allowed.id)
    with pytest.raises(NotAllowed, match="isn't on the project's team"):
        sif_upload.allow(db_session, lead, allowed, True, reason="Needed.")


def test_with_scans_off_nothing_is_uploaded_or_queued(db_session, member, allowed, store, monkeypatch) -> None:
    upload = _ready(db_session, member, allowed, store)
    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    with pytest.raises(InvalidState, match="none that it can't scan"):
        _begin(db_session, member, allowed, store)
    assert "none that it can't scan" in _refused(db_session, member, allowed, upload)["sif"]


@pytest.fixture
def without_scans(monkeypatch) -> None:
    """Uploads run with no scan, and with image imports off too: neither needs the import worker."""
    for name in ("compute_image_scans", "compute_image_imports"):
        monkeypatch.setattr(get_settings(), name, False)
    monkeypatch.setattr(get_settings(), "compute_sif_uploads_unscanned", True)


def test_without_scans_an_admin_still_allows_each_project(
    db_session, member, admin, project, store, without_scans
) -> None:
    with pytest.raises(InvalidState, match="An admin has to allow"):
        _begin(db_session, member, project, store)
    sif_upload.allow(db_session, admin, project, True, reason="They build it in their own lab.")
    assert _ready(db_session, member, project, store).sif_sha256 == SHA


def test_without_scans_a_job_starts_at_once_and_says_so(
    db_session, member, allowed, store, worker, fake, without_scans
) -> None:
    worker.settings.compute_image_scans = worker.settings.compute_image_imports = False
    worker.settings.compute_sif_uploads_unscanned = True
    upload = _ready(db_session, member, allowed, store)
    job = _submit(db_session, member, allowed, upload)
    assert job.image_warnings == [sif_upload.CHECKS_SKIPPED, sif_upload.NOT_SCANNED]
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason
    assert sif.for_job(job) == sif.Sif(key=upload.sif_key, sha256=SHA, bytes=len(SIF))


def test_without_scans_a_file_is_still_checked(db_session, member, allowed, store, without_scans) -> None:
    upload = _upload(db_session, member, allowed, store, b"no SIF at all")
    assert sif_upload.check_next(db_session, store, now=NOW) is upload
    assert upload.state == SIF_FAILED and "isn't a SIF" in upload.error
    assert not sif_upload.unscanned(db_session, upload, get_settings())


def test_with_scans_on_an_upload_waits_for_its_scan_whatever_the_other_setting(
    db_session, member, allowed, store, worker, fake
) -> None:
    get_settings().compute_sif_uploads_unscanned = worker.settings.compute_sif_uploads_unscanned = True
    try:
        upload = _ready(db_session, member, allowed, store)
        job = _submit(db_session, member, allowed, upload)
        assert job.image_warnings == [sif_upload.CHECKS_SKIPPED]
        worker.schedule(fake, "cloud")
        assert "is scanning its image" in job.state_reason and _machines(db_session) == 0
    finally:
        get_settings().compute_sif_uploads_unscanned = False


def test_a_file_scanned_before_scans_went_off_isnt_called_unscanned(
    db_session, member, allowed, store, worker, monkeypatch
) -> None:
    scanned = _ready(db_session, member, allowed, store)
    _submit(db_session, member, allowed, scanned)
    assert worker.next(idle=False).scanned_at is not None
    other = _ready(db_session, member, allowed, store, make_sif(tar(app__run=b"false")), name="other.sif")
    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    monkeypatch.setattr(get_settings(), "compute_sif_uploads_unscanned", True)
    assert not sif_upload.unscanned(db_session, scanned, get_settings())
    assert sif_upload.unscanned(db_session, other, get_settings())
    sif_upload.delete(db_session, member, upload=other, now=NOW)
    assert sif_upload.unscanned(db_session, other, get_settings())  # its jobs' pages still say so


@pytest.mark.parametrize(("off", "when"), [("scans", "queued"), ("project", "queued"), ("project", "searching")])
def test_a_queued_job_fails_once_uploads_are_off(
    db_session, member, admin, allowed, store, worker, fake, monkeypatch, off, when
) -> None:
    job = _submit(db_session, member, allowed, _ready(db_session, member, allowed, store))
    assert worker.next(idle=False).blocked is None

    def stop() -> None:
        if off == "scans":
            worker.settings.compute_image_scans = False
        else:
            sif_upload.allow(db_session, admin, allowed, False, reason="Stop.")

    choose = offers.choose
    if when == "queued":
        stop()
    else:
        monkeypatch.setattr(offers, "choose", lambda *args, **rest: (stop(), choose(*args, **rest))[1])
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and _machines(db_session) == 0
    assert "sif_uploads_off" in _events(db_session, job)


# -- Uploading -----------------------------------------------------------------------------------------------------


def test_only_the_team_uploads_and_completes(db_session, member, admin, make_actor, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store).upload
    for actor in (admin, make_actor()):
        for act in (
            lambda actor=actor: _begin(db_session, actor, allowed, store),
            lambda actor=actor: _complete(db_session, actor, upload, store),
        ):
            with pytest.raises(NotAllowed):
                act()
    with pytest.raises(NotAllowed):
        sif_upload.delete(db_session, make_actor(), upload=upload, now=NOW)
    assert upload.state == SIF_UPLOADING


def test_an_admin_deletes_any_teams_sif_on_the_record(db_session, member, admin, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store).upload

    sif_upload.delete(db_session, admin, upload=upload, now=NOW)

    assert upload.state == SIF_DELETED and upload.error == sif_upload.DELETED_BY_ADMIN
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == sif_upload.AUDIT_SIF_DELETED)).one()
    assert event.payload == {"sif_id": str(upload.id), "name": upload.name} and event.reason is None


def test_a_member_cant_give_a_reason_to_delete_a_sif(db_session, member, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store).upload

    with pytest.raises(NotAllowed):
        sif_upload.delete(db_session, member, upload=upload, now=NOW, reason="mine")
    assert upload.state == SIF_UPLOADING


def test_an_upload_is_always_in_parts_under_the_projects_own_prefix(db_session, member, allowed, store) -> None:
    begun = _begin(db_session, member, allowed, store, size=runner_api.PART_BYTES + 5)
    assert begun.part_bytes == runner_api.PART_BYTES
    for number, (length, url) in enumerate(zip((runner_api.PART_BYTES, 5), begun.parts, strict=True), start=1):
        assert f"partNumber={number}&length={length}&expires=21600" in url
        assert f"{image_import.project_prefix(allowed.id)}uploads/{begun.upload.id}/image.sif" in url
        assert str(allowed.id) not in url
    [small] = _begin(db_session, member, allowed, store, size=1).parts
    assert "uploadId=" in small


@pytest.mark.parametrize("size", [0, -1, "10", True, 20 * 1024**3 + 1])
def test_a_file_over_the_limit_is_refused_before_anything_is_stored(db_session, member, allowed, store, size) -> None:
    with pytest.raises(ValidationFailed, match="up to 20 GB"):
        _begin(db_session, member, allowed, store, size=size)
    assert store.multipart_uploads == {} and sif_upload.for_project(db_session, allowed) == []


def test_an_upload_needs_a_project_that_can_run_jobs(db_session, member, allowed, store) -> None:
    for status in set(ProjectStatus) - LAUNCHABLE_STATUSES:
        allowed.status = status
        db_session.flush()
        with pytest.raises(InvalidState, match="can't upload"):
            _begin(db_session, member, allowed, store)
    allowed.status = ProjectStatus.APPROVED
    allowed.funding_hold = next(iter(funding_holds.LABELS))
    db_session.flush()
    with pytest.raises(funding_holds.FundingHeld):
        _begin(db_session, member, allowed, store)


def test_no_upload_while_the_bucket_is_public(db_session, member, allowed, store) -> None:
    store.public = True
    with pytest.raises(InvalidState, match="answers without a login"):
        _begin(db_session, member, allowed, store)


def test_a_project_has_few_unchecked_uploads(db_session, member, allowed, store) -> None:
    uploads = [_begin(db_session, member, allowed, store).upload for _ in range(sif_upload.MAX_OPEN)]
    with pytest.raises(InvalidState, match="3 uploads that aren't finished"):
        _begin(db_session, member, allowed, store)
    sif_upload.delete(db_session, member, upload=uploads[0], now=NOW)
    _begin(db_session, member, allowed, store)
    _begin(db_session, member, allowed, store, now=NOW + sif_upload.UPLOAD_LIFE)  # the others are over by then


def test_uploads_count_in_the_quota_until_their_files_are_gone(db_session, member, allowed, store) -> None:
    quota = compute_settings.effective_policy(db_session, allowed).storage_quota_gb * 1024**3
    files = FakeObjectStore()
    files.put(f"projects/{allowed.id}/inputs/x", content_type="", size_bytes=quota - len(SIF))
    with pytest.raises(ValidationFailed, match="storage quota"):
        _begin(db_session, member, allowed, store, size=len(SIF) + 1, files=files)
    upload = _begin(db_session, member, allowed, store, files=files).upload

    def full(more: int = 1) -> None:
        with pytest.raises(ValidationFailed, match="the project's own SIFs"):
            compute_inputs.begin_upload(db_session, files, member, project=allowed, name="more", size=more, now=NOW)

    full()
    _complete(db_session, member, upload, store)
    store.put_bytes(sif_upload.key_for(upload), SIF)
    full()
    sif_upload.check_next(db_session, store, now=NOW)
    full()
    assert project_files.summary(db_session, files, member, allowed).total.bytes == quota
    sif_upload.delete(db_session, member, upload=upload, now=NOW)
    full()  # the file is still there
    assert sif_upload.clean_up(db_session, store) == 0
    assert store.list_prefix("") == []
    compute_inputs.begin_upload(db_session, files, member, project=allowed, name="more", size=len(SIF), now=NOW)


def test_uploads_count_in_the_room_for_images(db_session, member, allowed, store) -> None:
    room = _room(store, capacity=1000)  # images may use 600
    _begin(db_session, member, allowed, store, size=400, room=room)
    for size in (201, 601):
        with pytest.raises(ValidationFailed, match="has no room") as exc:
            _begin(db_session, member, allowed, store, size=size, room=room)
        assert "GB" not in str(exc.value.errors)  # how full the store is, is for admins
    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, room, 201)
    _begin(db_session, member, allowed, store, size=200, room=room)
    assert len(store.multipart_uploads) == 2


@pytest.mark.parametrize("ended", ["deleted", "expired"])
def test_an_upload_that_ended_counts_in_the_room_until_its_parts_are_gone(
    db_session, member, allowed, store, ended
) -> None:
    room = _room(store, capacity=1000)  # images may use 600
    upload = _begin(db_session, member, allowed, store, size=400, room=room).upload
    if ended == "deleted":
        sif_upload.delete(db_session, member, upload=upload, now=NOW)
    else:
        assert sif_upload.end_expired(db_session, now=upload.expires_at) == 1
    db_session.commit()
    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, room, 201)
    assert sif_upload.clean_up(db_session, store) == 0


@pytest.mark.parametrize("abort_fails", [False, True])
def test_an_upload_deleted_while_it_starts_leaves_nothing(
    db_session, member, allowed, store, monkeypatch, abort_fails
) -> None:
    room, start = _room(store, capacity=1000), store.create_multipart_upload  # images may use 600

    def deleted_meanwhile(key):
        upload_id = start(key)
        sif_upload.delete(db_session, member, upload=db_session.scalars(sa.select(SifUpload)).one(), now=NOW)
        db_session.commit()
        assert sif_upload.clean_up(db_session, store) == 0  # it knows of no upload in the storage yet
        return upload_id

    def down(*_, **__):
        raise StorageUnavailableError("down")

    with monkeypatch.context() as patch:
        patch.setattr(store, "create_multipart_upload", deleted_meanwhile)
        if abort_fails:
            patch.setattr(store, "abort_multipart_upload", down)
        with pytest.raises(InvalidState, match="has ended"):
            _begin(db_session, member, allowed, store, size=400, room=room)
    upload = db_session.scalars(sa.select(SifUpload)).one()
    assert upload.state == SIF_DELETED and len(store.multipart_uploads) == abort_fails
    with pytest.raises(image_room.NoRoom):
        image_room.require(db_session, room, 201)
    assert sif_upload.clean_up(db_session, store) == 0
    assert store.multipart_uploads == {} and upload.upload_id is None
    image_room.require(db_session, room, 201)


def test_the_row_is_stored_before_the_storage_is_asked(db_session, member, allowed, store, monkeypatch) -> None:
    """`image_room.require` holds a lock for all projects, and a row must exist for what the storage keeps."""
    committed = []
    commit = db_session.commit
    monkeypatch.setattr(db_session, "commit", lambda: (committed.append(1), commit())[1])

    def broken(key):
        assert committed
        raise StorageUnavailableError("down")

    monkeypatch.setattr(store, "create_multipart_upload", broken)
    with pytest.raises(StorageUnavailableError):
        _begin(db_session, member, allowed, store)
    [upload] = sif_upload.for_project(db_session, allowed)
    assert upload.state == SIF_FAILED


def test_complete_needs_every_part_and_an_open_upload(db_session, member, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store, size=runner_api.PART_BYTES + 1).upload
    for etags in (None, "etag", [], ["a"], ["a", "b", "c"], ["a", ""], ["a", 1]):
        with pytest.raises(ValidationFailed):
            sif_upload.complete(db_session, member, upload=upload, etags=etags, store=store, now=NOW)
    for sha in ("x" * 64, "a" * 63, 5):
        with pytest.raises(ValidationFailed, match="64 hexadecimal"):
            _complete(db_session, member, upload, store, said_sha256=sha)
    with pytest.raises(InvalidState, match="has ended"):
        _complete(db_session, member, upload, store, now=upload.expires_at)
    for _ in range(2):  # the second time because the answer got lost
        sif_upload.complete(db_session, member, upload=upload, etags=["a", "b"], store=store, now=NOW)
    assert upload.state == SIF_UPLOADED and store.multipart_uploads == {}


def test_a_project_that_ended_or_is_held_meanwhile_completes_no_upload(
    db_session, member, admin, allowed, store
) -> None:
    upload = _begin(db_session, member, allowed, store).upload
    allowed.funding_hold = FundingHold.AWAITING_FUNDING
    db_session.flush()
    with pytest.raises(funding_holds.FundingHeld):
        _complete(db_session, member, upload, store)
    allowed.funding_hold, allowed.status = None, ProjectStatus.WITHDRAWN
    db_session.flush()
    with pytest.raises(InvalidState, match="withdrawn project"):
        _complete(db_session, member, upload, store)
    assert upload.state == SIF_UPLOADING and len(store.multipart_uploads) == 1


def test_a_file_that_storage_finished_is_complete_although_the_commit_was_lost(
    db_session, member, allowed, store, monkeypatch
) -> None:
    upload = _begin(db_session, member, allowed, store).upload

    def unknown(*_, **__):
        raise StorageUnavailableError("NoSuchUpload")

    monkeypatch.setattr(store, "complete_multipart_upload", unknown)
    for content in (None, SIF[:-1]):
        if content is not None:
            store.put_bytes(sif_upload.key_for(upload), content)
        with pytest.raises(StorageUnavailableError):
            _complete(db_session, member, upload, store)
        assert upload.state == SIF_UPLOADING
    store.put_bytes(sif_upload.key_for(upload), SIF)
    _complete(db_session, member, upload, store)
    assert (upload.state, upload.upload_id) == (SIF_UPLOADED, None)
    sif_upload.check_next(db_session, store, now=NOW)
    assert upload.ready


@pytest.mark.parametrize(
    ("name", "kept"),
    [
        ("image.sif", "image.sif"),
        ("C:\\Users\\me\\my image.sif", "my-image.sif"),
        ("/home/me/../x.sif", "x.sif"),
        ("<script>alert(1)<!channel>\n\x00.sif", "script-alert-1-channel-.sif"),
        ("ubuntu:24.04", "ubuntu-24.04"),
        ("\u202efis.exe", "fis.exe"),
        ("", "image.sif"),
        ("..", "image.sif"),
        ("a" * 300, "a" * 100),
    ],
)
def test_a_name_keeps_only_harmless_characters(name, kept) -> None:
    assert sif_upload.clean_name(name) == kept


# -- The worker's check --------------------------------------------------------------------------------------------


def test_a_checked_file_has_kraters_own_sha256(db_session, member, allowed, store) -> None:
    upload = _ready(db_session, member, allowed, store, said_sha256=SHA.upper())
    assert (upload.sif_sha256, upload.sif_bytes, upload.upload_bytes) == (SHA, len(SIF), None)
    assert upload.sif_key == sif_upload.key_for(upload)


@pytest.mark.parametrize(
    ("content", "why"),
    [
        (b"PK\x03\x04" + b"x" * 5000, "isn't a SIF"),
        (b"", "another size"),
        (SIF.replace(b"01\x0002\0", b"01\x0004\0", 1), "isn't for amd64"),  # the header says arm64
        (make_sif(b"x" * 600, arch=b"04\0"), "isn't for amd64"),  # only the partition does
        (make_sif(b"x" * 600, partitions=[(1, 2), (2, 4)]), "one squashfs partition"),
        (make_sif(b"x" * 600, partitions=[]), "one squashfs partition"),
        (SIF[:200], "one squashfs partition"),
        (make_sif(b"x" * 600, besides=(b"ok", b"\xff" * (3 << 20))), "more than 8 MB of text besides"),
    ],
)
def test_a_file_that_isnt_one_krater_can_run_is_refused(db_session, member, allowed, store, content, why) -> None:
    upload = _begin(db_session, member, allowed, store, size=max(len(content), 1)).upload
    _complete(db_session, member, upload, store)
    store.put_bytes(sif_upload.key_for(upload), content)
    sif_upload.check_next(db_session, store, now=NOW)
    assert upload.state == SIF_FAILED and why in upload.error
    assert why in _refused(db_session, member, allowed, upload)["sif"]
    assert sif_upload.clean_up(db_session, store) == 0 and store.list_prefix("") == []


@pytest.mark.parametrize("change", ["size", "content", "gone"])
def test_a_file_that_changed_on_the_way_is_refused(db_session, member, allowed, store, change) -> None:
    upload = _upload(db_session, member, allowed, store, said_sha256=SHA)
    key = sif_upload.key_for(upload)
    if change == "gone":
        store.delete(key)
    else:
        store.put_bytes(key, SIF + b"x" if change == "size" else SIF[:-1] + b"x")
    sif_upload.check_next(db_session, store, now=NOW)
    said = {"size": "another size", "content": "changed on the way", "gone": "isn't in storage"}[change]
    assert upload.state == SIF_FAILED and said in upload.error


def test_a_file_that_changed_after_the_check_is_never_a_clean_scan(
    db_session, member, allowed, store, worker, fake
) -> None:
    """Nothing can write to it then. If something did, the scan would be of other bytes than the ones that run."""
    upload = _ready(db_session, member, allowed, store)
    job = _submit(db_session, member, allowed, upload)
    store.put_bytes(upload.sif_key, SIF[:-1] + b"x")
    scan = worker.next(idle=False)
    assert scan.scanned_at is None and "isn't the file that Krater checked" in scan.error
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.QUEUED and _machines(db_session) == 0


def test_a_file_whose_text_storage_doesnt_give_stays_for_the_next_run(
    db_session, member, allowed, store, monkeypatch
) -> None:
    upload = _upload(db_session, member, allowed, store, make_sif(tar(a=b"x"), besides=(b"", b'{"a":"\\ud800"}')))
    with monkeypatch.context() as patch:
        patch.setattr(store, "read_range", lambda *_: b"short")
        with pytest.raises(StorageUnavailableError):
            sif_upload.check_next(db_session, store, now=NOW)
        assert upload.state == SIF_UPLOADED
    sif_upload.check_next(db_session, store, now=NOW)
    assert upload.ready


def test_an_upload_deleted_while_krater_reads_it_stays_deleted(db_session, member, allowed, store, monkeypatch) -> None:
    upload = _upload(db_session, member, allowed, store)
    read = sif.read_stored

    def deleted_meanwhile(*args):
        stored = read(*args)
        sif_upload.delete(db_session, member, upload=upload, now=NOW)
        db_session.commit()
        return stored

    monkeypatch.setattr(sif, "read_stored", deleted_meanwhile)
    assert sif_upload.check_next(db_session, store, now=NOW) is None
    assert upload.state == SIF_DELETED and upload.sif_key is None


def test_an_abandoned_upload_goes(db_session, member, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store).upload
    assert sif_upload.end_expired(db_session, now=NOW + 5 * HOUR) == 0
    assert sif_upload.end_expired(db_session, now=NOW + 6 * HOUR) == 1
    db_session.commit()
    assert upload.state == SIF_FAILED and "within 6 hours" in upload.error
    assert sif_upload.clean_up(db_session, store) == 0
    assert store.multipart_uploads == {} and upload.upload_bytes is None


def test_the_task_checks_ends_and_cleans_also_with_uploads_off(db_session, member, allowed, store, monkeypatch) -> None:
    checked = _upload(db_session, member, allowed, store)
    late = _begin(db_session, member, allowed, store, now=NOW - timedelta(days=3650)).upload
    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    monkeypatch.setattr(worker_app, "get_job_image_store", lambda: store)
    monkeypatch.setattr(worker_app, "get_sessionmaker", lambda: lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    failures = []
    monkeypatch.setattr(worker_app, "_report_failure", lambda key, text: failures.append((key, text)))
    worker_app.sif_uploads(0)
    assert (checked.state, late.state, store.multipart_uploads, failures) == (SIF_READY, SIF_FAILED, {}, [])
    monkeypatch.setattr(sif_upload, "end_expired", lambda *_, **__: 1 / 0)
    worker_app.sif_uploads(0)
    assert failures == [("sif_upload", "The task that checks uploaded SIFs stopped on a ZeroDivisionError.")]


# -- Jobs ----------------------------------------------------------------------------------------------------------


def test_jobs_run_the_checked_file_once_it_is_scanned(db_session, member, allowed, store, worker, fake) -> None:
    upload = _ready(db_session, member, allowed, store)
    jobs = [_submit(db_session, member, allowed, upload, name=name) for name in ("one", "two")]
    assert jobs[0].image == f"Uploaded SIF image.sif (sha256 {SHA[:12]})"
    assert jobs[0].image_warnings == [sif_upload.CHECKS_SKIPPED]
    assert (jobs[0].image_import_id, jobs[0].image_copy_id, jobs[0].definition_build_id) == (None, None, None)
    worker.schedule(fake, "cloud")
    assert "is scanning its image" in jobs[0].state_reason and _machines(db_session) == 0

    scan = worker.next(idle=False)
    assert (scan.project_id, scan.digest) == (allowed.id, f"sha256:{SHA}")
    worker.schedule(fake, "cloud")
    assert jobs[0].state is ComputeJobState.STARTING, jobs[0].state_reason
    assert sif.for_job(jobs[0]) == sif.Sif(key=upload.sif_key, sha256=SHA, bytes=len(SIF))
    assert sif.for_job(jobs[1]) == sif.for_job(jobs[0])


def test_a_blocked_upload_fails_its_job(db_session, member, allowed, store, worker, fake) -> None:
    job = _submit(db_session, member, allowed, _ready(db_session, member, allowed, store))
    worker.scanner.findings = Findings([SECRET_FOUND], [], "Fake")
    assert worker.next(idle=False).blocked == "private_key"
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and _machines(db_session) == 0


def test_where_a_job_on_an_upload_cant_run(db_session, member, admin, allowed, store, monkeypatch) -> None:
    upload = _ready(db_session, member, allowed, store)
    assert "runs only container images" in _refused(db_session, member, allowed, upload, provider="vast")["sif"]
    from krater.models import ComputeJobKind

    box = {"kind": ComputeJobKind.BOX, "command": None}
    assert "not boxes" in _refused(db_session, member, allowed, upload, **box)["sif"]
    both = _refused(db_session, member, allowed, upload, definition_id=uuid.uuid4())
    assert both == {"sif": "Choose a definition file or an uploaded SIF, not both."}
    assert db_session.scalars(sa.select(ComputeJob)).all() == []


def test_a_file_bigger_than_the_jobs_disk_is_refused(db_session, member, allowed, store) -> None:
    upload = _ready(db_session, member, allowed, store)
    upload.sif_bytes = 33 * 10**9
    db_session.flush()
    assert "Ask for 43 GB" in _refused(db_session, member, allowed, upload)["disk_gb"]


def test_another_projects_upload_gets_the_answer_of_an_unknown_one(
    db_session, member, admin, allowed, other_project, store
) -> None:
    sif_upload.allow(db_session, admin, other_project, True, reason="Too.")
    upload = _ready(db_session, member, allowed, store, name="theirs.sif")
    unknown = _refused(db_session, member, other_project, uuid.uuid4())
    assert _refused(db_session, member, other_project, upload) == unknown == {
        "sif": "The project has no such uploaded SIF."
    }  # fmt: skip
    with pytest.raises(NotFound):
        sif_upload.get(db_session, other_project, upload.id)
    assert sif_upload.for_project(db_session, other_project) == []
    answers = set()
    for name in ("theirs.sif", "nothing.sif"):
        with pytest.raises(ValidationFailed) as exc:
            sif_upload.find(db_session, other_project, name)
        answers.add(exc.value.errors["sif"])
    assert len(answers) == 1


def test_a_name_finds_the_one_ready_upload_that_has_it(db_session, member, allowed, store) -> None:
    first = _ready(db_session, member, allowed, store, name="my image.sif")
    assert sif_upload.find(db_session, allowed, "my image.sif") == first.id
    assert sif_upload.find(db_session, allowed, str(first.id)) == first.id
    _ready(db_session, member, allowed, store, name="my-image.sif")
    with pytest.raises(ValidationFailed, match="Give its id"):
        sif_upload.find(db_session, allowed, "my-image.sif")


def test_a_job_cant_name_an_upload_that_isnt_ready(db_session, member, allowed, store) -> None:
    upload = _begin(db_session, member, allowed, store).upload
    assert "still being uploaded" in _refused(db_session, member, allowed, upload)["sif"]
    _complete(db_session, member, upload, store)
    assert "still being checked" in _refused(db_session, member, allowed, upload)["sif"]
    sif_upload.delete(db_session, member, upload=upload, now=NOW)
    assert "The team deleted this file" in _refused(db_session, member, allowed, upload)["sif"]


def test_a_job_whose_uploaded_file_is_lost_fails_before_a_machine_is_rented(
    db_session, member, allowed, store, worker, fake
) -> None:
    upload = _ready(db_session, member, allowed, store)
    job = _submit(db_session, member, allowed, upload)
    worker.next(idle=False)
    store.delete(upload.sif_key)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and "Upload it again" in job.state_reason
    assert _machines(db_session) == 0


# -- Deleting ------------------------------------------------------------------------------------------------------


def test_the_team_deletes_only_what_no_unfinished_job_uses(db_session, member, allowed, store) -> None:
    upload = _ready(db_session, member, allowed, store)
    job = _submit(db_session, member, allowed, upload, name="train")
    with pytest.raises(InvalidState, match="The job train uses this file"):
        sif_upload.delete(db_session, member, upload=upload, now=NOW)
    job.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    for _ in range(2):
        sif_upload.delete(db_session, member, upload=upload, now=NOW)
    db_session.commit()
    sif_upload.clean_up(db_session, store)
    assert store.list_prefix("") == [] and sif_upload.for_project(db_session, allowed) == []
    assert job.sif_upload.sif_sha256 == SHA  # what the job ran


def test_a_client_that_gave_up_deletes_only_an_unfinished_upload(db_session, member, allowed, store) -> None:
    opened, waiting = _begin(db_session, member, allowed, store).upload, _upload(db_session, member, allowed, store)
    failed = _begin(db_session, member, allowed, store).upload
    sif_upload.end(failed, SIF_FAILED, "why", now=NOW)
    for upload, state in ((opened, SIF_DELETED), (waiting, SIF_UPLOADED), (failed, SIF_FAILED)):
        sif_upload.delete(db_session, member, upload=upload, now=NOW, unfinished=True)
        assert upload.state == state
    assert failed.error == "why"
    sif_upload.check_next(db_session, store, now=NOW)
    sif_upload.delete(db_session, member, upload=waiting, now=NOW, unfinished=True)
    assert waiting.ready
    sif_upload.delete(db_session, member, upload=waiting, now=NOW)
    assert waiting.state == SIF_DELETED


def test_a_finished_projects_uploads_go_with_its_other_files(db_session, member, allowed, store) -> None:
    upload, opened = _ready(db_session, member, allowed, store), _begin(db_session, member, allowed, store).upload
    job = _submit(db_session, member, allowed, upload)
    job.state = ComputeJobState.RUNNING
    allowed.status, allowed.files_delete_on = ProjectStatus.WITHDRAWN, NOW - HOUR
    db_session.commit()

    def run() -> None:
        compute_watch.delete_due_files(db_session, store, store, now=NOW)

    run()
    assert upload.ready and store.head(upload.sif_key) is not None  # its job hasn't ended
    assert opened.state == SIF_DELETED and store.multipart_uploads == {}
    job.state = ComputeJobState.CANCELLED
    db_session.commit()
    run()
    assert upload.state == SIF_DELETED and "project finished" in upload.error
    assert store.list_prefix("") == []


def test_uploads_that_an_earlier_release_left_go_too(db_session, member, allowed, store) -> None:
    """It knows no uploads, so it said that the finished project's files are gone."""
    upload = _ready(db_session, member, allowed, store)
    allowed.status, allowed.files_delete_on, allowed.files_deleted_at = ProjectStatus.WITHDRAWN, NOW - HOUR, NOW - HOUR
    db_session.commit()
    compute_watch.delete_due_files(db_session, store, store, now=NOW)
    assert upload.state == SIF_DELETED and store.list_prefix("") == []
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == []


def test_the_hourly_cleanup_deletes_only_what_no_upload_owns(db_session, member, allowed, store) -> None:
    ready, waiting = _ready(db_session, member, allowed, store), _upload(db_session, member, allowed, store)
    opened = _begin(db_session, member, allowed, store).upload
    leftover = f"{sif_upload.folder(ready)}old.sif"
    store.put_bytes(leftover, b"x")
    gone = _upload(db_session, member, allowed, store)
    sif_upload.end(gone, SIF_FAILED, "x", now=NOW)
    db_session.commit()
    image_import.abort_unfinished_uploads(store)
    assert image_cleanup.delete_unused(db_session, store).objects == 2
    assert {item.key for item in store.list_prefix("")} == {ready.sif_key, sif_upload.key_for(waiting)}
    assert list(store.multipart_uploads) == [opened.upload_id]


def test_an_import_can_never_name_an_uploaded_file(db_session, member, allowed, store) -> None:
    upload = _ready(db_session, member, allowed, store)
    with pytest.raises(ValueError, match="member's upload"):
        ImageImport(project_id=allowed.id, sif_key=upload.sif_key)


def test_an_upload_stays_while_a_job_on_it_is_being_submitted(engine) -> None:
    """Two sessions, so with rows of its own (`tests/services/test_concurrency.py`)."""
    from krater.services.actor import GROUP_MEMBER, Actor

    with Session(engine, expire_on_commit=False) as setup:
        user = User(weave_sub=f"SIF-{uuid.uuid4()}")
        setup.add(user)
        setup.flush()
        project = Project(title="Race", submitter_id=user.id)
        setup.add(project)
        setup.flush()
        setup.add(ProjectComputeSettings(project_id=project.id, sif_uploads=True))
        ready = {"sif_key": "x", "sif_sha256": "a" * 64, "sif_bytes": 1, "created_at": NOW, "expires_at": NOW}
        upload = SifUpload(project_id=project.id, name="a", state=SIF_READY, uploaded_by_id=user.id, **ready)
        setup.add(upload)
        setup.commit()
        try:
            with Session(engine) as submitting, Session(engine) as deleting:
                sif_upload.for_job(submitting, submitting.get(Project, project.id), upload.id)
                actor = Actor(user=deleting.get(User, user.id), groups=frozenset({GROUP_MEMBER}))
                row = deleting.get(SifUpload, upload.id)
                with pytest.raises(InvalidState, match="using this file right now"):
                    sif_upload.delete(deleting, actor, upload=row, now=NOW)
                deleting.rollback()
                submitting.commit()  # with no job in the end
                sif_upload.delete(deleting, actor, upload=row, now=NOW)
                assert row.state == SIF_DELETED
        finally:
            setup.rollback()
            for model, column in (
                (SifUpload, SifUpload.project_id),
                (ProjectComputeSettings, ProjectComputeSettings.project_id),
                (Project, Project.id),
            ):
                setup.execute(sa.delete(model).where(column == project.id))
            setup.execute(sa.delete(User).where(User.id == user.id))
            setup.commit()


def test_an_upload_is_scanned_again_each_week_like_any_stored_image(db_session, member, allowed, store, worker) -> None:
    _ready(db_session, member, allowed, store)
    assert worker.next(idle=True).attempts == 0
    worker.now = NOW + image_scan.RESCAN_AFTER - HOUR
    assert worker.next(idle=True) is None
    worker.now += HOUR
    assert worker.next(idle=True) is not None


def test_an_admin_with_a_reason_deletes_a_sif_a_job_uses(db_session, member, admin, allowed, store) -> None:
    upload = _ready(db_session, member, allowed, store)
    job = _submit(db_session, member, allowed, upload)

    with pytest.raises(InvalidState, match="As an admin you can delete it anyway"):
        sif_upload.delete(db_session, admin, upload=upload, now=NOW)
    with pytest.raises(InvalidState, match=job.name):
        sif_upload.delete(db_session, member, upload=upload, now=NOW)
    sif_upload.delete(db_session, admin, upload=upload, now=NOW, reason="leaked a secret")

    assert upload.state == SIF_DELETED
    event = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == sif_upload.AUDIT_SIF_DELETED)).one()
    assert event.reason == "leaked a secret"
    assert event.payload["overrode"] == ["used_by_job"] and event.payload["used_by"] == job.name
