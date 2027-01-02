"""The pages for choosing where a project's jobs run as part of approving it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from krater.config import get_settings
from krater.models import ProjectStatus
from krater.services import provider_settings
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB
from tests.web.conftest import _post

FIELD = 'name="compute_provider"'
WAITING = "This project can't run jobs until a Krater admin chooses where."


@pytest.fixture(autouse=True)
def compute(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda", "partner"])


@pytest.fixture
def project(login_as, submitted_project, db_session: Session):
    project = submitted_project(login_as(MEMBER_SUB))
    db_session.commit()  # a refused approval rolls back to here
    return project


@pytest.fixture
def both(login_as, weave_stub, project) -> None:
    """Signed in as an admin who is a reviewer too."""
    weave_stub.set_roles(ADMIN_SUB, ["reviewer", "admin"])
    login_as(ADMIN_SUB)


def _send(client: TestClient, project, route: str, **data):
    return _post(client, f"/projects/{project.id}/{route}", f"/projects/{project.id}", decision="approve", **data)


@pytest.mark.parametrize("route", ["review", "admin-decide"])
def test_an_admin_chooses_on_either_approve_form(client: TestClient, both, project, db_session, route) -> None:
    page = client.get(f"/projects/{project.id}").text
    assert page.count(FIELD) == 6  # three places, in both forms
    assert "Where may its jobs run?" in page

    fields = {"compute_choice": "yes", "compute_provider": ["lambda", "partner"], "reason": "ok"}
    response = _send(client, project, route, **fields)

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.APPROVED
    assert provider_settings.allowed_for(db_session, project) == ["lambda", "partner"]
    assert WAITING not in client.get(f"/projects/{project.id}").text


@pytest.mark.parametrize("route", ["review", "admin-decide"])
def test_approving_without_a_tick_is_sent_back(client: TestClient, both, project, db_session, route) -> None:
    response = _send(client, project, route, compute_choice="yes", reason="a good plan")

    assert response.status_code == 422
    assert response.text.count("Choose at least one place where its jobs may run.") == 1
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_another_mistake_keeps_the_ticks(client: TestClient, both, project) -> None:
    response = _send(client, project, "admin-decide", compute_choice="yes", compute_provider="lambda", reason="")

    assert response.status_code == 422
    assert response.text.count('value="lambda" checked') == 1


def test_an_admin_reject_ignores_the_choice(client: TestClient, both, project, db_session) -> None:
    url = f"/projects/{project.id}"
    fields = {"decision": "reject", "reason": "Not yet.", "compute_choice": "yes"}
    response = _post(client, f"{url}/admin-decide", url, **fields)

    assert response.status_code == 303
    db_session.refresh(project)
    assert project.status is ProjectStatus.CHANGES_REQUESTED


def test_a_reviewers_approval_waits_for_an_admin_who_finds_it(
    client: TestClient, login_as, project, db_session
) -> None:
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert FIELD not in page
    assert "An admin chooses where its jobs run, now or after your approval." in page

    response = _send(client, project, "review")
    assert response.status_code == 303
    page = client.get(f"/projects/{project.id}").text
    assert "An admin still has to choose where its jobs run." in page
    assert WAITING in page
    settings_url = f"/admin/compute/projects/{project.id}#providers"
    assert settings_url not in page

    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}").text
    assert WAITING in page
    assert "Lambda" not in page
    assert provider_settings.NOWHERE.split(".")[0] in client.get(f"/projects/{project.id}/compute/new").text

    login_as(ADMIN_SUB)
    assert settings_url in client.get(f"/projects/{project.id}").text
    assert settings_url in client.get("/admin").text
    url = f"/admin/compute/projects/{project.id}"
    response = _post(client, f"{url}/providers", url, mode="only", provider="vast", reason="Small job.")
    assert response.status_code == 303
    assert settings_url not in client.get("/admin").text


def test_a_reviewer_cannot_choose(client: TestClient, login_as, project, db_session) -> None:
    login_as(REVIEWER_SUB)
    response = _send(client, project, "review", compute_choice="yes", compute_provider="partner")

    assert response.status_code == 403
    db_session.refresh(project)
    assert project.status is ProjectStatus.PENDING_REVIEW


def test_nothing_is_asked_with_compute_off(client: TestClient, both, project, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", [])
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    assert FIELD not in client.get(f"/projects/{project.id}").text
