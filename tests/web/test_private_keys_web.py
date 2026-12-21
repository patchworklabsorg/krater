"""Private keys pasted into Krater's forms and API: refused with a message on the field, and nothing is stored."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from krater.config import get_settings
from krater.models import ComputeJob, Project, ProjectUpdate, UserSshKey
from krater.services import private_keys, ssh_keys
from krater.weave import StubWeaveClient
from tests.conftest import MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.keys import body_line, private_key
from tests.web.test_api import JOB
from tests.web.test_compute_pages import FORM


@pytest.fixture
def key() -> str:
    return private_key()


@pytest.fixture
def member(login_as):
    return login_as(MEMBER_SUB)


@pytest.fixture
def approved(login_as, approved_project):
    owner = login_as(MEMBER_SUB)
    return approved_project(owner, login_as(REVIEWER_SUB))


@pytest.fixture
def compute_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


API = {"Authorization": f"Bearer {StubWeaveClient.cli_token_for(MEMBER_SUB)}"}


def _shows(response, message: str) -> bool:
    return message.split(".")[0].replace("'", "&#39;") in response.text


@pytest.mark.parametrize("field", ["title", "write_up", "training_data", "links"])
def test_a_new_proposal(client, member, db_session, key, field) -> None:
    csrf = get_csrf_token(client.get("/projects/new").text)
    response = client.post("/projects/new", data={"csrf_token": csrf, "title": "Rover", field: key})
    assert response.status_code == 422 and _shows(response, private_keys.FOUND)
    assert db_session.scalar(sa.select(sa.func.count()).select_from(Project)) == 0


def test_a_draft_keeps_its_old_text(client, member, db_session, create_project, key) -> None:
    project = create_project(member)
    csrf = get_csrf_token(client.get(f"/projects/{project.id}/edit").text)
    response = client.post(
        f"/projects/{project.id}/edit", data={"csrf_token": csrf, "title": "Rover", "write_up": f"Hi\n{key}"}
    )
    assert response.status_code == 422 and _shows(response, private_keys.FOUND)
    db_session.expire_all()
    assert project.current_revision.write_up == "A write-up."


@pytest.mark.parametrize("field", ["write_up", "tags", "links"])
def test_a_completion(client, approved, db_session, login_as, key, field) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{approved.id}").text)
    client.post(f"/projects/{approved.id}/complete", data={"csrf_token": csrf})
    data = {"csrf_token": csrf, "title": "Rover", "write_up": "Done.", field: key}
    response = client.post(f"/projects/{approved.id}/edit", data=data)
    assert response.status_code == 422 and _shows(response, private_keys.FOUND)
    db_session.expire_all()
    assert not private_keys.contains(approved.current_revision.write_up)


@pytest.mark.parametrize("given", ["body", "reason"])
def test_an_update_and_a_topup(client, approved, login_as, db_session, key, given) -> None:
    login_as(MEMBER_SUB)
    csrf = get_csrf_token(client.get(f"/projects/{approved.id}/updates/new").text)
    data = {"csrf_token": csrf, "body": "Progress."}
    if given == "reason":
        data |= {"amount": "10", "criteria_read": "yes"}
    response = client.post(f"/projects/{approved.id}/updates", data=data | {given: key})
    assert response.status_code == 422 and _shows(response, private_keys.FOUND)
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ProjectUpdate)) == 0


def test_an_update_from_the_cli(client, approved, compute_on, db_session, key) -> None:
    response = client.post(f"/api/v1/projects/{approved.id}/updates", json={"body": key}, headers=API)
    assert response.status_code == 422
    assert response.json()["fields"] == {"body": private_keys.FOUND}
    assert body_line(key) not in response.text


def test_a_job_on_the_web_and_from_the_cli(client, approved, login_as, compute_on, db_session, key) -> None:
    login_as(MEMBER_SUB)
    command = f"echo '{key}' > key; python train.py"
    csrf = get_csrf_token(client.get(f"/projects/{approved.id}/compute/new").text)
    web = client.post(f"/projects/{approved.id}/compute", data={**FORM, "csrf_token": csrf, "command": command})
    api = client.post(f"/api/v1/projects/{approved.id}/jobs", json={**JOB, "command": command}, headers=API)

    assert web.status_code == 422 and _shows(web, private_keys.FOUND_IN_JOB)
    assert api.status_code == 422 and api.json()["fields"]["command"] == private_keys.FOUND_IN_JOB
    assert body_line(key) not in api.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ComputeJob)) == 0


@pytest.mark.parametrize("field", ["key", "name"])
def test_the_ssh_key_form_says_to_replace_it_and_doesnt_send_it_back(client, member, db_session, key, field) -> None:
    csrf = get_csrf_token(client.get("/account/ssh-keys").text)
    public = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzMzM"
    response = client.post("/account/ssh-keys", data={"csrf_token": csrf, "key": public, field: key})
    assert response.status_code == 422 and _shows(response, ssh_keys.PRIVATE_KEY_PASTED)
    assert "ssh-keygen" in response.text and body_line(key) not in response.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(UserSshKey)) == 0
