"""`/admin/archives` and marking a final run: who gets in, and the forms."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest

from krater.config import get_settings
from krater.models import ResultArchive, ResultArchiveFile, ResultArchiveState
from krater.storage import FakeObjectStore, get_compute_store
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB
from tests.services.test_result_archive import make_job
from tests.web.conftest import actor_for


@pytest.fixture(autouse=True)
def archive_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "result_archive_enabled", True)


@pytest.fixture
def store(client) -> FakeObjectStore:
    store = FakeObjectStore()
    client.app.dependency_overrides[get_compute_store] = lambda: store
    return store


@pytest.fixture
def project(login_as, approved_project):
    return approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))


@pytest.fixture
def archive(db_session, project, store):
    row = ResultArchive(project_id=project.id, state=ResultArchiveState.ARCHIVED, measured_bytes=4)
    db_session.add(row)
    db_session.flush()
    file = ResultArchiveFile(
        archive_id=row.id, name="jobs/j/outputs/a.pt", size_bytes=4, sha256="a" * 64, archived_at=datetime.now(UTC)
    )
    db_session.add(file)
    db_session.flush()
    store.put(f"archive/{project.id}/{file.name}", content_type="", size_bytes=4, content=b"data")
    return row, file


def token(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html)[1]


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_the_team_and_reviewers_are_kept_out(client, login_as, archive, sub) -> None:
    row, file = archive
    login_as(sub)
    csrf = token(client.get("/").text)
    assert client.get("/admin/archives").status_code == 403
    assert client.get(f"/admin/archives/{row.id}").status_code == 403
    for path in (f"files/{file.id}", "decide", "remove"):
        response = client.post(f"/admin/archives/{row.id}/{path}", data={"csrf_token": csrf, "reason": "x"})
        assert response.status_code == 403


def test_an_admin_downloads_and_removes(client, db_session, login_as, archive, store) -> None:
    row, file = archive
    login_as(ADMIN_SUB)
    assert client.get("/admin/archives").status_code == 200
    page = client.get(f"/admin/archives/{row.id}")
    assert "jobs/j/outputs/a.pt" in page.text
    data = {"csrf_token": token(page.text)}

    response = client.post(f"/admin/archives/{row.id}/files/{file.id}", data=data, follow_redirects=False)
    assert response.status_code == 303 and "/archive/" in response.headers["location"]

    client.post(f"/admin/archives/{row.id}/remove", data=data)
    assert row.state is ResultArchiveState.ARCHIVED  # no reason
    client.post(f"/admin/archives/{row.id}/remove", data={**data, "reason": "the team asked"})
    assert row.state is ResultArchiveState.REMOVED
    assert "jobs/j/outputs/a.pt" not in client.get(f"/admin/archives/{row.id}").text


def test_an_admin_decides_on_one_over_the_cap(client, db_session, login_as, archive) -> None:
    row, _ = archive
    row.state = ResultArchiveState.NEEDS_DECISION
    db_session.flush()
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/archives/{row.id}")
    assert "Over the size cap" in page.text
    data = {"csrf_token": token(page.text), "keep": "all", "reason": "worth it"}
    client.post(f"/admin/archives/{row.id}/decide", data=data)
    assert row.state is ResultArchiveState.PENDING and row.allow_over_cap


def test_a_member_marks_the_final_run(client, db_session, login_as, project, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    member = login_as(MEMBER_SUB)
    job = make_job(db_session, project, actor_for(member))
    page = client.get(f"/projects/{project.id}/compute/{job.id}")
    assert "Mark as final run" in page.text
    client.post(f"/projects/{project.id}/compute/{job.id}/mark-final", data={"csrf_token": token(page.text)})
    assert job.final_run_at is not None
    assert "private copy" in client.get(f"/projects/{project.id}/files").text
