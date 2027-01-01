"""The project's Inputs page: looking through the inputs, uploading from the browser, and deleting."""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import AuditEvent
from krater.services import compute_inputs
from krater.storage import FakeObjectStore
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token


@pytest.fixture(autouse=True)
def compute_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    for router in ("compute", "inputs"):
        monkeypatch.setattr(f"krater.web.routers.{router}.get_compute_store", lambda: store)
    return store


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    project = approved_project(member, reviewer)
    login_as(MEMBER_SUB)
    return project


def _stored(store: FakeObjectStore, project, name: str, size: int = 1) -> None:
    store.put(f"projects/{project.id}/inputs/{name}", content_type="", size_bytes=size)


def _token(client: TestClient, url: str) -> str:
    return get_csrf_token(client.get(url).text)


def _begin(client: TestClient, base: str, files) -> dict:
    return client.post(
        f"{base}/begin", data={"files": json.dumps(files), "csrf_token": _token(client, "/")}, follow_redirects=False
    )


def test_the_page_shows_a_folder_at_a_time(client: TestClient, project, store) -> None:
    base = f"/projects/{project.id}/inputs"
    for name in ("data/a.csv", "data/sub/b.csv", "vocab.txt"):
        _stored(store, project, name, 1024)

    top = client.get(base).text
    assert ">data/</a>" in top and "vocab.txt" in top and "a.csv" not in top and "3 files in all, 3.0 KB" in top
    inside = client.get(f"{base}?path=data/").text
    assert "a.csv" in inside and ">sub/</a>" in inside and "b.csv" not in inside and "vocab.txt" not in inside
    assert "Nothing in this folder" in client.get(f"{base}?path=nope").text
    # The Compute page has a line for each folder too.
    compute = client.get(f"/projects/{project.id}/compute").text
    assert f'href="{base}"' in compute and ">data/</a>" in compute and "a.csv" not in compute


def test_a_folder_uploads_in_one_call(client: TestClient, project, store) -> None:
    base = f"/projects/{project.id}/inputs"
    files = [{"name": "d/a", "size": 1}, {"name": "d/big", "size": 100 * 1024**2}, {"name": "../x", "size": 1}]

    answer = _begin(client, base, files)

    assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store"
    small, big, bad = answer.json()["uploads"]
    assert "url" in small and len(big["parts"]) == 2 and big["upload_id"] and "error" in bad
    _stored(store, project, "d/a", 1)
    assert client.get(f"{base}/stored").json() == {"files": {"d/a": 1}}
    done = client.post(
        f"{base}/complete",
        data={
            "name": "d/big",
            "upload_id": big["upload_id"],
            "etags": '["e1", "e2"]',
            "csrf_token": _token(client, "/"),
        },
    )
    assert done.json() == {"ok": True}
    assert client.get(f"{base}/stored").json()["files"].keys() == {"d/a", "d/big"}


def test_a_file_of_thousands_of_parts(client: TestClient, project, store) -> None:
    base = f"/projects/{project.id}/inputs"
    [big] = _begin(client, base, [{"name": "big", "size": 100 * 1024**2}]).json()["uploads"]
    data = {"name": "big", "upload_id": big["upload_id"], "csrf_token": _token(client, "/")}

    for wrong in ("", "{}", "[1]", "[]"):
        assert client.post(f"{base}/complete", data={**data, "etags": wrong}).status_code == 422
    done = client.post(f"{base}/complete", data={**data, "etags": json.dumps(["e"] * 8000)})

    assert done.json() == {"ok": True}


def test_a_list_that_isnt_one_is_refused(client: TestClient, project, store) -> None:
    for files in ["{", "[" * 100_000, "3", "[]", "[3]", '[{"name": 3, "size": "x"}]']:
        answer = client.post(
            f"/projects/{project.id}/inputs/begin", data={"files": files, "csrf_token": _token(client, "/")}
        )
        assert answer.status_code == 422 or "error" in answer.json()["uploads"][0], files[:40]


def test_uploads_stay_within_the_quota(client: TestClient, project, store) -> None:
    _stored(store, project, "huge.bin", 50 * 1024**3)  # the default quota
    [refused] = _begin(client, f"/projects/{project.id}/inputs", [{"name": "more", "size": 1}]).json()["uploads"]
    assert "quota" in refused["error"]


def test_deleting_a_file_and_a_folder(client: TestClient, project, store) -> None:
    base = f"/projects/{project.id}/inputs"
    for name in ("data/a", "data/b", "keep/x", "keep/y"):
        _stored(store, project, name)

    def delete(name: str):
        return client.post(
            f"{base}/delete", data={"name": name, "csrf_token": _token(client, base)}, follow_redirects=False
        )

    assert delete("data/").headers["location"] == base
    assert "Deleted data/ (2 files)." in client.get(base).text
    assert delete("keep/x").headers["location"] == f"{base}?path=keep/"
    assert client.get(f"{base}/stored").json()["files"].keys() == {"keep/y"}
    delete("nothing")
    assert "No input named nothing." in client.get(base).text


def test_every_change_needs_the_csrf_token(client: TestClient, project, store) -> None:
    _stored(store, project, "a")
    for action in ("begin", "complete", "delete"):
        answer = client.post(f"/projects/{project.id}/inputs/{action}", data={"name": "a", "files": "[]"})
        assert answer.status_code == 403
    assert store.list_prefix("projects/")


def test_who_sees_and_changes_inputs(client: TestClient, login_as, project, store) -> None:
    base = f"/projects/{project.id}/inputs"
    _stored(store, project, "a.csv")

    for sub in (REVIEWER_SUB, ADMIN_SUB):  # they look, and only the team changes (an admin may delete: below)
        login_as(sub)
        page = client.get(base).text
        assert "a.csv" in page and "data-input-upload" not in page
        assert (f"{base}/delete" in page) is (sub == ADMIN_SUB)
        assert _begin(client, base, [{"name": "x", "size": 1}]).status_code == 403
    login_as(REVIEWER_SUB)
    client.post(f"{base}/delete", data={"name": "a.csv", "csrf_token": _token(client, "/")})
    login_as(OTHER_MEMBER_SUB)
    assert client.get(base).status_code == 404 and client.get(f"{base}/stored").status_code == 404
    assert _begin(client, base, [{"name": "x", "size": 1}]).status_code == 404
    client.post("/logout", data={"csrf_token": _token(client, "/")})
    client.cookies.clear()
    assert client.get(base, follow_redirects=False).status_code in (302, 303, 401)
    assert [item.key for item in store.list_prefix("projects/")] == [f"projects/{project.id}/inputs/a.csv"]


def test_no_page_without_compute_or_a_project(client: TestClient, project, store, monkeypatch) -> None:
    assert client.get(f"/projects/{uuid.uuid4()}/inputs").status_code == 404
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    assert client.get(f"/projects/{project.id}/inputs").status_code == 404


def test_an_admin_deletes_a_teams_input_on_the_record(client: TestClient, login_as, project, store, db_session) -> None:
    base = f"/projects/{project.id}/inputs"
    _stored(store, project, "a.csv")
    _stored(store, project, "b.csv")
    login_as(ADMIN_SUB)

    client.post(f"{base}/delete", data={"name": "a.csv", "csrf_token": _token(client, "/")})

    assert [item.key for item in store.list_prefix("projects/")] == [f"projects/{project.id}/inputs/b.csv"]
    event = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_inputs.AUDIT_INPUT_DELETED)
    ).one()
    assert event.payload == {"name": "a.csv", "objects": 1, "paths": ["a.csv"]}
