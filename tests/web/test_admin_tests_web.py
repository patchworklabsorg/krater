"""HTTP-level tests for admins' test runs: /admin/compute/tests."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import ComputeJob, ComputeJobState, Project
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token

URL = "/admin/compute/tests"


@pytest.fixture(autouse=True)
def _providers(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    monkeypatch.setattr(get_settings(), "compute_providers", ["vast", "lambda"])


def _post(client: TestClient, **data):
    token = get_csrf_token(client.get(URL).text)
    return client.post(URL, data={**data, "csrf_token": token}, follow_redirects=False)


def _jobs(db_session) -> list[ComputeJob]:
    return list(db_session.scalars(sa.select(ComputeJob).join(Project).where(Project.admin_test.is_(True))))


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_admins_see_the_page_or_launch(client: TestClient, login_as, create_project, db_session, sub) -> None:
    project = create_project(login_as(sub))
    token = get_csrf_token(client.get(f"/projects/{project.id}").text)

    assert client.get(URL).status_code == 403
    assert client.post(URL, data={"all": "1", "csrf_token": token}).status_code == 403
    assert _jobs(db_session) == []


def test_the_page_lists_every_target_before_any_test(client: TestClient, login_as) -> None:
    login_as(ADMIN_SUB)

    page = client.get(URL)

    assert page.status_code == 200
    for key in ("vast-gpu-interruptible", "vast-box-on-demand", "lambda-cpu-on-demand"):
        assert f'value="{key}"' in page.text
    assert "No tests yet." in page.text
    assert 'href="/admin/compute/tests"' in client.get("/admin/compute").text


def test_one_test_goes_to_its_job_page(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)

    response = _post(client, only="vast-box-interruptible", max="0.25", max_spend="0.50")

    [job] = _jobs(db_session)
    assert response.status_code == 303
    assert response.headers["location"] == f"/projects/{job.project_id}/compute/{job.id}"
    assert (job.max_microusd, job.max_spend_cents, job.state) == (250_000, 50, ComputeJobState.QUEUED)
    assert client.get(response.headers["location"]).status_code == 200


def test_ticked_and_all(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)

    response = _post(client, target=["vast-gpu-on-demand", "lambda-gpu-on-demand"])
    assert response.headers["location"] == URL
    assert sorted(job.provider for job in _jobs(db_session)) == ["lambda", "vast"]

    _post(client, all="1")
    assert len(_jobs(db_session)) == 2 + 6
    page = client.get(URL)
    assert "Never" not in page.text and "Vast.ai: Box, on demand" in page.text


def test_a_refused_test_says_why_and_the_others_are_queued(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)

    response = _post(client, target=["vast-gpu-on-demand", "lambda-gpu-on-demand"], gpu="RTX 3060")

    assert response.status_code == 303  # so a reload doesn't rent the queued one again
    page = client.get(response.headers["location"])
    assert "1 of 2 tests queued." in page.text and "Lambda has no RTX 3060" in page.text
    assert [job.provider for job in _jobs(db_session)] == ["vast"]


def test_nothing_queued_shows_why_on_the_row(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)

    response = _post(client, target="lambda-gpu-on-demand", gpu="RTX 3060")

    assert response.status_code == 422
    assert "Nothing was queued." in response.text and "Lambda has no RTX 3060" in response.text
    assert _jobs(db_session) == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({}, "Choose at least one thing to test."),
        ({"all": "1", "max": "lots"}, "Enter an amount in dollars"),
        ({"all": "1", "max": "nan"}, "Enter an amount in dollars"),
        ({"all": "1", "max": "6"}, "hourly cap is $5.00/h"),
        ({"all": "1", "max_spend": "50"}, "Choose a spend cap"),
    ],
)
def test_a_wrong_form_comes_back(client: TestClient, login_as, db_session, data, message) -> None:
    login_as(ADMIN_SUB)

    response = _post(client, **data)

    assert response.status_code == 422
    assert message in response.text
    assert _jobs(db_session) == []


def test_compute_off(client: TestClient, login_as, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_providers", [])
    login_as(ADMIN_SUB)

    assert "nothing to test" in client.get(URL).text


def test_the_test_project_opens_but_is_not_listed(client: TestClient, login_as, db_session) -> None:
    login_as(ADMIN_SUB)
    _post(client, only="vast-gpu-on-demand")
    [job] = _jobs(db_session)

    page = client.get(f"/projects/{job.project_id}")
    assert page.status_code == 200
    for action in ("Start amendment", "Withdraw project", "Add a teammate", "Share progress"):
        assert action not in page.text
    assert client.get(f"/projects/{job.project_id}/compute").status_code == 200
    for path in ("/", "/admin", "/admin/funders/ospool"):
        page = client.get(path)
        assert page.status_code == 200 and f"/projects/{job.project_id}" not in page.text
    assert "Admin test runs" in client.get("/admin/compute/overview").text  # what it spends still shows
