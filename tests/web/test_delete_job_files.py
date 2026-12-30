"""Deleting a finished job's stored files: the rules (`compute_files.delete_files`), the job page and the API."""

from __future__ import annotations

import html
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import AuditEvent, ComputeJobState
from krater.services import compute_files, compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.storage.fake import FakeObjectStore
from krater.weave import StubWeaveClient
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import _as, actor_for

pytestmark = pytest.mark.usefixtures("compute_on")

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.compute.get_compute_store", lambda: fake)
    monkeypatch.setattr("krater.web.routers.api.get_compute_store", lambda: fake)
    return fake


def _submit(db_session, project, login_as, name: str = "train"):
    spec = JobSpec(
        name=name,
        image="alpine:3.20",
        command="true",
        gpu_names=("RTX 3060",),
        target_microusd=70_000,
        max_microusd=100_000,
    )
    return compute_jobs.submit_job(
        db_session,
        actor_for(login_as(MEMBER_SUB)),
        project=project,
        spec=spec,
        cap_cents=500,
        now=NOW,
        weave_client=StubWeaveClient(),
    )


def _put(store, job, area, name, content: bytes) -> None:
    key = f"projects/{job.project_id}/jobs/{job.id}/{area}/{name}"
    store.put(key, content_type="", size_bytes=len(content), content=content)


@pytest.fixture
def done(db_session, project, login_as, store):
    """A finished job with an output, two checkpoints and a log."""
    job = _submit(db_session, project, login_as)
    job.state = ComputeJobState.SUCCEEDED
    _put(store, job, "outputs", "model.bin", b"mmmm")
    _put(store, job, "checkpoints", "step-1.pt", b"c1")
    _put(store, job, "checkpoints", "step-2.pt", b"c2")
    _put(store, job, "logs", "attempt-1.log", b"hello\n")
    db_session.flush()
    return job


def _left(store, job) -> set[tuple[str, str]]:
    """What the job still has in storage, as (area, name)."""
    base = f"projects/{job.project_id}/jobs/{job.id}/"
    return {tuple(item.key[len(base) :].split("/", 1)) for item in store.list_prefix(base)}


# -- The rules -------------------------------------------------------------------------------------------------------


def test_the_team_deletes_all_of_a_finished_jobs_files_and_it_is_audited(db_session, project, login_as, store, done):
    other = _submit(db_session, project, login_as, "other")
    _put(store, other, "outputs", "keep.txt", b"k")
    member = actor_for(login_as(MEMBER_SUB))

    gone = compute_files.delete_files(db_session, store, member, job=done, now=NOW)

    assert gone == compute_files.Deleted(files=4, bytes=4 + 2 + 2 + 6)
    assert store.list_prefix(f"projects/{project.id}/jobs/{done.id}/") == []
    assert [item.key.rsplit("/", 1)[1] for item in store.list_prefix(f"projects/{project.id}/jobs/{other.id}/")] == [
        "keep.txt"
    ]
    event = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
    ).one()
    assert event.project_id == project.id
    assert event.payload["job_id"] == str(done.id) and event.payload["areas"] == ["outputs", "checkpoints", "logs"]
    assert event.payload["objects"] == 4 and event.payload["bytes"] == 14


def test_only_the_kinds_asked_for_go(db_session, project, login_as, store, done):
    gone = compute_files.delete_files(
        db_session, store, actor_for(login_as(MEMBER_SUB)), job=done, areas=["checkpoints"], now=NOW
    )

    assert gone.files == 2
    assert _left(store, done) == {("outputs", "model.bin"), ("logs", "attempt-1.log")}


def test_an_unknown_kind_is_refused(db_session, login_as, store, done):
    with pytest.raises(ValidationFailed) as caught:
        compute_files.delete_files(
            db_session, store, actor_for(login_as(MEMBER_SUB)), job=done, areas=["workspace"], now=NOW
        )

    assert "areas" in caught.value.errors
    assert len(_left(store, done)) == 4


@pytest.mark.parametrize("state", [ComputeJobState.QUEUED, ComputeJobState.RUNNING, ComputeJobState.STOPPED])
def test_a_job_that_hasnt_finished_keeps_its_files(db_session, login_as, store, done, state):
    done.state = state
    db_session.flush()

    with pytest.raises(InvalidState, match="hasn't finished"):
        compute_files.delete_files(db_session, store, actor_for(login_as(MEMBER_SUB)), job=done, now=NOW)

    assert len(_left(store, done)) == 4


def test_a_job_still_to_run_that_reads_them_blocks_only_those_kinds(db_session, project, login_as, store, done):
    later = _submit(db_session, project, login_as, "eval")  # queued
    later.input_names = [f"job:{done.id}/outputs/model.bin"]
    db_session.flush()
    member = actor_for(login_as(MEMBER_SUB))

    with pytest.raises(InvalidState, match="eval"):
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    assert compute_files.in_use(db_session, done)["outputs"] == [later]
    gone = compute_files.delete_files(db_session, store, member, job=done, areas=["checkpoints", "logs"], now=NOW)

    assert gone.files == 3
    assert _left(store, done) == {("outputs", "model.bin")}


def test_a_job_that_starts_from_its_checkpoints_blocks_them_until_it_ends(db_session, project, login_as, store, done):
    later = _submit(db_session, project, login_as, "more")
    later.checkpoint_sources = [str(done.id)]
    db_session.flush()
    member = actor_for(login_as(MEMBER_SUB))

    with pytest.raises(InvalidState, match="more"):
        compute_files.delete_files(db_session, store, member, job=done, areas=["checkpoints"], now=NOW)
    later.state = ComputeJobState.SUCCEEDED
    db_session.flush()

    assert compute_files.started_from(db_session, done) == [later]
    assert compute_files.delete_files(db_session, store, member, job=done, areas=["checkpoints"], now=NOW).files == 2


def test_nothing_is_deleted_once_the_project_has_finished(db_session, project, login_as, store, done):
    project.finished_at = NOW
    db_session.flush()
    member = actor_for(login_as(MEMBER_SUB))

    assert not compute_files.can_delete(member, project)
    with pytest.raises(InvalidState, match="project has finished"):
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    assert len(_left(store, done)) == 4


def test_reviewers_and_outsiders_cant_delete_and_admins_can(db_session, login_as, store, done):
    for sub in (REVIEWER_SUB, OTHER_MEMBER_SUB):
        with pytest.raises(NotAllowed):
            compute_files.delete_files(db_session, store, actor_for(login_as(sub)), job=done, now=NOW)
    assert len(_left(store, done)) == 4

    gone = compute_files.delete_files(db_session, store, actor_for(login_as(ADMIN_SUB)), job=done, now=NOW)

    assert gone.files == 4


# -- The job page ----------------------------------------------------------------------------------------------------


def test_the_job_page_deletes_the_files_ticked(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    db_session.commit()
    page = client.get(f"/projects/{project.id}/compute/{done.id}")
    assert 'id="delete-files"' in page.text and f"/compute/{done.id}/files/delete" in page.text
    url = f"/projects/{project.id}/compute/{done.id}/files/delete"
    token = get_csrf_token(page.text)

    unconfirmed = client.post(url, data={"csrf_token": token, "areas": ["logs"]}, follow_redirects=False)
    none_chosen = client.post(url, data={"csrf_token": token, "confirm": "on"}, follow_redirects=False)
    assert unconfirmed.status_code == none_chosen.status_code == 303
    assert len(_left(store, done)) == 4

    deleted = client.post(url, data={"csrf_token": token, "areas": ["checkpoints", "logs"], "confirm": "on"})

    assert deleted.status_code == 200
    assert "Deleted 3 stored files" in deleted.text
    assert _left(store, done) == {("outputs", "model.bin")}


def test_deleting_from_the_page_needs_the_csrf_token(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    db_session.commit()

    response = client.post(
        f"/projects/{project.id}/compute/{done.id}/files/delete", data={"areas": ["logs"], "confirm": "on"}
    )

    assert response.status_code == 403
    assert len(_left(store, done)) == 4


def test_the_page_says_why_a_running_jobs_files_stay(client: TestClient, db_session, project, login_as, store, done):
    done.state = ComputeJobState.RUNNING
    login_as(MEMBER_SUB)
    db_session.commit()

    page = client.get(f"/projects/{project.id}/compute/{done.id}")

    assert "Delete its files" in page.text and "hasn't finished" in html.unescape(page.text)
    assert f"/compute/{done.id}/files/delete" not in page.text


def test_the_page_greys_out_a_kind_that_a_queued_job_reads(
    client: TestClient, db_session, project, login_as, store, done
):
    later = _submit(db_session, project, login_as, "eval")
    later.input_names = [f"job:{done.id}/outputs/"]
    login_as(MEMBER_SUB)
    db_session.commit()

    page = client.get(f"/projects/{project.id}/compute/{done.id}")

    assert 'value="outputs" disabled' in page.text and 'value="checkpoints" checked' in page.text
    assert "which hasn't finished" in html.unescape(page.text)


def test_reviewers_see_no_delete_card(client: TestClient, db_session, project, login_as, store, done):
    login_as(REVIEWER_SUB)
    db_session.commit()

    page = client.get(f"/projects/{project.id}/compute/{done.id}")

    assert 'id="delete-files"' not in page.text


# -- The API (`krater delete-files`) ---------------------------------------------------------------------------------


def test_the_api_deletes_some_kinds_or_all(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    db_session.commit()

    some = client.delete(f"/api/v1/jobs/{done.id}/files?area=logs", headers=_as(MEMBER_SUB))
    rest = client.delete(f"/api/v1/jobs/{done.id}/files", headers=_as(MEMBER_SUB))

    assert some.status_code == 200, some.text
    assert some.json() == {"deleted": 1, "bytes": 6, "areas": ["logs"]}
    assert rest.json() == {"deleted": 3, "bytes": 8, "areas": ["outputs", "checkpoints", "logs"]}
    assert _left(store, done) == set()


def test_the_api_refuses_what_it_must(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    login_as(REVIEWER_SUB)
    db_session.commit()
    base = f"/api/v1/jobs/{done.id}/files"

    reviewer = client.delete(base, headers=_as(REVIEWER_SUB))
    unknown = client.delete(f"{base}?area=workspace", headers=_as(MEMBER_SUB))
    done.state = ComputeJobState.RUNNING
    db_session.commit()
    running = client.delete(base, headers=_as(MEMBER_SUB))

    assert reviewer.status_code == 403
    assert unknown.status_code == 422 and "areas" in unknown.json()["fields"]
    assert running.status_code == 409 and "hasn't finished" in running.json()["error"]
    assert len(_left(store, done)) == 4
