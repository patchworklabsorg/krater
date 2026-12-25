"""Another job's files as inputs, and starting from its checkpoints: the API, the form and the job's page."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import ComputeJob, ComputeJobState
from krater.storage import FakeObjectStore
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, get_csrf_token
from tests.web.test_api import JOB
from tests.web.test_compute_pages import FORM, _job
from tests.web.test_job_inputs_web import _as
from tests.web.test_job_inputs_web import project as project_fixture

project = project_fixture


@pytest.fixture(autouse=True)
def compute_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    for router in ("api", "compute"):
        monkeypatch.setattr(f"krater.web.routers.{router}.get_compute_store", lambda: store)
    return store


@pytest.fixture
def first(db_session, login_as, project, store) -> ComputeJob:
    job = _job(db_session, project, login_as(MEMBER_SUB))
    job.state = ComputeJobState.FAILED
    for name in ("outputs/model.pt", "checkpoints/step-9.pt"):
        store.put(f"projects/{project.id}/jobs/{job.id}/{name}", content_type="", size_bytes=2048)
    db_session.flush()
    return job


def test_the_api_queues_estimates_and_runs_again(client: TestClient, project, first) -> None:
    base = f"/api/v1/projects/{project.id}/jobs"
    body = {**JOB, "inputs": [f"job:{first.id}/outputs/"], "checkpoints_from": str(first.id)[:8]}

    assert client.post(f"{base}/estimate", json=body, headers=_as(MEMBER_SUB)).status_code == 200
    queued = client.post(base, json=body, headers=_as(MEMBER_SUB))

    assert queued.status_code == 201, queued.text
    assert queued.json()["checkpoints_from"] == str(first.id)  # an older Krater says nothing: `krater submit` looks
    detail = client.get(f"/api/v1/jobs/{queued.json()['id']}", headers=_as(MEMBER_SUB)).json()
    assert detail["inputs_bytes"] == 2048
    assert detail["spec"]["checkpoints_from"] == str(first.id)
    assert client.post(base, json=detail["spec"], headers=_as(MEMBER_SUB)).status_code == 201


def test_the_api_refuses_what_it_cant_take(client: TestClient, project, first) -> None:
    base = f"/api/v1/projects/{project.id}/jobs"
    wrong = client.post(base, json={**JOB, "checkpoints_from": 5}, headers=_as(MEMBER_SUB))
    unknown = client.post(base, json={**JOB, "checkpoints_from": "0" * 8}, headers=_as(MEMBER_SUB))
    assert wrong.status_code == unknown.status_code == 422
    assert "checkpoints_from" in wrong.json()["fields"] and "has no job" in unknown.json()["fields"]["checkpoints_from"]
    client.get("/api/v1/me", headers=_as(OTHER_MEMBER_SUB))
    theirs = client.post(base, json={**JOB, "checkpoints_from": str(first.id)}, headers=_as(OTHER_MEMBER_SUB))
    assert theirs.status_code in (403, 404)


def test_the_page_offers_to_go_on_and_the_form_takes_it(client: TestClient, project, first, db_session) -> None:
    page = client.get(f"/projects/{project.id}/compute/{first.id}").text
    assert f"/compute/new?from={first.id}&amp;checkpoints=1" in page and f"job:{first.id}/outputs/" in page

    form = client.get(f"/projects/{project.id}/compute/new?from={first.id}&checkpoints=1").text
    assert f'name="checkpoints_from" value="{first.id}"' in form
    sent = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "checkpoints_from": str(first.id), "csrf_token": get_csrf_token(form)},
        follow_redirects=False,
    )

    assert sent.status_code == 303
    job = db_session.scalars(sa.select(ComputeJob).where(ComputeJob.id != first.id)).one()
    assert job.checkpoint_sources == [str(first.id)]
    shown = client.get(sent.headers["location"]).text
    assert "Starts from" in shown and f"/compute/{first.id}" in shown
    again = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert f'name="checkpoints_from" value="{first.id}"' in again


def test_the_form_says_why_not(client: TestClient, project, first) -> None:
    form = client.get(f"/projects/{project.id}/compute/new").text
    sent = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "checkpoints_from": "nonsense", "csrf_token": get_csrf_token(form)},
    )
    assert sent.status_code == 422 and "has no job nonsense" in sent.text


def test_a_job_without_checkpoints_or_still_running_offers_nothing(client, project, first, store, db_session) -> None:
    first.state = ComputeJobState.RUNNING
    db_session.flush()
    assert "checkpoints=1" not in client.get(f"/projects/{project.id}/compute/{first.id}").text
    first.state = ComputeJobState.FAILED
    db_session.flush()
    store.delete(f"projects/{project.id}/jobs/{first.id}/checkpoints/step-9.pt")
    assert "checkpoints=1" not in client.get(f"/projects/{project.id}/compute/{first.id}").text


def test_the_page_says_that_a_jobs_own_checkpoints_may_not_be_all(client, project, first, store, db_session) -> None:
    note = "only the files that this job wrote"
    assert note not in client.get(f"/projects/{project.id}/compute/{first.id}").text
    first.checkpoint_sources, first.checkpoint_source_bytes = [str(first.id)], 5
    db_session.flush()
    assert note in client.get(f"/projects/{project.id}/compute/{first.id}").text
