"""Image imports for admins (`krater.services.image_imports`): the list, and trying a failed one again."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa

from krater.compute import image_import
from krater.config import Settings, get_settings
from krater.models import AuditEvent, ComputeJobState, ImageImport, ProjectStatus
from krater.models.image_import import FILES_DELETED, IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import FakeRegistry, ImageDetails
from krater.services import image_imports
from krater.services.errors import InvalidState, NotAllowed, NotFound
from krater.storage.fake import FakeObjectStore
from tests.factories import approved_project
from tests.services.test_compute_watch import _job

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def imports_on(monkeypatch):
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)


@pytest.fixture
def project(db_session, member, reviewer, weave):
    return approved_project(db_session, weave, reviewer, member, title="Rover")


def _import(db_session, project, state, *, at=NOW, digit="d", **fields) -> ImageImport:
    row = ImageImport(
        project_id=project.id,
        source_digest=f"sha256:{digit * 64}",
        source_image="ghcr.io/alice/train:v3",
        state=state,
        needs_sif=True,
        created_at=at,
        **fields,
    )
    db_session.add(row)
    db_session.flush()
    return row


def _failed(db_session, project, **fields) -> ImageImport:
    return _import(db_session, project, IMPORT_FAILED, attempts=5, error="nope", finished_at=NOW, **fields)


def _retries(db_session) -> list[AuditEvent]:
    return db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == image_imports.AUDIT_RETRIED)).all()


def test_failed_imports_come_first_then_the_newest(db_session, admin, project) -> None:
    ready = _import(db_session, project, IMPORT_READY, digit="1", at=NOW + timedelta(hours=3))
    old = _failed(db_session, project, digit="2")
    pending = _import(db_session, project, IMPORT_PENDING, digit="3", at=NOW + timedelta(hours=2))
    new = _failed(db_session, project, digit="4", at=NOW + timedelta(hours=1))

    listed = image_imports.list_imports(db_session, admin)

    assert [item.row for item in listed] == [new, old, pending, ready]
    assert [item.refusal is None for item in listed] == [True, True, False, False]
    assert [item.row for item in image_imports.list_imports(db_session, admin, state=IMPORT_READY)] == [ready]
    assert [item.row for item in image_imports.list_imports(db_session, admin, limit=1)] == [new]
    assert image_imports.counts(db_session, admin) == {"failed": 2, "pending": 1, "ready": 1, "deleted": 0}


def test_a_deleted_sif_is_not_a_failure(db_session, admin, project) -> None:
    deleted = _import(db_session, project, IMPORT_FAILED, digit="1", error=FILES_DELETED, at=NOW + timedelta(hours=1))
    ready = _import(db_session, project, IMPORT_READY, digit="2")
    failed = _failed(db_session, project, digit="3")

    listed = image_imports.list_imports(db_session, admin)

    assert [(item.row, item.state) for item in listed] == [(failed, "failed"), (ready, "ready"), (deleted, "deleted")]
    assert [item.row for item in image_imports.list_imports(db_session, admin, state="failed")] == [failed]
    assert [item.row for item in image_imports.list_imports(db_session, admin, state="deleted")] == [deleted]
    assert image_imports.counts(db_session, admin) == {"failed": 1, "pending": 0, "ready": 1, "deleted": 1}


def test_an_import_names_the_queued_jobs_that_wait_for_it(db_session, admin, member, project) -> None:
    pending = _import(db_session, project, IMPORT_PENDING, digit="1")
    ready = _import(db_session, project, IMPORT_READY, digit="2")
    waits, cancelled, can_start = (_job(db_session, project, member) for _ in range(3))
    waits.state = can_start.state = ComputeJobState.QUEUED
    cancelled.state = ComputeJobState.CANCELLED
    waits.image_import_id = cancelled.image_import_id = pending.id
    can_start.image_import_id = ready.id
    db_session.flush()

    waiting = {item.row.id: item.waiting for item in image_imports.list_imports(db_session, admin)}

    assert waiting == {pending.id: [waits], ready.id: []}


def test_a_retry_gives_the_import_all_its_tries_once(db_session, admin, project) -> None:
    row = _failed(db_session, project)
    other = _failed(db_session, project, digit="e")

    image_imports.retry(db_session, admin, row.id, now=NOW)
    db_session.commit()
    with pytest.raises(InvalidState, match="already being tried again"):  # the second click
        image_imports.retry(db_session, admin, row.id, now=NOW)
    db_session.commit()

    assert (row.state, row.attempts, row.error, row.finished_at, row.next_try_at) == (
        IMPORT_PENDING,
        0,
        None,
        None,
        None,
    )
    assert other.state == IMPORT_FAILED
    (event,) = _retries(db_session)
    assert (event.actor_id, event.project_id) == (admin.user.id, project.id)
    assert event.payload == {"import_id": str(row.id), "digest": row.source_digest, "tries": 5}


def _run(db_session, builder, *, now=NOW) -> ImageImport | None:
    registry = FakeRegistry()
    registry.add(
        "ghcr.io/alice/train:v3",
        ImageDetails(
            digest=f"sha256:{'d' * 64}",
            platform_digest=None,
            platform="linux/amd64",
            created=None,
            size_bytes=0,
            layers=0,
        ),
    )
    settings = Settings(compute_store_capacity_gb=100)
    return image_import.run_next(db_session, builder, FakeObjectStore(), registry, settings, clock=lambda: now)


def test_the_worker_tries_it_again_though_no_job_waits(db_session, admin, project) -> None:
    row = _failed(db_session, project)
    image_imports.retry(db_session, admin, row.id, now=NOW)
    db_session.commit()

    assert _run(db_session, image_import.FakeBuilder(fail="not yet")) is row
    assert (row.state, row.attempts) == (IMPORT_PENDING, 1)
    assert _run(db_session, image_import.FakeBuilder(), now=NOW + timedelta(hours=1)) is row
    assert (row.state, row.retried_at) == (IMPORT_READY, None)

    # The retry is over: when the file is lost, it's made again only for a job.
    image_import.rebuild_lost(db_session, row, now=NOW)
    db_session.commit()
    assert _run(db_session, image_import.FakeBuilder(), now=NOW + timedelta(hours=2)) is None


def test_a_retry_that_fails_again_is_over(db_session, admin, project) -> None:
    row = _failed(db_session, project)
    image_imports.retry(db_session, admin, row.id, now=NOW)
    db_session.commit()

    for tries in range(1, image_import.MAX_ATTEMPTS + 1):
        assert _run(db_session, image_import.FakeBuilder(fail="no"), now=NOW + timedelta(days=tries)) is row

    assert (row.state, row.attempts, row.retried_at) == (IMPORT_FAILED, image_import.MAX_ATTEMPTS, None)


@pytest.mark.parametrize("state", [IMPORT_PENDING, IMPORT_READY])
def test_only_a_failed_import_can_be_tried_again(db_session, admin, project, state) -> None:
    row = _import(db_session, project, state, attempts=1)
    with pytest.raises(InvalidState):
        image_imports.retry(db_session, admin, row.id, now=NOW)
    assert (row.state, row.attempts, _retries(db_session)) == (state, 1, [])


@pytest.mark.parametrize("status", [ProjectStatus.COMPLETED, ProjectStatus.WITHDRAWN])
def test_a_finished_projects_import_is_not_tried_again(db_session, admin, project, status) -> None:
    row = _failed(db_session, project)
    project.status = status
    db_session.flush()

    assert "can't run jobs" in image_imports.list_imports(db_session, admin)[0].refusal
    with pytest.raises(InvalidState, match="can't run jobs"):
        image_imports.retry(db_session, admin, row.id, now=NOW)
    assert row.state == IMPORT_FAILED


def test_with_imports_off_nothing_is_tried_again(db_session, admin, project, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", False)
    row = _failed(db_session, project)
    with pytest.raises(InvalidState, match="turned off"):
        image_imports.retry(db_session, admin, row.id, now=NOW)
    assert row.state == IMPORT_FAILED


def test_imports_are_for_admins(db_session, admin, member, reviewer, project) -> None:
    row = _failed(db_session, project)
    for actor in (member, reviewer):
        with pytest.raises(NotAllowed):
            image_imports.list_imports(db_session, actor)
        with pytest.raises(NotAllowed):
            image_imports.counts(db_session, actor)
        with pytest.raises(NotAllowed):
            image_imports.retry(db_session, actor, row.id, now=NOW)
    assert row.state == IMPORT_FAILED
    with pytest.raises(NotFound):
        image_imports.retry(db_session, admin, uuid.uuid4(), now=NOW)
