"""The options of `krater submit` that the job form has as fields of their own, and text loaded from a file."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import ComputeJob, ComputeOutbid
from krater.services import project_secrets
from tests.conftest import MEMBER_SUB, get_csrf_token
from tests.web.test_compute_pages import FORM, project, vast_mode  # noqa: F401

LIMIT = {"order": "limit", "limit": "0.10"}


@pytest.fixture(autouse=True)
def member(login_as, project) -> None:  # noqa: F811
    login_as(MEMBER_SUB)


@pytest.fixture
def queue(client: TestClient, project, db_session):  # noqa: F811
    """Queue a job with these fields; gives it and the form of "Run again" on it."""

    def _queue(**fields) -> tuple[ComputeJob, str]:
        data = {**FORM, **fields, "csrf_token": get_csrf_token(client.get("/").text)}
        response = client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)
        assert response.status_code == 303, response.text
        job = db_session.scalars(sa.select(ComputeJob)).one()
        return job, client.get(f"/projects/{project.id}/compute/new?from={job.id}").text

    return _queue


def test_a_gpu_job_asks_for_cores_and_memory(queue) -> None:
    job, again = queue(cpu_cores="16", memory_gb="64")
    assert (job.cpu_cores, job.memory_gb, job.num_gpus) == (16, 64, 1)
    assert 'name="cpu_cores" value="16"' in again and 'name="memory_gb" value="64"' in again


def test_a_gpu_model_that_isnt_on_the_list(queue) -> None:
    job, again = queue(gpu_other="Tesla V100, RTX 3060 ,,RTX 4080S")
    assert job.gpu_names == ["RTX 3060", "Tesla V100", "RTX 4080S"]
    assert 'name="gpu_other" value="Tesla V100, RTX 4080S"' in again


@pytest.mark.parametrize(
    ("fields", "outbid"),
    [
        ({}, ComputeOutbid.MOVE),
        ({"on_outbid": "hold"}, ComputeOutbid.HOLD),
        (LIMIT, ComputeOutbid.HOLD),
        ({**LIMIT, "on_outbid": "move"}, ComputeOutbid.MOVE),
        ({"on_outbid": "hold", "interruptible": ""}, ComputeOutbid.MOVE),  # on demand is never outbid
    ],
)
def test_what_happens_when_its_outbid(queue, fields, outbid) -> None:
    job, again = queue(**fields)
    assert job.on_outbid is outbid
    assert ('value="hold" selected' in again) is (fields == {"on_outbid": "hold"})


def test_a_smoke_test_of_another_length(queue) -> None:
    job, again = queue(smoke="on", smoke_minutes="12")
    assert job.smoke_minutes == 12 and 'name="smoke_minutes" value="12"' in again


def test_without_the_tick_the_length_isnt_read(queue) -> None:
    assert queue(smoke_minutes="none")[0].smoke_minutes is None


@pytest.mark.parametrize("minutes", ["0", "31", "x"])
def test_a_wrong_length_comes_back(client: TestClient, project, minutes) -> None:  # noqa: F811
    data = {**FORM, "smoke": "on", "smoke_minutes": minutes, "csrf_token": get_csrf_token(client.get("/").text)}
    page = client.post(f"/projects/{project.id}/compute", data=data)
    assert page.status_code == 422 and "smoke test" in page.text and f'value="{minutes}"' in page.text


def test_a_secret_of_several_lines(client: TestClient, project, db_session, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(get_settings(), "project_secrets_key", Fernet.generate_key().decode())
    url = f"/projects/{project.id}/compute"
    page = client.get(url).text
    assert 'data-text-file="secret-lines"' in page

    def save(**fields):
        return client.post(f"{url}/secrets", data={**fields, "csrf_token": get_csrf_token(page)})

    save(name="KEY", value="", value_lines="line one\r\nline two\r\n")
    save(name="TOKEN", value="abc", value_lines="not this")
    assert project_secrets.environment(db_session, project.id, get_settings()) == {
        "KEY": "line one\nline two\n",
        "TOKEN": "abc",
    }
    refused = save(name="bad name", value_lines="secret line")
    assert refused.status_code == 422 and "secret line" not in refused.text


def test_an_update_can_come_from_a_file(client: TestClient, project) -> None:  # noqa: F811
    page = client.get(f"/projects/{project.id}/updates/new").text
    assert 'data-text-file="update-body"' in page and "/static/js/text-file.js" in page


def test_a_command_of_several_lines_has_no_carriage_returns(client: TestClient, project, db_session) -> None:  # noqa: F811
    # As a browser sends a text field: `cd /app\r` would fail on the machine.
    page = client.get(f"/projects/{project.id}/compute/new").text
    data = {**FORM, "command": "cd /app\r\npython train.py\r\n", "csrf_token": get_csrf_token(page)}
    client.post(f"/projects/{project.id}/compute", data=data)
    assert db_session.scalars(sa.select(ComputeJob)).one().command == "cd /app\npython train.py\n"
