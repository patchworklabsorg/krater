"""CPU-only jobs on the job form and in the API (docs/compute/multi-cloud.md 4.9): the choice shows only when a
provider the project may use has CPU-only machines, and a Vast-only Krater looks as it always did."""

from __future__ import annotations

import dataclasses

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.config import get_settings
from krater.models import ComputeJob
from krater.services import provider_settings
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_api import JOB, _as
from tests.web.test_compute_pages import FORM, _job

CPU_FORM = {**FORM, "provider": "cloud", "machine": "cpu", "cpu_cores": "8", "memory_gb": "32"}
CPU_JOB = {**JOB, "provider": "cloud", "gpu_names": [], "num_gpus": 0, "cpu_cores": 8, "memory_gb": 32}


@pytest.fixture(autouse=True)
def vast_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def cpu_cloud(monkeypatch) -> None:
    """Vast and "cloud", a provider with CPU-only machines (Vast's registration under another name)."""
    vast = providers.registered()["vast"]
    cloud = dataclasses.replace(vast, name="cloud", title="Test Cloud", cpu_only=True)
    monkeypatch.setitem(providers._REGISTRY, "cloud", cloud)
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _jobs(db_session, project) -> list[ComputeJob]:
    return list(db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)))


# -- The form ---------------------------------------------------------------------------------------------------


def test_with_only_vast_the_form_has_no_cpu_choice(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text

    assert 'name="machine"' not in page and 'name="cpu_cores"' not in page and "data-machine" not in page


def test_the_form_offers_cpu_only_when_the_project_may_use_such_a_provider(
    client: TestClient, login_as, project, cpu_cloud
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text

    assert 'name="machine" value="cpu"' in page and 'name="cpu_cores"' in page
    assert "CPU-only machines run on Test Cloud" in page


def test_no_cpu_choice_when_the_project_may_not_use_that_provider(
    client: TestClient, login_as, project, db_session, cpu_cloud
) -> None:
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Vast only")
    db_session.flush()
    login_as(MEMBER_SUB)

    page = client.get(f"/projects/{project.id}/compute/new").text

    assert 'name="machine"' not in page


def test_the_form_queues_a_cpu_job_and_ignores_the_hidden_gpu_fields(
    client: TestClient, login_as, project, db_session, cpu_cloud
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text

    # FORM still carries a GPU model and num_gpus=1: hidden for CPU only, and not read.
    response = client.post(
        f"/projects/{project.id}/compute",
        data={**CPU_FORM, "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )

    assert response.status_code == 303, response.text
    (job,) = _jobs(db_session, project)
    assert (job.provider, job.num_gpus, job.cpu_cores, job.memory_gb, job.gpu_names) == ("cloud", 0, 8, 32, [])
    shown = client.get(response.headers["location"]).text
    assert "CPU only, 8 cores, 32 GB memory" in shown


def test_cpu_only_on_vast_comes_back_with_the_reason(
    client: TestClient, login_as, project, db_session, cpu_cloud
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text

    refused = client.post(
        f"/projects/{project.id}/compute",
        data={**CPU_FORM, "provider": "vast", "csrf_token": get_csrf_token(page)},
    )

    assert refused.status_code == 422 and "Vast.ai has no CPU-only machines" in refused.text
    assert 'name="machine" value="cpu" data-role="machine-choice" checked' in refused.text
    assert _jobs(db_session, project) == []


def test_run_again_keeps_cpu_only(client: TestClient, login_as, project, db_session, cpu_cloud) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, provider="cloud", gpu_names=(), num_gpus=0, cpu_cores=4, on_outbid=_move())

    form = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text

    assert 'value="cpu" data-role="machine-choice" checked' in form and 'name="cpu_cores" value="4"' in form


def _move():
    from krater.models import ComputeOutbid

    return ComputeOutbid.MOVE


# -- The API ----------------------------------------------------------------------------------------------------


def test_the_api_queues_a_cpu_job(client: TestClient, project, db_session, cpu_cloud) -> None:
    queued = client.post(f"/api/v1/projects/{project.id}/jobs", json=CPU_JOB, headers=_as(MEMBER_SUB))

    assert queued.status_code == 201, queued.text
    body = queued.json()
    assert (body["num_gpus"], body["cpu_cores"], body["memory_gb"]) == (0, 8, 32)
    shown = client.get(f"/api/v1/jobs/{body['id']}", headers=_as(MEMBER_SUB)).json()
    assert shown["spec"]["num_gpus"] == 0 and shown["spec"]["cpu_cores"] == 8 and shown["spec"]["memory_gb"] == 32


def test_the_api_refuses_gpu_fields_on_a_cpu_job(client: TestClient, project, db_session, cpu_cloud) -> None:
    refused = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**CPU_JOB, "gpu_names": ["RTX 3060"]}, headers=_as(MEMBER_SUB)
    )

    assert refused.status_code == 422 and "A CPU-only job has no GPU models." in refused.text
    assert _jobs(db_session, project) == []


def test_the_api_refuses_cores_that_arent_a_number(client: TestClient, project, cpu_cloud) -> None:
    bad = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**CPU_JOB, "cpu_cores": "8"}, headers=_as(MEMBER_SUB)
    )
    assert bad.status_code == 422 and "cpu_cores" in bad.text


def test_only_the_team_may_submit_a_cpu_job(client: TestClient, project, db_session, cpu_cloud) -> None:
    refused = client.post(f"/api/v1/projects/{project.id}/jobs", json=CPU_JOB, headers=_as(REVIEWER_SUB))
    assert refused.status_code == 403 and _jobs(db_session, project) == []
