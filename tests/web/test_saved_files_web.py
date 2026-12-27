"""What the pages and the API show of a job whose last files weren't all stored (`krater.services.saved_files`)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import ComputeJobState
from krater.services import saved_files
from krater.storage import FakeObjectStore
from tests.conftest import MEMBER_SUB, REVIEWER_SUB
from tests.web.conftest import _as
from tests.web.test_compute_pages import _job

pytestmark = pytest.mark.usefixtures("compute_on")

TEXT = "2 output files (1.5 KB) weren't saved."
LOST = saved_files.lost([{"area": "outputs", "files": 2, "bytes": 1536}])


@pytest.fixture(autouse=True)
def store(monkeypatch) -> FakeObjectStore:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    store = FakeObjectStore()
    for module in ("compute", "api", "job_tools"):
        monkeypatch.setattr(f"krater.web.routers.{module}.get_compute_store", lambda: store)
    return store


@pytest.fixture
def ended(db_session, login_as, project):  # noqa: F811
    def end(files, state=ComputeJobState.SUCCEEDED, **overrides):
        job = _job(db_session, project, login_as(MEMBER_SUB), **overrides)
        job.state, job.state_reason, job.exit_code = state, "Finished.", 0
        job.ended_at, job.saved_files = datetime.now(UTC), files
        db_session.flush()
        return job

    return end


def _page(client, project, job=None) -> str:  # noqa: F811
    end = f"/{job.id}" if job is not None else ""
    response = client.get(f"/projects/{project.id}/compute{end}")
    assert response.status_code == 200
    return " ".join(response.text.replace("&#39;", "'").split())


def test_the_job_page_warns_and_says_how_to_go_on(client: TestClient, project, ended, store) -> None:  # noqa: F811
    job = ended(LOST)
    page = _page(client, project, job)
    assert '">Succeeded</span> <span class="badge badge--warn">Files not saved</span></h1>' in page
    assert f"<strong>Succeeded, but {TEXT}</strong>" in page
    assert "Krater can't recover what is missing" in page
    assert "Krater has no checkpoint of it. To make the rest again, run the job again." in page
    assert "Krater has none of its files." in page and "It left none." not in page
    assert "Nothing: no log of it reached Krater." in page

    store.put_bytes(f"projects/{project.id}/jobs/{job.id}/checkpoints/last.pt", b"x")
    page = _page(client, project, job)
    assert f'<a href="/projects/{project.id}/compute/new?from={job.id}&amp;checkpoints=1">start a new job from' in page
    assert "Krater has checkpoints. To make" in page and "Krater has no checkpoint" not in page


def test_files_that_may_be_missing_are_no_certain_loss(client: TestClient, project, ended) -> None:  # noqa: F811
    page = _page(client, project, ended(saved_files.unknown(saved_files.NO_LOG)))
    assert "Files may be missing</span></h1>" in page
    assert "<strong>Succeeded, but Krater has no log of its last run, so" in page
    assert "Look through the files that Krater has" in page and "recover" not in page


@pytest.mark.parametrize("files", [None, {"state": "saved"}])
def test_a_job_with_nothing_missing_looks_as_before(client: TestClient, project, ended, files) -> None:  # noqa: F811
    job = ended(files)
    page = _page(client, project, job)
    assert 'id="unsaved"' not in page and "Files not" not in page and "It left none." in page
    assert "Files not" not in _page(client, project)
    assert client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()["unsaved"] is None


def test_the_lists_show_it(client: TestClient, project, ended) -> None:  # noqa: F811
    job = ended(LOST)
    page = _page(client, project)
    assert "Files not saved</span>" in page and f'<span class="cell-sub">{TEXT}</span>' in page
    compared = client.get(f"/projects/{project.id}/compute/compare?job={job.id}&job={ended(None).id}")
    assert compared.status_code == 200 and "Files not saved" in compared.text


def test_a_reviewer_sees_the_warning_but_nothing_about_stored_files(
    client: TestClient,
    project,  # noqa: F811
    ended,
    login_as,
) -> None:
    job = ended(LOST)
    login_as(REVIEWER_SUB)
    page = _page(client, project, job)
    assert TEXT in page and "checkpoint of it" not in page


def test_the_api_says_it_and_so_does_the_reason_that_older_clients_show(client, project, ended) -> None:  # noqa: F811
    job = ended(LOST)
    shown = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()
    assert (shown["state"], shown["exit_code"]) == ("succeeded", 0)
    assert shown["unsaved"] == {"message": TEXT, "certain": True, "areas": ["outputs"]}
    assert shown["state_reason"] == f"Finished. {TEXT}"
    (listed,) = client.get(f"/api/v1/projects/{project.id}/jobs", headers=_as(MEMBER_SUB)).json()["jobs"]
    assert listed["unsaved"] == shown["unsaved"]
