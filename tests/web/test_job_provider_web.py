"""Choosing a job's provider on the job form and in the API, "Run again" keeping it, and the admin's list of providers
a project may use."""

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


@pytest.fixture(autouse=True)
def vast_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def two(monkeypatch) -> None:
    vast = providers.registered()["vast"]
    monkeypatch.setitem(providers._REGISTRY, "cloud", dataclasses.replace(vast, name="cloud", title="Test Cloud"))
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "cloud"])


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _jobs(db_session, project) -> list[ComputeJob]:
    return list(db_session.scalars(sa.select(ComputeJob).where(ComputeJob.project_id == project.id)))


def test_with_one_provider_the_form_has_no_choice(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Where it runs" not in page and 'name="provider"' not in page


def test_with_two_the_form_offers_them(client: TestClient, login_as, project, db_session, two) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "Where it runs" in page
    assert 'value="vast" checked' in page and 'value="cloud"' in page

    response = client.post(
        f"/projects/{project.id}/compute",
        data={**FORM, "provider": "cloud", "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert [job.provider for job in _jobs(db_session, project)] == ["cloud"]


def test_the_form_shows_why_a_provider_is_refused(client: TestClient, login_as, project, db_session, two) -> None:
    admin = actor_for(login_as(ADMIN_SUB))
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Vast only")
    db_session.flush()
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute/new").text
    assert "can&#39;t run on Test Cloud" in page or "can't run on Test Cloud" in page

    refused = client.post(
        f"/projects/{project.id}/compute", data={**FORM, "provider": "cloud", "csrf_token": get_csrf_token(page)}
    )
    assert refused.status_code == 422 and _jobs(db_session, project) == []


def test_run_again_keeps_the_provider(client: TestClient, login_as, project, db_session, two) -> None:
    member = login_as(MEMBER_SUB)
    job = _job(db_session, project, member, provider="cloud")
    form = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert 'value="cloud" checked' in form

    spec = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()
    assert spec["provider"] == "cloud" and spec["spec"]["provider"] == "cloud"


def test_the_api_takes_a_provider(client: TestClient, project, db_session, two) -> None:
    queued = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": "Cloud"}, headers=_as(MEMBER_SUB)
    )
    assert queued.status_code == 201, queued.text
    assert queued.json()["provider"] == "cloud"
    assert [job.provider for job in _jobs(db_session, project)] == ["cloud"]


def test_the_api_needs_one_with_two_enabled(client: TestClient, project, two) -> None:
    missing = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))
    assert missing.status_code == 422 and "vast, cloud" in missing.text


def test_the_api_refuses_a_provider_that_isnt_a_name(client: TestClient, project, two) -> None:
    bad = client.post(f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": 3}, headers=_as(MEMBER_SUB))
    assert bad.status_code == 422 and "provider" in bad.text


def test_only_the_team_may_submit_with_a_provider(client: TestClient, project, db_session, two) -> None:
    refused = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "provider": "vast"}, headers=_as(REVIEWER_SUB)
    )
    assert refused.status_code == 403 and _jobs(db_session, project) == []


# -- The admin's list --------------------------------------------------------------------------------------


def test_an_admin_limits_a_project_to_some_providers(client: TestClient, login_as, project, db_session, two) -> None:
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    assert 'id="providers"' in page and "Every enabled provider" in page

    response = client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "only", "provider": "vast", "reason": "Vast only", "csrf_token": get_csrf_token(page)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert provider_settings.allowed_for(db_session, project) == ["vast"]

    missing = client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "all", "reason": "", "csrf_token": get_csrf_token(page)},
    )
    assert missing.status_code == 422 and "A reason is required." in missing.text

    client.post(
        f"/admin/compute/projects/{project.id}/providers",
        data={"mode": "all", "reason": "Any", "csrf_token": get_csrf_token(page)},
    )
    assert provider_settings.allowed_for(db_session, project) is None


def test_only_admins_change_a_projects_providers(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    token = get_csrf_token(client.get(f"/projects/{project.id}").text)
    for sub in (MEMBER_SUB, REVIEWER_SUB):
        login_as(sub)
        response = client.post(
            f"/admin/compute/projects/{project.id}/providers",
            data={"mode": "only", "provider": "vast", "reason": "r", "csrf_token": token},
        )
        assert response.status_code == 403
    assert provider_settings.allowed_for(db_session, project) is None
