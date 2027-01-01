"""Deleting a finished job's stored files: the rules (`compute_files.delete_files`), the job page and the API."""

from __future__ import annotations

import html
import re
import time
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import (
    AuditEvent,
    ComputeCluster,
    ComputeClusterState,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
)
from krater.services import compute_files, compute_jobs
from krater.services.compute_jobs import JobSpec
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.storage.fake import FakeObjectStore
from krater.weave import StubWeaveClient
from krater.web.routers import compute as compute_router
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
    with pytest.raises(InvalidState) as kept:
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    project.files_delete_on = datetime(2027, 1, 29, tzinfo=UTC)
    db_session.flush()
    with pytest.raises(InvalidState) as dated:
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)

    assert kept.value.message == "The project has finished, so its files stay as they are."
    assert dated.value.message.endswith("until Krater deletes them on January 29, 2027.")
    assert len(_left(store, done)) == 4


def test_reviewers_and_outsiders_cant_delete_and_admins_can(db_session, login_as, store, done):
    for sub in (REVIEWER_SUB, OTHER_MEMBER_SUB):
        with pytest.raises(NotAllowed):
            compute_files.delete_files(db_session, store, actor_for(login_as(sub)), job=done, now=NOW)
    assert len(_left(store, done)) == 4

    gone = compute_files.delete_files(db_session, store, actor_for(login_as(ADMIN_SUB)), job=done, now=NOW)

    assert gone.files == 4


def test_a_finished_job_whose_machine_isnt_given_back_yet_keeps_its_files(db_session, login_as, store, done):
    machine = ComputeInstance(
        job_id=done.id,
        attempt=1,
        label="krater-job-x-1",
        provider_instance_id=123,
        state=ComputeInstanceState.RUNNING,  # its last upload may be on the way
        provider_offer_id="1",
        gpu_name="RTX 3060",
        interruptible=True,
        gpu_microusd=55_000,
        disk_microusd=8_767,
        runner_starts=1,
    )
    db_session.add(machine)
    db_session.flush()
    db_session.refresh(done)
    member = actor_for(login_as(MEMBER_SUB))

    with pytest.raises(InvalidState, match="given back"):
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    machine.state = ComputeInstanceState.DESTROYED
    db_session.flush()

    assert compute_files.delete_files(db_session, store, member, job=done, now=NOW).files == 4


def _cluster_of(db_session, project, login_as, jobs, state: ComputeClusterState) -> ComputeCluster:
    cluster = ComputeCluster(
        project_id=project.id,
        submitter_id=login_as(MEMBER_SUB).id,
        provider="partner",
        name=jobs[0].name,
        machines=len(jobs),
        state=state,
    )
    db_session.add(cluster)
    db_session.flush()
    for number, job in enumerate(jobs, start=1):
        job.cluster_id, job.cluster_number = cluster.id, number
    db_session.flush()
    for job in jobs:
        db_session.refresh(job)
    db_session.refresh(cluster)
    return cluster


def test_a_machine_of_a_cluster_keeps_its_files_until_the_whole_job_is_over(db_session, project, login_as, store, done):
    sibling = _submit(db_session, project, login_as, "train")
    sibling.state = ComputeJobState.RUNNING
    cluster = _cluster_of(db_session, project, login_as, [done, sibling], ComputeClusterState.RUNNING)
    member = actor_for(login_as(MEMBER_SUB))

    with pytest.raises(InvalidState, match="other machines"):
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    cluster.state = ComputeClusterState.SUCCEEDED  # over, but machine 2 still stores its results
    db_session.flush()
    assert cluster.saving
    with pytest.raises(InvalidState, match="hasn't finished"):
        compute_files.delete_files(db_session, store, member, job=done, now=NOW)
    sibling.state = ComputeJobState.SUCCEEDED
    db_session.flush()

    assert compute_files.delete_files(db_session, store, member, job=done, now=NOW).files == 4


def test_a_queued_cluster_that_reads_them_is_named_once(db_session, project, login_as, store, done):
    machines = [_submit(db_session, project, login_as, "eval") for _ in range(3)]
    for machine in machines:
        machine.input_names = [f"job:{done.id}/outputs/"]
    cluster = _cluster_of(db_session, project, login_as, machines, ComputeClusterState.QUEUED)

    assert [job.cluster_id for job in compute_files.in_use(db_session, done)["outputs"]] == [cluster.id]
    with pytest.raises(InvalidState) as caught:
        compute_files.delete_files(db_session, store, actor_for(login_as(MEMBER_SUB)), job=done, now=NOW)
    assert caught.value.message.count("eval") == 1


def test_the_audit_log_says_what_was_deleted(db_session, login_as, store, done):
    member = actor_for(login_as(MEMBER_SUB))
    assert compute_files.deletion(db_session, done) is None

    compute_files.delete_files(db_session, store, member, job=done, areas=["logs"], now=NOW)
    compute_files.delete_files(db_session, store, member, job=done, areas=["outputs"], now=NOW)

    assert compute_files.deletion(db_session, done).whole == ("outputs", "logs")


def test_files_and_folders_can_be_picked_one_by_one(db_session, project, login_as, store, done):
    _put(store, done, "checkpoints", "step-3/model.pt", b"333")
    _put(store, done, "checkpoints", "step-3/optim.pt", b"33")
    member = actor_for(login_as(MEMBER_SUB))

    gone = compute_files.delete_files(
        db_session, store, member, job=done, paths=["checkpoints/step-3/", "outputs/model.bin"], now=NOW
    )

    assert gone == compute_files.Deleted(files=3, bytes=3 + 2 + 4)
    assert _left(store, done) == {("checkpoints", "step-1.pt"), ("checkpoints", "step-2.pt"), ("logs", "attempt-1.log")}
    event = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
    ).one()
    assert event.payload["areas"] == ["outputs", "checkpoints"] and event.payload["whole_areas"] == ["outputs"]
    assert event.payload["paths"] == ["outputs/model.bin", "checkpoints/step-3/model.pt", "checkpoints/step-3/optim.pt"]
    shown = compute_files.deletion(db_session, done)
    assert shown.whole == ("outputs",) and shown.some


@pytest.mark.parametrize(
    "paths",
    [["outputs/nope.bin"], ["checkpoints/step-9/"], ["../other/outputs/x"], ["outputs"], []],
)
def test_a_path_that_names_nothing_deletes_nothing(db_session, login_as, store, done, paths):
    with pytest.raises(ValidationFailed) as caught:
        compute_files.delete_files(db_session, store, actor_for(login_as(MEMBER_SUB)), job=done, paths=paths, now=NOW)

    assert "paths" in caught.value.errors
    assert len(_left(store, done)) == 4


def test_only_the_files_a_queued_job_reads_are_kept_from_a_delete(db_session, project, login_as, store, done):
    later = _submit(db_session, project, login_as, "eval")
    later.input_names = [f"job:{done.id}/checkpoints/step-2.pt"]
    db_session.flush()
    member = actor_for(login_as(MEMBER_SUB))

    with pytest.raises(InvalidState, match="checkpoints/step-2.pt"):
        compute_files.delete_files(db_session, store, member, job=done, paths=["checkpoints/"], now=NOW)
    files = compute_files.list_files(store, member, job=done)
    assert list(compute_files.readers(db_session, done, files)) == [("checkpoints", "step-2.pt")]
    gone = compute_files.delete_files(db_session, store, member, job=done, paths=["checkpoints/step-1.pt"], now=NOW)

    assert gone.files == 1
    assert ("checkpoints", "step-2.pt") in _left(store, done)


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
    assert "Its checkpoints, logs were deleted\n" in deleted.text
    assert "Its logs were deleted from Krater" in deleted.text  # the Output card, not "the command printed nothing"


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


def test_the_api_deletes_files_kinds_or_all(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    db_session.commit()
    url = f"/api/v1/jobs/{done.id}/files/delete"

    one = client.post(url, json={"paths": ["checkpoints/step-1.pt"]}, headers=_as(MEMBER_SUB))
    kind = client.post(url, json={"areas": ["logs"]}, headers=_as(MEMBER_SUB))
    rest = client.post(url, json={"areas": ["outputs", "checkpoints", "logs"]}, headers=_as(MEMBER_SUB))

    assert one.status_code == 200, one.text
    assert one.json() == {"deleted": 1, "bytes": 2}
    assert kind.json() == {"deleted": 1, "bytes": 6}
    assert rest.json() == {"deleted": 2, "bytes": 6}
    assert _left(store, done) == set()


def test_the_api_refuses_what_it_must(client: TestClient, db_session, project, login_as, store, done):
    login_as(MEMBER_SUB)
    login_as(REVIEWER_SUB)
    db_session.commit()
    url = f"/api/v1/jobs/{done.id}/files/delete"

    reviewer = client.post(url, json={"areas": ["outputs"]}, headers=_as(REVIEWER_SUB))
    unknown = client.post(url, json={"areas": ["workspace"]}, headers=_as(MEMBER_SUB))
    nothing_there = client.post(url, json={"paths": ["outputs/nope.bin"]}, headers=_as(MEMBER_SUB))
    not_a_list = client.post(url, json={"paths": "outputs/model.bin"}, headers=_as(MEMBER_SUB))
    done.state = ComputeJobState.RUNNING
    db_session.commit()
    running = client.post(url, json={"areas": ["outputs"]}, headers=_as(MEMBER_SUB))

    assert reviewer.status_code == 403
    assert unknown.status_code == 422 and "areas" in unknown.json()["fields"]
    assert nothing_there.status_code == 422 and "outputs/nope.bin" in nothing_there.json()["fields"]["paths"]
    assert not_a_list.status_code == 422 and "paths" in not_a_list.json()["fields"]
    assert running.status_code == 409 and "hasn't finished" in running.json()["error"]
    assert len(_left(store, done)) == 4


# -- The files page --------------------------------------------------------------------------------------------------


def test_the_files_page_opens_folders_and_deletes_what_is_ticked(
    client: TestClient, db_session, project, login_as, store, done
):
    _put(store, done, "checkpoints", "step-3/model.pt", b"333")
    login_as(MEMBER_SUB)
    db_session.commit()
    base = f"/projects/{project.id}/compute/{done.id}/files"

    top = client.get(base)
    folder = client.get(f"{base}?path=checkpoints")
    deleted = client.post(
        f"{base}/delete",
        data={
            "csrf_token": get_csrf_token(folder.text),
            "folder": "checkpoints",
            "paths": ["checkpoints/step-1.pt", "checkpoints/step-3/"],
            "confirm": "on",
        },
        follow_redirects=False,
    )

    assert top.status_code == 200
    assert [value for value in ('value="outputs/"', 'value="checkpoints/"', 'value="logs/"') if value in top.text] == [
        'value="outputs/"',
        'value="checkpoints/"',
        'value="logs/"',
    ]
    assert 'value="checkpoints/step-3/"' in folder.text and 'value="checkpoints/step-2.pt"' in folder.text
    assert "?path=checkpoints/step-3" in folder.text  # a folder opens
    assert f"/compute/{done.id}/files/checkpoints/step-2.pt" in folder.text  # a file downloads
    assert deleted.status_code == 303 and deleted.headers["location"] == f"{base}?path=checkpoints"
    assert _left(store, done) == {("outputs", "model.bin"), ("checkpoints", "step-2.pt"), ("logs", "attempt-1.log")}
    after = client.get(deleted.headers["location"])
    assert "Deleted 2 stored files" in after.text and "Some of its files were deleted" in after.text


def test_the_files_page_greys_out_what_a_queued_job_reads(
    client: TestClient, db_session, project, login_as, store, done
):
    later = _submit(db_session, project, login_as, "eval")
    later.input_names = [f"job:{done.id}/checkpoints/step-2.pt"]
    login_as(MEMBER_SUB)
    db_session.commit()
    base = f"/projects/{project.id}/compute/{done.id}/files"

    top = html.unescape(client.get(base).text)
    folder = html.unescape(client.get(f"{base}?path=checkpoints").text)

    assert "disabled" in _box(top, "checkpoints/") and "Some of it is read by" in top
    assert "disabled" not in _box(top, "outputs/")
    assert "disabled" in _box(folder, "checkpoints/step-2.pt") and "It is read by" in folder
    assert "disabled" not in _box(folder, "checkpoints/step-1.pt")


def _box(page: str, path: str) -> str:
    """The tick box's tag of `path` on a files page."""
    return re.search(rf'<input type="checkbox" name="paths" value="{re.escape(path)}"[^>]*>', page)[0]


def test_the_files_page_has_no_boxes_for_a_running_job_or_a_reviewer(
    client: TestClient, db_session, project, login_as, store, done
):
    done.state = ComputeJobState.RUNNING
    login_as(MEMBER_SUB)
    db_session.commit()
    base = f"/projects/{project.id}/compute/{done.id}/files"

    running = html.unescape(client.get(base).text)
    login_as(REVIEWER_SUB)
    reviewer = client.get(base)

    assert "hasn't finished" in running and 'name="paths"' not in running
    assert 'value="outputs/"' not in running and "outputs/</a>" in running
    assert reviewer.status_code == 403


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"areas": []},
        {"paths": []},
        {"path": ["outputs/model.bin"]},  # a typo
        {"paths": ["outputs/model.bin"], "areas": ["logs"]},
        {"areas": ["logs"], "force": True},
        ["outputs/model.bin"],
        "outputs",
    ],
)
def test_the_api_deletes_nothing_for_a_body_that_names_nothing(
    client: TestClient, db_session, project, login_as, store, done, body
):
    login_as(MEMBER_SUB)
    db_session.commit()

    answer = client.post(f"/api/v1/jobs/{done.id}/files/delete", json=body, headers=_as(MEMBER_SUB))
    garbled = client.post(
        f"/api/v1/jobs/{done.id}/files/delete",
        content=b"{not json",
        headers={**_as(MEMBER_SUB), "content-type": "application/json"},
    )

    assert answer.status_code == 422, answer.text
    assert garbled.status_code == 422
    assert len(_left(store, done)) == 4


def test_a_delete_of_nothing_stored_puts_nothing_on_the_record(db_session, project, login_as, store, done):
    member = actor_for(login_as(MEMBER_SUB))
    compute_files.delete_files(db_session, store, member, job=done, areas=["logs"], now=NOW)
    first = db_session.scalars(
        sa.select(sa.func.count())
        .select_from(AuditEvent)
        .where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
    ).one()

    again = compute_files.delete_files(db_session, store, member, job=done, areas=["logs"], now=NOW)

    assert again == compute_files.Deleted(0, 0)
    assert (
        db_session.scalars(
            sa.select(sa.func.count())
            .select_from(AuditEvent)
            .where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
        ).one()
        == first
        == 1
    )


def test_the_files_page_warns_of_jobs_that_started_from_its_checkpoints(
    client: TestClient, db_session, project, login_as, store, done
):
    later = _submit(db_session, project, login_as, "more")
    later.checkpoint_sources = [str(done.id)]
    later.state = ComputeJobState.SUCCEEDED
    login_as(MEMBER_SUB)
    db_session.commit()
    base = f"/projects/{project.id}/compute/{done.id}/files"

    top = client.get(base).text
    checkpoints = client.get(f"{base}?path=checkpoints").text
    outputs = client.get(f"{base}?path=outputs").text

    assert "started from these checkpoints" in top and "started from these checkpoints" in checkpoints
    assert "started from these checkpoints" not in outputs


def test_the_stored_files_page_opens_each_job_and_kind_on_its_files_page(
    client: TestClient, db_session, project, login_as, store, done
):
    login_as(MEMBER_SUB)
    db_session.commit()

    page = client.get(f"/projects/{project.id}/files").text

    assert f'href="/projects/{project.id}/compute/{done.id}/files"' in page
    assert f'href="/projects/{project.id}/compute/{done.id}/files?path=checkpoints"' in page


def test_the_files_page_deletes_many_ticked_files_at_once(
    client: TestClient, db_session, project, login_as, store, done
):
    names = [f"step-{n}.pt" for n in range(3, 1 + compute_router.JOB_FILE_ROWS_SHOWN)]  # a full page, with the 2
    for name in names:
        _put(store, done, "checkpoints", name, b"c")
    login_as(MEMBER_SUB)
    db_session.commit()
    base = f"/projects/{project.id}/compute/{done.id}/files"
    page = client.get(f"{base}?path=checkpoints")

    deleted = client.post(
        f"{base}/delete",
        data={
            "csrf_token": get_csrf_token(page.text),
            "folder": "checkpoints",
            "paths": [f"checkpoints/{name}" for name in names],
            "confirm": "on",
        },
        follow_redirects=False,
    )

    assert deleted.status_code == 303
    assert _left(store, done) == {
        ("outputs", "model.bin"),
        ("checkpoints", "step-1.pt"),
        ("checkpoints", "step-2.pt"),
        ("logs", "attempt-1.log"),
    }


def test_picking_among_many_files_is_quick():
    files = [compute_files.JobFile("checkpoints", f"step-{n}/model.pt", 1, None) for n in range(10_000)]
    paths = [compute_files.path_of(f) for f in files[::2]] + [f"checkpoints/step-{n}/" for n in range(1, 10_000, 2)]

    started = time.perf_counter()
    chosen = compute_files.pick(files, paths)

    assert len(chosen) == 10_000
    assert time.perf_counter() - started < 1


# -- An admin's override -----------------------------------------------------------------------------------------------


def test_an_admin_with_a_reason_deletes_whatever_the_rules_say(db_session, project, login_as, store, done):
    later = _submit(db_session, project, login_as, "eval")
    later.input_names = [f"job:{done.id}/checkpoints/"]
    done.state = ComputeJobState.RUNNING
    project.finished_at = NOW
    db_session.flush()
    admin = actor_for(login_as(ADMIN_SUB))

    assert compute_files.can_delete(admin, project)
    with pytest.raises(InvalidState, match="As an admin you can delete them anyway"):
        compute_files.delete_files(db_session, store, admin, job=done, now=NOW)
    gone = compute_files.delete_files(db_session, store, admin, job=done, reason="  the team asked  ", now=NOW)

    assert gone.files == 4 and _left(store, done) == set()
    event = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
    ).one()
    assert event.reason == "the team asked"
    assert event.payload["overrode"] == ["project_finished", "not_finished", "read_by_jobs"]
    assert event.payload["read_by"] == [str(later.id)]


def test_an_admins_reason_isnt_needed_where_no_rule_keeps_the_files(db_session, login_as, store, done):
    admin = actor_for(login_as(ADMIN_SUB))

    gone = compute_files.delete_files(db_session, store, admin, job=done, areas=["logs"], now=NOW)

    event = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_files.AUDIT_JOB_FILES_DELETED)
    ).one()
    assert gone.files == 1 and event.reason is None and "overrode" not in event.payload


def test_only_an_admin_gives_a_reason(db_session, project, login_as, store, done):
    member = actor_for(login_as(MEMBER_SUB))
    admin = actor_for(login_as(ADMIN_SUB))

    with pytest.raises(NotAllowed):
        compute_files.delete_files(db_session, store, member, job=done, reason="please", now=NOW)
    with pytest.raises(ValidationFailed) as long:
        compute_files.delete_files(db_session, store, admin, job=done, reason="x" * 1001, now=NOW)

    assert "reason" in long.value.errors
    assert len(_left(store, done)) == 4
    assert compute_files.can_delete(member, project)  # the team still can, while the project goes on


def test_an_admin_deletes_a_finished_projects_files_from_both_pages(
    client: TestClient, db_session, project, login_as, store, done
):
    later = _submit(db_session, project, login_as, "eval")
    later.input_names = [f"job:{done.id}/checkpoints/step-2.pt"]
    project.finished_at = NOW
    login_as(ADMIN_SUB)
    db_session.commit()
    job_page = html.unescape(client.get(f"/projects/{project.id}/compute/{done.id}").text)
    base = f"/projects/{project.id}/compute/{done.id}/files"
    folder = client.get(f"{base}?path=checkpoints").text

    refused = client.post(
        f"{base}/delete",
        data={"csrf_token": get_csrf_token(folder), "areas": ["logs"], "confirm": "on"},
        follow_redirects=True,
    )
    deleted = client.post(
        f"{base}/delete",
        data={
            "csrf_token": get_csrf_token(folder),
            "folder": "checkpoints",
            "paths": ["checkpoints/step-2.pt"],
            "reason": "the team asked",
            "confirm": "on",
        },
        follow_redirects=False,
    )

    assert 'id="delete-files"' in job_page and 'name="reason"' in job_page
    assert "As an admin you can delete them anyway" in job_page
    assert 'name="reason"' in folder and "disabled" not in _box(html.unescape(folder), "checkpoints/step-2.pt")
    assert "As an admin you can delete them anyway" in html.unescape(refused.text)
    assert deleted.status_code == 303
    assert ("checkpoints", "step-2.pt") not in _left(store, done) and ("logs", "attempt-1.log") in _left(store, done)


def test_the_team_gets_no_override_on_the_pages(client: TestClient, db_session, project, login_as, store, done):
    project.finished_at = NOW
    login_as(MEMBER_SUB)
    db_session.commit()

    job_page = client.get(f"/projects/{project.id}/compute/{done.id}").text
    folder = client.get(f"/projects/{project.id}/compute/{done.id}/files?path=checkpoints").text

    assert 'id="delete-files"' not in job_page and 'name="reason"' not in job_page
    assert 'name="paths"' not in folder and 'name="reason"' not in folder


def test_the_api_takes_an_admins_reason(client: TestClient, db_session, project, login_as, store, done):
    project.finished_at = NOW
    login_as(MEMBER_SUB)
    login_as(ADMIN_SUB)
    db_session.commit()
    url = f"/api/v1/jobs/{done.id}/files/delete"

    member = client.post(url, json={"areas": ["logs"], "reason": "please"}, headers=_as(MEMBER_SUB))
    not_text = client.post(url, json={"areas": ["logs"], "reason": 5}, headers=_as(ADMIN_SUB))
    without = client.post(url, json={"areas": ["logs"]}, headers=_as(ADMIN_SUB))
    admin = client.post(url, json={"areas": ["logs"], "reason": "the team asked"}, headers=_as(ADMIN_SUB))

    assert member.status_code == 403
    assert not_text.status_code == 422 and "reason" in not_text.json()["fields"]
    assert without.status_code == 409 and "--reason" in without.json()["error"]
    assert admin.status_code == 200 and admin.json() == {"deleted": 1, "bytes": 6}
