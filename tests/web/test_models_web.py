"""A job's model on the form, in the API and on the job's page."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import hub as hub_module
from krater.compute import model_fetch, runner_api
from krater.config import get_settings
from krater.hub import FakeHub
from krater.models import ComputeJob
from krater.services import job_models
from krater.storage import FakeObjectStore
from tests.compute import tiny_model
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_api import JOB, _as
from tests.web.test_compute_pages import FORM

FIELDS = {"model": "https://huggingface.co/acme/tiny"}


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 100)


@pytest.fixture(autouse=True)
def hub(monkeypatch) -> FakeHub:
    fake = FakeHub({"acme/tiny": tiny_model.model()})
    monkeypatch.setattr(hub_module, "get_hub", lambda proxy=None: fake)
    job_models._asked.clear()
    return fake


@pytest.fixture(autouse=True)
def store(monkeypatch) -> FakeObjectStore:
    fake = FakeObjectStore()
    for each in ("api", "compute"):
        monkeypatch.setattr(f"krater.web.routers.{each}.get_compute_store", lambda: fake)
    return fake


@pytest.fixture
def project(login_as, approved_project):
    return approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))


def _post(client, project, **fields):
    page = client.get(f"/projects/{project.id}/compute/new")
    data = {**FORM, **fields, "csrf_token": get_csrf_token(page.text)}
    return client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)


def test_the_form_takes_a_model(client: TestClient, login_as, project, db_session, hub, store, model_kicks) -> None:
    login_as(MEMBER_SUB)
    assert 'name="model"' in client.get(f"/projects/{project.id}/compute/new").text
    response = _post(client, project, **FIELDS)
    assert response.status_code == 303 and model_kicks == ["model"]
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert (job.model_name, job.model_split) == ("acme/tiny", False)

    page = client.get(response.headers["location"]).text
    assert f'href="https://huggingface.co/acme/tiny/tree/{"c" * 40}"' in page and "licence mit" in page
    again = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert 'value="acme/tiny"' in again or "acme/tiny" not in again

    model_fetch.run_next(db_session, store, hub, get_settings(), clock=lambda: datetime.now(UTC))
    assert _post(client, project, **FIELDS).status_code == 303
    assert model_kicks == ["model"]  # it is stored already


def test_a_wrong_model_comes_back_with_the_form_filled_in(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    response = _post(client, project, model="acme/nope")
    assert response.status_code == 422
    assert "Hugging Face has no public model acme/nope." in response.text and 'value="acme/nope"' in response.text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ComputeJob)) == 0


def test_a_price_estimate_counts_the_model(client: TestClient, login_as, project) -> None:
    login_as(MEMBER_SUB)
    response = _post(client, project, action="estimate", **FIELDS)
    assert response.status_code == 200 and 'value="https://huggingface.co/acme/tiny"' in response.text


def test_the_api_takes_a_model_and_a_rerun_has_it_too(client: TestClient, project, db_session, store) -> None:
    asked = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "model": "acme/tiny"}, headers=_as(MEMBER_SUB)
    )
    assert asked.status_code == 201 and asked.json()["model"] == "acme/tiny", asked.text
    detail = client.get(f"/api/v1/jobs/{asked.json()['id']}", headers=_as(MEMBER_SUB)).json()
    assert detail["spec"]["model"] == "acme/tiny" and detail["inputs_bytes"] == 0
    assert client.post(
        f"/api/v1/projects/{project.id}/jobs", json=detail["spec"], headers=_as(MEMBER_SUB)
    ).status_code == 201  # fmt: skip


def test_odd_models_are_refused_and_not_a_server_error(client: TestClient, project, db_session) -> None:
    db_session.commit()  # a refused request rolls back, and the next one needs the project
    for path in ["jobs", "jobs/estimate"]:
        for model in [5, "a/b\x00", "acme/tiny:../x", "a/b/c/d", "../inputs", "/etc", "\ud800"]:
            response = client.post(
                f"/api/v1/projects/{project.id}/{path}",
                content=json.dumps({**JOB, "model": model}),
                headers={**_as(MEMBER_SUB), "Content-Type": "application/json"},
            )
            assert response.status_code in (400, 422), (path, repr(model), response.text)


def test_a_folder_of_another_project_is_not_found(client: TestClient, project, store) -> None:
    other = "00000000-0000-4000-8000-000000000001"
    store.put_bytes(runner_api.inputs_prefix(other) + "mine/model.safetensors", tiny_model.model()["config.json"])
    response = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "model": "mine/"}, headers=_as(MEMBER_SUB)
    )
    assert "no folder of the project's inputs" in response.json()["fields"]["model"]


def _wish(client, project, name="acme/tiny", sub=MEMBER_SUB):
    return client.post(f"/api/v1/projects/{project.id}/models", json={"model": name}, headers=_as(sub))


def test_a_model_is_fetched_before_any_job(
    client: TestClient, login_as, project, db_session, store, model_kicks
) -> None:
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute")
    data = {"csrf_token": get_csrf_token(page.text), "model": "https://huggingface.co/acme/tiny"}
    asked = client.post(f"/projects/{project.id}/compute/models", data=data, follow_redirects=False)
    assert asked.status_code == 303 and model_kicks == ["model"]
    page = client.get(f"/projects/{project.id}/compute").text
    assert "Krater fetches acme/tiny." in page and "Waiting" in page and "data-live=" in page

    [row] = client.get(f"/api/v1/projects/{project.id}/models", headers=_as(MEMBER_SUB)).json()["models"]
    assert (row["name"], row["state"], row["fetched_bytes"]) == ("acme/tiny", "waiting", 0)
    model_fetch.run_next(db_session, store, hub_module.get_hub(), get_settings(), clock=lambda: datetime.now(UTC))
    again = _wish(client, project).json()
    assert again["state"] == "ready" and again["id"] == row["id"] and model_kicks == ["model"]
    page = client.get(f"/projects/{project.id}/compute").text
    assert "Ready" in page and "data-live=" not in page

    data["csrf_token"] = get_csrf_token(page)
    gone = client.post(f"/projects/{project.id}/compute/models/{row['id']}/cancel", data=data, follow_redirects=False)
    assert gone.status_code == 303
    assert client.get(f"/api/v1/projects/{project.id}/models", headers=_as(MEMBER_SUB)).json() == {"models": []}


def test_only_the_team_and_admins_ask_for_models(client: TestClient, project, db_session, login_as) -> None:
    db_session.commit()
    login_as(ADMIN_SUB)
    assert _wish(client, project, sub=REVIEWER_SUB).status_code == 403
    row = _wish(client, project, sub=ADMIN_SUB)
    assert row.status_code == 201
    address = f"/api/v1/projects/{project.id}/models/{row.json()['id']}"
    assert client.delete(address, headers=_as(REVIEWER_SUB)).status_code == 403
    assert client.delete(address, headers=_as(MEMBER_SUB)).status_code == 200
    assert client.delete(address, headers=_as(MEMBER_SUB)).status_code == 404


def test_a_wrong_name_is_said_on_the_page_and_in_the_api(client: TestClient, project, login_as, db_session) -> None:
    db_session.commit()
    login_as(MEMBER_SUB)
    page = client.get(f"/projects/{project.id}/compute")
    data = {"csrf_token": get_csrf_token(page.text), "model": "acme/other"}
    said = client.post(f"/projects/{project.id}/compute/models", data=data)
    assert said.status_code == 422 and "no public model acme/other" in said.text and 'value="acme/other"' in said.text
    for model in [5, None, "", "a/b\x00", "my-folder/", "\ud800"]:
        answer = client.post(
            f"/api/v1/projects/{project.id}/models",
            content=json.dumps({"model": model}),
            headers={**_as(MEMBER_SUB), "Content-Type": "application/json"},
        )
        assert answer.status_code in (400, 422), (repr(model), answer.text)
