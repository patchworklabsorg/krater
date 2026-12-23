"""Deleting images (`krater.compute.image_cleanup`, `compute_watch.delete_due_files`): a finished project's go with its
other files, a failed try's go every hour, and no ready image ever lacks its files."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import image_cleanup, image_copy, image_import
from krater.models import (
    AuditEvent,
    ComputeEvent,
    ComputeJobState,
    ImageCopy,
    ImageImport,
    PartnerAssignment,
    PartnerMachine,
    ProjectStatus,
    StorageUsage,
)
from krater.models.compute_job import ACTIVE_JOB_STATES
from krater.models.image_import import FILES_DELETED, IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.services import compute_watch
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from tests.compute.conftest import new_project
from tests.compute.test_scheduler import NOW
from tests.services.test_compute_watch import _job

GB = 10**9


class Store(FakeObjectStore):
    """Checks on every delete that no committed ready image uses the file, and can fail for some keys."""

    def __init__(self, session) -> None:
        super().__init__()
        self.session, self.broken, self.unsaved, self.failures = session, "", False, 0
        sa.event.listen(session, "after_flush", lambda *_: self._changed(True))
        sa.event.listen(session, "after_commit", lambda _: self._changed(False))

    def _changed(self, unsaved: bool) -> None:
        self.unsaved = unsaved

    def delete(self, key: str) -> None:
        if self.broken and self.broken in key:
            self.failures += 1
            raise StorageUnavailableError(f"could not delete {key!r}")
        pointing = self.session.scalar(
            sa.select(ImageImport).where(ImageImport.sif_key == key, ImageImport.state == IMPORT_READY)
        )
        assert pointing is None, "a ready import points to this file"
        for copy in self.session.scalars(sa.select(ImageCopy).where(ImageCopy.state == IMPORT_READY)):
            used = [image_copy.blob_key(copy.project_id, digest) for digest in [*copy.manifests, *copy.blobs]]
            assert key not in used, "a ready copy uses this file"
        assert not self.unsaved, "deleted before the commit"
        super().delete(key)

    def delete_quietly(self, key: str) -> None:
        super().delete(key)

    def stored(self, prefix: str = "") -> list[str]:
        return [item.key for item in self.list_prefix(prefix)]


@pytest.fixture
def store(db_session) -> Store:
    return Store(db_session)


def _import(db_session, store, project, digit="d", *, state=IMPORT_READY, sha=None, **fields) -> ImageImport:
    row = ImageImport(
        project_id=project.id,
        source_digest=f"sha256:{digit * 64}",
        source_image="ghcr.io/alice/train:v3",
        state=state,
        needs_sif=True,
        created_at=NOW,
        **fields,
    )
    if state == IMPORT_READY:
        row.sif_sha256, row.sif_bytes = sha or digit * 64, 4 * GB
        row.sif_key = _stored(store, row, row.sif_sha256)
    db_session.add(row)
    db_session.flush()
    return row


def _stored(store, row, sha) -> str:
    key = image_import.sif_key(row.project_id, row.source_digest, sha)
    store.put(key, content_type="", size_bytes=4 * GB)
    return key


def _copy(db_session, store, project, digit="d", *, layers=("1",), state=IMPORT_READY, **fields) -> ImageCopy:
    """A copy with its manifest and `layers` stored. Only a ready one lists them."""
    row = ImageCopy(
        project_id=project.id,
        source_digest=f"sha256:{digit * 64}",
        source_image="ghcr.io/alice/train:v3",
        state=state,
        created_at=NOW,
        **fields,
    )
    if state == IMPORT_READY:
        row.manifests = {row.source_digest: "application/vnd.oci.image.manifest.v1+json"}
        row.blobs = {f"sha256:{layer * 64}": GB for layer in layers}
    for each in (digit, *layers):
        _layer(store, project, each)
    db_session.add(row)
    db_session.flush()
    return row


def _layer(store, project, digit) -> str:
    key = image_copy.blob_key(project.id, f"sha256:{digit * 64}")
    store.put(key, content_type="", size_bytes=GB)
    return key


def _output(store, project, name="a.txt") -> str:
    key = f"projects/{project.id}/jobs/j/outputs/{name}"
    store.put(key, content_type="", size_bytes=10)
    return key


def _finish(db_session, project, status=ProjectStatus.COMPLETED, *, on=NOW):
    project.status, project.finished_at, project.files_delete_on = status, on - timedelta(days=30), on
    db_session.commit()
    return project


def _events(db_session) -> list[dict]:
    stmt = sa.select(AuditEvent.payload).where(AuditEvent.action == compute_watch.AUDIT_FILES_DELETED)
    return list(db_session.scalars(stmt.order_by(AuditEvent.created_at)))


# -- A finished project --------------------------------------------------------------------------------------------


def test_a_finished_projects_sifs_go_on_its_date(db_session, member, project, store) -> None:  # noqa: F811
    other = new_project(db_session, member, title="Still going")
    rows = [_import(db_session, store, project, digit) for digit in "12"]
    theirs = _import(db_session, store, other, "1")
    _output(store, project)
    upload = store.create_multipart_upload(image_import.sif_key(project.id, rows[0].source_digest, "9" * 64))
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW - timedelta(minutes=1)) == []
    assert len(store.stored("images/")) == 3

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [theirs.sif_key]
    assert upload not in store.multipart_uploads
    assert project.files_deleted_at == NOW
    for row in rows:
        assert (row.state, row.sif_key, row.error) == (IMPORT_FAILED, None, FILES_DELETED)
        assert row.sif_sha256  # what its jobs ran
    assert theirs.state == IMPORT_READY
    (event,) = _events(db_session)
    assert (event["objects"], event["bytes"]) == (3, 8 * GB + 10)
    assert (event["image_objects"], event["image_bytes"]) == (2, 8 * GB)


def test_a_finished_projects_copies_go_too(db_session, member, project, store) -> None:  # noqa: F811
    other = new_project(db_session, member, title="Still going")
    ready = _copy(db_session, store, project, "a", layers="12")
    waiting = _copy(db_session, store, project, "b", layers="3", state=IMPORT_PENDING, attempts=1, no_room=True)
    theirs = _copy(db_session, store, other, "a", layers="1")
    upload = store.create_multipart_upload(image_copy.blob_key(project.id, "sha256:" + "4" * 64))
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]

    assert set(store.stored()) == {image_copy.blob_key(other.id, f"sha256:{digit * 64}") for digit in "a1"}
    assert upload not in store.multipart_uploads
    for row in (ready, waiting):
        assert (row.state, row.error, row.manifests, row.blobs) == (IMPORT_FAILED, FILES_DELETED, None, None)
        assert (row.next_try_at, row.no_room) == (None, False)
    assert theirs.ready
    (event,) = _events(db_session)
    assert (event["image_objects"], event["image_bytes"]) == (5, 5 * GB)
    again = image_copy.request(db_session, project.id, "ghcr.io/alice/train:v4", ready.source_digest, now=NOW)
    assert again is ready and (ready.state, ready.error) == (IMPORT_PENDING, None)


def test_a_job_that_has_not_ended_keeps_its_copy_and_the_layers_it_shares(db_session, member, project, store) -> None:  # noqa: F811
    used = _copy(db_session, store, project, "a", layers="12")
    unused = _copy(db_session, store, project, "b", layers="23")
    job = _job(db_session, project, member)
    job.state, job.image_copy_id = ComputeJobState.RUNNING, used.id
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == []
    assert (used.state, unused.state, project.files_deleted_at) == (IMPORT_READY, IMPORT_FAILED, None)
    assert set(store.stored()) == {image_copy.blob_key(project.id, f"sha256:{digit * 64}") for digit in "a12"}

    job.state = ComputeJobState.SUCCEEDED
    db_session.commit()
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == []


def test_a_layer_that_cannot_be_deleted_leaves_the_project_to_do(db_session, project, store) -> None:  # noqa: F811
    _copy(db_session, store, project, "a", layers="1")
    _finish(db_session, project)
    store.broken = "/blobs/a"  # the last
    with pytest.raises(StorageUnavailableError):
        compute_watch.delete_due_files(db_session, store, store, now=NOW)
    assert project.files_deleted_at is None and len(store.stored()) == 1
    store.broken = ""
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [] and project.files_deleted_at == NOW


def test_images_in_a_store_of_their_own_go_from_there(db_session, project, store) -> None:  # noqa: F811
    images = Store(db_session)
    _import(db_session, images, project)
    _copy(db_session, images, project, "a")
    _output(store, project)
    _finish(db_session, project)
    images.broken = "images/"
    with pytest.raises(StorageUnavailableError):
        compute_watch.delete_due_files(db_session, store, images, now=NOW)
    assert project.files_deleted_at is None
    images.broken = ""
    assert compute_watch.delete_due_files(db_session, store, images, now=NOW) == [project.id]
    assert images.stored() == store.stored() == []


@pytest.mark.parametrize("make", [_import, _copy])
def test_the_scheduler_does_not_make_a_deleted_image_again(db_session, project, store, make) -> None:  # noqa: F811
    """It read the image as ready, and then found its file gone (`Scheduler._check_stored`)."""
    row = make(db_session, store, project)
    _finish(db_session, project)
    seen = image_copy.stored_key(row)
    connection = db_session.connection()
    released_by_another = sa.orm.Session(connection, join_transaction_mode="create_savepoint")
    assert image_cleanup.release(released_by_another, project.id, now=NOW) == 0
    released_by_another.commit()
    assert row.state == IMPORT_READY and seen  # what this session still believes

    image_import.rebuild_lost(db_session, row, now=NOW)

    assert (row.state, row.error) == (IMPORT_FAILED, FILES_DELETED)


def test_an_image_made_again_for_a_waiting_job_is_not_taken_from_it(db_session, member, project, store) -> None:  # noqa: F811
    """The other way round: its file is lost, a job waits, and the hourly run comes by."""
    row = _import(db_session, store, project)
    job = _job(db_session, project, member)
    job.state, job.image_import_id = ComputeJobState.QUEUED, row.id
    image_import.rebuild_lost(db_session, row, now=NOW)
    started = _stored(store, row, "e" * 64)
    db_session.commit()

    image_cleanup.delete_unused(db_session, store)

    assert row.state == IMPORT_PENDING and started in store.stored()


def test_a_later_job_builds_a_deleted_sif_again(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project)
    _finish(db_session, project)
    compute_watch.delete_due_files(db_session, store, store, now=NOW)

    again = image_import.request(db_session, project.id, "ghcr.io/alice/train:v4", row.source_digest, now=NOW)

    assert again is row
    assert (row.state, row.attempts, row.error) == (IMPORT_PENDING, 0, None)


@pytest.mark.parametrize("state", sorted(ACTIVE_JOB_STATES))
def test_a_job_that_has_not_ended_keeps_its_sif(db_session, member, project, store, state) -> None:  # noqa: F811
    used, unused = _import(db_session, store, project, "1"), _import(db_session, store, project, "2")
    job = _job(db_session, project, member)
    job.state, job.image_import_id = state, used.id
    _output(store, project)
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == []
    assert store.stored() == [used.sif_key]
    assert (used.state, unused.state, project.files_deleted_at) == (IMPORT_READY, IMPORT_FAILED, None)
    # An hour with nothing more to delete writes no event.
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == []
    assert len(_events(db_session)) == 1

    job.state = ComputeJobState.CANCELLED
    db_session.commit()
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [] and used.state == IMPORT_FAILED
    assert [event["image_objects"] for event in _events(db_session)] == [1, 1]


def test_a_finished_projects_queued_job_is_cancelled_and_keeps_nothing(db_session, member, project, store) -> None:  # noqa: F811
    """With its provider off no scheduler pass would ever end it."""
    db_session.autoflush = False  # as the worker's (`krater.db.get_sessionmaker`)
    row = _import(db_session, store, project)
    active, waiting = _job(db_session, project, member), _job(db_session, project, member)
    active.state, waiting.state, waiting.image_import_id = ComputeJobState.RUNNING, ComputeJobState.QUEUED, row.id
    waiting.hold_cents = 50
    theirs = _job(db_session, new_project(db_session, member, title="Still going"), member)
    theirs.state = ComputeJobState.QUEUED
    _finish(db_session, project)

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]

    assert (waiting.state, waiting.ended_at, waiting.hold_cents) == (ComputeJobState.CANCELLED, NOW, 0)
    assert waiting.state_reason == "The project is completed."
    (event,) = db_session.scalars(sa.select(ComputeEvent)).all()
    assert (event.job_id, event.kind) == (waiting.id, "cancelled")
    assert (active.state, theirs.state) == (ComputeJobState.RUNNING, ComputeJobState.QUEUED)
    assert store.stored() == []


def test_a_queued_job_stays_until_its_projects_date(db_session, member, project, store) -> None:  # noqa: F811
    job = _job(db_session, project, member)
    job.state = ComputeJobState.QUEUED
    _finish(db_session, project)
    compute_watch.delete_due_files(db_session, store, store, now=NOW - timedelta(minutes=1))
    assert job.state is ComputeJobState.QUEUED


@pytest.mark.parametrize("make", [_import, _copy])
@pytest.mark.parametrize("state", [IMPORT_READY, IMPORT_PENDING])
def test_images_that_an_earlier_release_left_go_too(db_session, project, store, make, state) -> None:  # noqa: F811
    """It deleted the project's other files, and said so in `files_deleted_at`."""
    row = make(db_session, store, project, state=state)
    earlier = NOW - timedelta(days=3)
    _finish(db_session, project, on=earlier).files_deleted_at = earlier
    db_session.commit()

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert (row.state, store.stored(), project.files_deleted_at) == (IMPORT_FAILED, [], earlier)
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == []


def test_a_sif_outside_its_folder_goes_and_is_found_again_after_an_error(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project)
    elsewhere = f"images/{project.id}/{'d' * 64}/{'d' * 64}.sif"
    store.delete_quietly(row.sif_key)
    row.sif_key = elsewhere
    store.put(elsewhere, content_type="", size_bytes=4 * GB)
    _finish(db_session, project)
    store.broken = elsewhere

    with pytest.raises(StorageUnavailableError):
        compute_watch.delete_due_files(db_session, store, store, now=NOW)
    assert (row.state, row.sif_key, project.files_deleted_at) == (IMPORT_FAILED, elsewhere, None)

    store.broken = ""
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [] and row.sif_key is None
    (event,) = _events(db_session)
    assert (event["image_objects"], event["image_bytes"]) == (1, 4 * GB)


def test_a_store_that_fails_is_left_alone_for_the_rest_of_the_run(db_session, member, project, store) -> None:  # noqa: F811
    images = Store(db_session)
    others = [new_project(db_session, member, title=title) for title in "ab"]
    for each in (project, *others):
        _import(db_session, images, each, "1")
        _copy(db_session, images, each, "a")
        _output(store, each)
        _finish(db_session, each)
    images.broken = "images/"

    with pytest.raises(StorageUnavailableError):
        compute_watch.delete_due_files(db_session, store, images, now=NOW)
    assert images.failures == 2 and store.stored() == []  # one in each pass, and the other store's part is done
    images.failures = 0
    assert image_cleanup.delete_unused(db_session, images).error is not None
    assert images.failures == 2

    images.broken = ""
    assert len(compute_watch.delete_due_files(db_session, store, images, now=NOW)) == 3
    assert images.stored() == []


def test_an_active_project_loses_nothing(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project)
    _output(store, project)
    _finish(db_session, project, ProjectStatus.APPROVED)  # active again, with the date it once got

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW + timedelta(days=9)) == []
    assert image_cleanup.delete_unused(db_session, store).objects == 0
    assert len(store.stored()) == 2 and row.state == IMPORT_READY


def test_a_project_active_again_during_the_run_loses_nothing(db_session, member, project, store) -> None:  # noqa: F811
    """The run lists the due projects once, and those before it can take long."""
    second = new_project(db_session, member, title="Second")
    rows = [_import(db_session, store, each) for each in (project, second)]
    for each in (project, second):
        _finish(db_session, each)
    delete = store.delete

    def reopens(key: str) -> None:
        delete(key)
        for row, each in zip(rows, (project, second), strict=True):
            if row.sif_key:  # the one the run has yet to come to
                each.status = ProjectStatus.APPROVED
                db_session.commit()

    store.delete = reopens
    (done,) = compute_watch.delete_due_files(db_session, store, store, now=NOW)
    (kept,) = [row for row in rows if row.project_id != done]
    assert kept.state == IMPORT_READY and store.stored() == [kept.sif_key]


def test_a_project_without_a_date_keeps_its_sifs(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project)
    _finish(db_session, project)
    project.files_delete_on = None
    db_session.commit()
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW + timedelta(days=3650)) == []
    assert store.stored() == [row.sif_key] and row.state == IMPORT_READY


def test_an_import_still_waiting_ends_with_its_project(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project, state=IMPORT_PENDING, attempts=1)
    _stored(store, row, "1" * 64)
    _finish(db_session, project)
    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [] and row.state == IMPORT_FAILED


@pytest.mark.parametrize("broken", ["images/", "projects/"])
def test_a_storage_error_leaves_the_rest_done_and_is_tried_again(
    db_session,
    member,
    project,  # noqa: F811
    store,
    monkeypatch,
    caplog,
    broken,
) -> None:
    monkeypatch.setattr(logging.getLogger("krater.services.compute_watch"), "disabled", False)
    others = [new_project(db_session, member, title=title) for title in ("Before", "After")]
    for each in (project, *others):
        _import(db_session, store, each)
        _output(store, each)
        _finish(db_session, each)
    store.broken = image_import.project_prefix(project.id) if broken == "images/" else f"projects/{project.id}"

    with pytest.raises(StorageUnavailableError):
        compute_watch.delete_due_files(db_session, store, store, now=NOW)

    left = store.stored()
    assert any(key.startswith(store.broken) for key in left) and project.files_deleted_at is None
    if broken == "projects/":  # an image's error ends the run for the images of the projects after it
        assert len(left) == 1 and [each.files_deleted_at for each in others] == [NOW, NOW]
    assert not [key for key in left if key.startswith("projects/") and broken == "images/"]
    assert not db_session.scalars(sa.select(ImageImport).where(ImageImport.state == IMPORT_READY)).all()
    assert str(project.id) in caplog.text

    store.broken = ""
    assert project.id in compute_watch.delete_due_files(db_session, store, store, now=NOW)
    assert store.stored() == [] and {each.files_deleted_at for each in others} == {NOW}
    events = _events(db_session)  # each run's event counts what it deleted
    assert (sum(event["objects"] for event in events), sum(event["image_objects"] for event in events)) == (6, 3)


# -- Leftovers -----------------------------------------------------------------------------------------------------


def test_leftovers_go_and_what_an_import_uses_stays(db_session, member, project, store) -> None:  # noqa: F811
    ready = _import(db_session, store, project, "1")
    failed = _import(db_session, store, project, "2", state=IMPORT_FAILED)
    waiting = _import(db_session, store, project, "3", state=IMPORT_PENDING, attempts=1)
    _stored(store, ready, "9" * 64)  # an earlier try's
    _stored(store, failed, "8" * 64)
    may_be_running = _stored(store, waiting, "7" * 64)
    for row in (ready, failed, waiting):
        store.create_multipart_upload(image_import.sif_key(project.id, row.source_digest, "6" * 64))
    others = [
        image_import.PRIVACY_CHECK_KEY,
        f"{image_import.project_prefix(project.id)}definitions/one.sif",
        _output(store, project),
    ]
    for key in others[:2]:
        store.put(key, content_type="", size_bytes=1)
    db_session.commit()

    gone = image_cleanup.delete_unused(db_session, store)

    assert (gone.objects, gone.bytes, gone.error) == (2, 8 * GB, None)
    assert set(store.stored()) == {ready.sif_key, may_be_running, *others}
    assert list(store.multipart_uploads.values()) == [image_import.sif_key(project.id, waiting.source_digest, "6" * 64)]


def test_layers_that_no_ready_copy_uses_go(db_session, member, project, store) -> None:  # noqa: F811
    ready = _copy(db_session, store, project, "a", layers="12")
    _copy(db_session, store, project, "b", layers="23", state=IMPORT_FAILED)
    building = new_project(db_session, member, title="Building")
    _copy(db_session, store, building, "a", layers="1", state=IMPORT_PENDING)
    _copy(db_session, store, building, "b", layers="2", state=IMPORT_FAILED)
    uploads = [
        store.create_multipart_upload(image_copy.blob_key(each.id, "sha256:" + "5" * 64))
        for each in (project, building)
    ]
    db_session.commit()

    gone = image_cleanup.delete_unused(db_session, store)

    assert (gone.objects, gone.error) == (2, None)
    assert {key for key in store.stored() if image_import.project_prefix(project.id) in key} == {
        image_copy.blob_key(project.id, digest) for digest in [*ready.manifests, *ready.blobs]
    }
    # A copy that is still waiting may be storing its layers now.
    assert len(store.stored(image_import.project_prefix(building.id))) == 4
    assert list(store.multipart_uploads) == uploads[1:]


def test_a_failed_import_does_not_keep_the_file_it_once_had(db_session, project, store) -> None:  # noqa: F811
    row = _import(db_session, store, project)
    row.state = IMPORT_FAILED  # its file was lost, no try worked, and then the file came back
    key = row.sif_key
    db_session.commit()
    machine = PartnerMachine(site_code="PTN-1", machine_key="m-1", gpu_name="RTX 3090", num_gpus=1, first_seen_at=NOW,
                             last_seen_at=NOW)  # fmt: skip
    getting = PartnerAssignment(machine=machine, label="job", gpu_indexes=[0], disk_gb=1, launch={"sif_key": key},
                                created_at=NOW)  # fmt: skip
    db_session.add_all([machine, getting])
    db_session.commit()
    image_cleanup.delete_unused(db_session, store)
    assert key in store.stored()  # a machine may still download it
    getting.ended_at = NOW
    db_session.commit()
    image_cleanup.delete_unused(db_session, store)
    assert key not in store.stored()


def test_one_error_ends_the_run_which_uses_short_timeouts(db_session, project, store) -> None:  # noqa: F811
    """It holds a lock at each call to the storage."""
    for digit in "123":
        _stored(store, _import(db_session, store, project, digit, state=IMPORT_FAILED), digit * 64)
    db_session.commit()
    quick = Store(db_session)
    quick._objects, quick.broken = store._objects, "images/"
    store.quick, store.broken = lambda: quick, "images/"

    assert image_cleanup.delete_unused(db_session, store).error is not None
    assert (quick.failures, store.failures) == (1, 0)


def test_an_ended_sif_that_never_goes_does_not_keep_the_folders_waiting(db_session, project, store) -> None:  # noqa: F811
    stuck = _import(db_session, store, project, "1")
    store.delete_quietly(stuck.sif_key)
    stuck.state, stuck.sif_key = IMPORT_FAILED, "images/elsewhere/1.sif"
    store.put(stuck.sif_key, content_type="", size_bytes=1)
    _stored(store, _import(db_session, store, project, "2", state=IMPORT_FAILED), "2" * 64)
    _copy(db_session, store, project, "a", layers="1", state=IMPORT_FAILED)
    db_session.commit()
    store.broken = stuck.sif_key

    gone = image_cleanup.delete_unused(db_session, store)

    assert gone.error is not None and gone.objects == 3
    assert store.stored() == [stuck.sif_key]


def test_a_store_that_is_down_is_asked_once_in_each_pass(db_session, project, store) -> None:  # noqa: F811
    for digit in "123":
        _import(db_session, store, project, digit).state = IMPORT_FAILED
    db_session.commit()
    asked = []

    def down(*args):
        asked.append(args)
        raise StorageUnavailableError("no answer")

    store.head = store.list_prefix = store.list_multipart_uploads = store.delete = down
    assert image_cleanup.delete_unused(db_session, store).error is not None
    assert len(asked) == 2


def test_a_stop_after_the_jobs_are_cancelled_leaves_the_rest_to_the_next_run(
    db_session,
    member,
    project,  # noqa: F811
    store,
    monkeypatch,
) -> None:
    row = _import(db_session, store, project)
    job = _job(db_session, project, member)
    job.state, job.image_import_id = ComputeJobState.QUEUED, row.id
    _finish(db_session, project)

    def stops(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(image_cleanup, "release", stops)
        compute_watch.delete_due_files(db_session, store, store, now=NOW)
    db_session.rollback()
    assert (job.state, row.state, store.stored()) == (ComputeJobState.CANCELLED, IMPORT_READY, [row.sif_key])

    assert compute_watch.delete_due_files(db_session, store, store, now=NOW) == [project.id]
    assert store.stored() == [] and project.files_deleted_at == NOW


def test_a_file_that_becomes_an_imports_own_during_the_run_stays(db_session, project, store) -> None:  # noqa: F811
    """The list is older than the lock: meanwhile a try can end with the very file that a failed one had stored."""
    row = _import(db_session, store, project, state=IMPORT_FAILED)
    key = _stored(store, row, "1" * 64)
    db_session.commit()
    list_uploads = store.list_multipart_uploads

    def then_it_is_ready(prefix: str):
        db_session.execute(sa.update(ImageImport).values(state=IMPORT_READY, sif_key=key))
        db_session.commit()
        return list_uploads(prefix)

    store.list_multipart_uploads = then_it_is_ready
    assert image_cleanup.delete_unused(db_session, store).objects == 0
    assert store.stored() == [key]


def test_a_leftover_that_never_goes_does_not_keep_the_others_for_ever(db_session, project, store) -> None:  # noqa: F811
    keys = [
        _stored(store, _import(db_session, store, project, digit, state=IMPORT_FAILED), digit * 64) for digit in "123"
    ]
    db_session.commit()
    store.broken = keys[1]
    # An error ends the run, but each run takes them in another order.
    assert all(image_cleanup.delete_unused(db_session, store).error for _ in range(60))
    assert store.stored() == [keys[1]]
    store.broken = ""
    assert image_cleanup.delete_unused(db_session, store).error is None
    assert store.stored() == []


# -- Storage use ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("own_bucket", [False, True])
def test_job_images_count_as_the_projects_and_apart(db_session, project, store, own_bucket) -> None:  # noqa: F811
    images = Store(db_session) if own_bucket else store
    _import(db_session, images, project)
    _copy(db_session, images, project, "a", layers="1")
    _output(store, project)
    store.put(image_import.PRIVACY_CHECK_KEY, content_type="", size_bytes=3)

    images.put("images/" + "0" * 32 + "/blobs/1", content_type="", size_bytes=4)  # no project's

    compute_watch.record_storage(db_session, store, None, images if own_bucket else None, now=NOW)

    assert compute_watch.storage_by_project(db_session) == {project.id: 6 * GB + 10}
    assert compute_watch.job_images_by_project(db_session) == {project.id: 6 * GB}
    assert db_session.get(StorageUsage, compute_watch.SCOPE_COMPUTE_OTHER).bytes == 7
