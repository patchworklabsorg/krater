"""A project's uploaded SIFs on the web, in the API and in a job's form (`krater.compute.sif_upload`)."""

from __future__ import annotations

import dataclasses
import hashlib
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.compute import sif_upload
from krater.config import get_settings
from krater.models import AuditEvent, ComputeJob, ComputeJobState, SifUpload
from krater.registry import FakeRegistry, get_registry
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from tests.compute.scan_tools import sif as make_sif
from tests.compute.scan_tools import tar
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB
from tests.web.conftest import actor_for
from tests.web.test_api import JOB, _as
from tests.web.test_compute_pages import FORM
from tests.web.test_definitions_web import _post

SIF = make_sif(tar(app__run=b"true"))
SHA = hashlib.sha256(SIF).hexdigest()
HOSTILE = "<script>alert(1)</script>"


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    vast = providers.registered()["vast"]
    monkeypatch.setitem(
        providers._REGISTRY,
        "cloud",
        dataclasses.replace(vast, name="cloud", title="Test Cloud", runs_sif=True),
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "compute_mode", "off")
    monkeypatch.setattr(settings, "compute_providers", ["vast", "cloud"])
    monkeypatch.setattr(settings, "compute_image_scans", True)
    monkeypatch.setattr(settings, "compute_store_capacity_gb", 100)
    monkeypatch.setattr(settings, "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def registry(client) -> FakeRegistry:
    registry = FakeRegistry()
    client.app.dependency_overrides[get_registry] = lambda: registry
    return registry


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    for module in ("krater.web.routers.sifs", "krater.web.routers.api"):
        monkeypatch.setattr(f"{module}.get_job_image_store", lambda: store)
        monkeypatch.setattr(f"{module}.get_compute_store", lambda: store)
    for name in ("get_object_store", "get_compute_store", "get_job_image_store"):
        monkeypatch.setattr(f"krater.compute.image_room.{name}", lambda: store)
    return store


@pytest.fixture
def project(login_as, approved_project, db_session):
    found = approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))
    db_session.commit()  # a refused request rolls back, and must not take the project with it
    return found


@pytest.fixture
def allowed(db_session, login_as, project):
    sif_upload.allow(db_session, actor_for(login_as(ADMIN_SUB)), project, True, reason="Their lab builds it.")
    db_session.commit()
    return project


def _url(project) -> str:
    return f"/projects/{project.id}/sifs"


def _api(project) -> str:
    return f"/api/v1/projects/{project.id}/sifs"


def _check(db_session, store, upload_id: str, content: bytes = SIF) -> SifUpload:
    """The file reaches the storage, and the worker looks at it."""
    upload = db_session.get(SifUpload, upload_id)
    store.put_bytes(sif_upload.key_for(upload), content)
    assert sif_upload.check_next(db_session, store, now=datetime.now(UTC)) is upload
    return upload


def _by_api(client, db_session, store, project, *, name="lab.sif", **complete) -> SifUpload:
    begun = client.post(_api(project), headers=_as(MEMBER_SUB), json={"name": name, "size": len(SIF)})
    assert begun.status_code == 201, begun.text
    url = f"{_api(project)}/{begun.json()['id']}/complete"
    done = client.post(url, headers=_as(MEMBER_SUB), json={"etags": ["etag"], **complete})
    assert done.status_code == 200 and done.json()["state"] == "uploaded"
    return _check(db_session, store, begun.json()["id"])


def _job(db_session) -> ComputeJob:
    return db_session.scalars(sa.select(ComputeJob)).one()


# -- The three paths -----------------------------------------------------------------------------------------------


def test_a_member_uploads_in_the_browser_and_runs_it(client, login_as, allowed, store, registry, db_session) -> None:
    login_as(MEMBER_SUB)
    form = f"/projects/{allowed.id}/compute/new"
    page = client.get(form).text
    assert f'data-url="{_url(allowed)}"' in page and "/static/js/sif-upload.js" in page
    begun = _post(client, form, _url(allowed), name="My Lab.sif", size=len(SIF))
    assert begun.status_code == 201 and begun.headers["cache-control"] == "no-store"
    sent = begun.json()
    assert (sent["name"], sent["state"], len(sent["parts"])) == ("My-Lab.sif", "uploading", 1)

    done = _post(client, form, f"{_url(allowed)}/{sent['id']}/complete", etag=['"etag"'])
    assert done.status_code == 200 and done.json()["state"] == "uploaded"
    assert "Checking" in client.get(_url(allowed)).text
    assert sent["id"] not in client.get(form).text  # not to choose yet

    _check(db_session, store, sent["id"])
    state = client.get(f"{_url(allowed)}/{sent['id']}").json()
    assert (state["state"], state["sha256"]) == ("ready", SHA)
    assert SHA in client.get(_url(allowed)).text
    assert f'<option value="{sent["id"]}" >My-Lab.sif ({SHA[:12]})</option>' in client.get(form).text

    answer = _post(client, form, f"/projects/{allowed.id}/compute", **{**FORM, "sif": sent["id"], "provider": "cloud"})
    job = _job(db_session)
    assert answer.status_code == 303 and str(job.sif_upload_id) == sent["id"]
    assert job.image == f"Uploaded SIF My-Lab.sif (sha256 {SHA[:12]})"
    upload = job.sif_upload
    upload.unsigned_sha256, upload.signing_key = SHA, "8" * 64
    upload.sif_sha256 = upload.signed_sha256 = "7" * 64  # Krater signed it: the team still sees its own file's sha256
    db_session.flush()
    page = client.get(f"/projects/{allowed.id}/sifs").text
    assert f">{SHA}<" in page and "signed file sha256" in page and "7" * 64 in page
    page = client.get(f"/projects/{allowed.id}/compute/{job.id}").text
    assert SHA in page and "Krater skipped the checks that read an image from its registry" in page

    again = client.get(f"{form}?from={job.id}").text
    assert f'<option value="{sent["id"]}" selected>' in again


def test_a_member_uploads_through_the_api_and_runs_it(client, allowed, store, registry, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed, sha256=SHA)
    listed = client.get(_api(allowed), headers=_as(MEMBER_SUB)).json()
    assert listed["off"] is None
    assert [(each["name"], each["state"], each["sha256"]) for each in listed["sifs"]] == [("lab.sif", "ready", SHA)]

    jobs = f"/api/v1/projects/{allowed.id}/jobs"
    body = {**JOB, "image": None, "provider": "cloud", "sif": "lab.sif"}
    estimate = client.post(f"{jobs}/estimate", headers=_as(MEMBER_SUB), json=body)
    assert estimate.status_code == 200 and estimate.json()["warnings"] == [sif_upload.CHECKS_SKIPPED]
    queued = client.post(jobs, headers=_as(MEMBER_SUB), json=body)
    assert queued.status_code == 201, queued.text
    assert queued.json()["warnings"] == [sif_upload.CHECKS_SKIPPED]
    assert _job(db_session).sif_upload_id == upload.id

    detail = client.get(f"/api/v1/jobs/{queued.json()['id']}", headers=_as(MEMBER_SUB)).json()
    assert (detail["spec"]["image"], detail["spec"]["sif"]) == (None, str(upload.id))
    # What `krater rerun` sends.
    assert client.post(jobs, headers=_as(MEMBER_SUB), json=detail["spec"]).status_code == 201


# -- What is refused -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "sha256", "reason"),
    [
        (b"#!/bin/sh\necho hello\n" * 50, None, "SIF"),
        (make_sif(tar(app__run=b"true"), arch=b"04\0"), None, "amd64"),
        (SIF, "0" * 64, "changed on the way"),
    ],
)
def test_a_bad_file_is_refused_with_its_reason_on_the_page_and_in_the_api(
    client, login_as, allowed, store, db_session, content, sha256, reason
) -> None:
    begun = client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": "x.sif", "size": len(content)}).json()
    url = f"{_api(allowed)}/{begun['id']}"
    done = client.post(f"{url}/complete", headers=_as(MEMBER_SUB), json={"etags": ["etag"], "sha256": sha256})
    assert done.status_code == 200, done.text
    _check(db_session, store, begun["id"], content)
    state = client.get(url, headers=_as(MEMBER_SUB)).json()
    assert state["state"] == "failed" and reason in state["error"]
    login_as(MEMBER_SUB)
    assert reason in client.get(_url(allowed)).text
    body = {**JOB, "image": None, "provider": "cloud", "sif": begun["id"]}
    refused = client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body)
    assert refused.status_code == 422 and reason in refused.json()["fields"]["sif"]


def test_a_file_over_the_limit_is_refused_before_it_is_sent(client, login_as, allowed, store, db_session) -> None:
    size = sif_upload.MAX_BYTES + 1
    refused = client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": "x", "size": size})
    assert refused.status_code == 422 and "up to 20 GB" in refused.json()["fields"]["size"]
    login_as(MEMBER_SUB)
    refused = _post(client, _url(allowed), _url(allowed), name="x", size=size)
    assert refused.status_code == 422 and "up to 20 GB" in refused.json()["error"]
    assert db_session.scalar(sa.select(SifUpload)) is None
    for body in ({}, {"name": "x", "size": "1"}, {"name": 1, "size": 1}, {"name": "x", "size": True}):
        assert client.post(_api(allowed), headers=_as(MEMBER_SUB), json=body).status_code == 400


def test_a_docker_provider_refuses_it_at_submit(client, login_as, allowed, store, registry, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed)
    body = {**JOB, "image": None, "provider": "vast", "sif": str(upload.id)}
    refused = client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body)
    assert refused.status_code == 422 and "can't run an uploaded SIF" in refused.json()["fields"]["sif"]
    login_as(MEMBER_SUB)
    form = f"/projects/{allowed.id}/compute"
    page = _post(client, f"{form}/new", form, **{**FORM, "sif": str(upload.id), "provider": "vast"})
    assert page.status_code == 422 and "can&#39;t run an uploaded SIF" in page.text
    assert f'<option value="{upload.id}" selected>' in page.text  # still chosen
    assert db_session.scalar(sa.select(ComputeJob)) is None


@pytest.mark.parametrize("other", [{"image": "ubuntu:24.04"}, {"image": None, "definition": 1}])
def test_a_job_names_exactly_one_thing_to_run(client, allowed, store, registry, db_session, other) -> None:
    upload = _by_api(client, db_session, store, allowed)
    body = {**JOB, "provider": "cloud", "sif": str(upload.id), **other}
    refused = client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body)
    assert refused.status_code == 422
    assert not refused.json()["fields"].keys() - {"sif", "definition"}
    assert db_session.scalar(sa.select(ComputeJob)) is None


def test_a_bad_choice_in_the_form_is_an_error_on_it(client, login_as, allowed, store, registry) -> None:
    login_as(MEMBER_SUB)
    form = f"/projects/{allowed.id}/compute"
    page = _post(client, f"{form}/new", form, **{**FORM, "sif": "not-an-id", "provider": "cloud"})
    assert page.status_code == 422 and "Choose an uploaded SIF from the list." in page.text


# -- Who sees what -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["uploading", "uploaded", "failed"])
def test_a_client_that_gave_up_ends_only_an_unfinished_upload(
    client, login_as, allowed, store, db_session, state
) -> None:
    login_as(MEMBER_SUB)
    for by_api in (True, False):
        size = 5 if state == "failed" else len(SIF)
        begun = client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": "lab.sif", "size": size}).json()
        url = f"{_api(allowed)}/{begun['id']}"
        if state != "uploading":
            client.post(f"{url}/complete", headers=_as(MEMBER_SUB), json={"etags": ["etag"]})
        if state == "failed":
            _check(db_session, store, begun["id"], b"hello")
        if by_api:
            answer = client.delete(f"{url}?unfinished=true", headers=_as(MEMBER_SUB))
        else:
            answer = _post(client, _url(allowed), f"{_url(allowed)}/{begun['id']}/delete", unfinished="true")
        assert answer.status_code == 200 and answer.json()["id"] == begun["id"]
        assert answer.json()["state"] == ("deleted" if state == "uploading" else state)
        assert ("isn't a SIF" in (answer.json()["error"] or "")) == (state == "failed")


def test_the_form_names_a_chosen_file_that_isnt_ready(
    client, login_as, allowed, approved_project, store, registry, db_session
) -> None:
    other = approved_project(login_as(OTHER_MEMBER_SUB), login_as(REVIEWER_SUB))
    sif_upload.allow(db_session, actor_for(login_as(ADMIN_SUB)), other, True, reason="Theirs too.")
    db_session.commit()
    login_as(MEMBER_SUB)
    body = {"name": "<b>lab.sif", "size": len(SIF)}
    ours = client.post(_api(allowed), headers=_as(MEMBER_SUB), json=body).json()["id"]
    theirs = client.post(_api(other), headers=_as(OTHER_MEMBER_SUB), json={**body, "name": "theirs.sif"}).json()["id"]
    for chosen, label in (
        (ours, "b-lab.sif, not ready yet"),
        ("not-uploaded", "A file that isn&#39;t uploaded"),
        (theirs, "The earlier file, which can&#39;t run now"),
    ):
        form = {**FORM, "sif": chosen, "provider": "cloud"}
        page = _post(client, f"/projects/{allowed.id}/compute/new", f"/projects/{allowed.id}/compute", **form)
        assert page.status_code == 422 and "theirs.sif" not in page.text
        assert f'<option value="{chosen}" selected>{label}</option>' in page.text


def test_another_projects_member_sees_and_uses_nothing(
    client, login_as, allowed, approved_project, store, registry, db_session
) -> None:
    upload = _by_api(client, db_session, store, allowed)
    other = approved_project(login_as(OTHER_MEMBER_SUB), login_as(REVIEWER_SUB))
    sif_upload.allow(db_session, actor_for(login_as(ADMIN_SUB)), other, True, reason="Theirs too.")
    db_session.commit()

    headers = _as(OTHER_MEMBER_SUB)
    assert client.get(_api(allowed), headers=headers).status_code == 404
    assert client.post(_api(allowed), headers=headers, json={"name": "x", "size": 1}).status_code == 404
    unknown = "00000000-0000-4000-8000-000000000000"
    answers = []
    for upload_id in (upload.id, unknown):  # through their own project: the same answer for both
        url = f"{_api(other)}/{upload_id}"
        body = {**JOB, "image": None, "provider": "cloud", "sif": str(upload_id)}
        job = client.post(f"/api/v1/projects/{other.id}/jobs", headers=headers, json=body)
        assert job.status_code == 422
        answers.append(
            [
                client.get(url, headers=headers).status_code,
                client.delete(url, headers=headers).status_code,
                client.post(f"{url}/complete", headers=headers, json={"etags": ["etag"]}).status_code,
                job.json(),
            ]
        )
    assert answers[0] == answers[1] and answers[0][:3] == [404, 404, 404]
    assert client.get(_api(other), headers=headers).json()["sifs"] == []

    login_as(OTHER_MEMBER_SUB)
    assert client.get(_url(allowed)).status_code == 404
    assert client.get(f"{_url(allowed)}/{upload.id}").status_code == 404
    assert client.get(f"{_url(other)}/{upload.id}").status_code == 404
    page = f"/projects/{other.id}/compute/new"
    assert str(upload.id) not in client.get(page).text
    assert _post(client, page, _url(allowed), name="x", size=1).status_code == 404
    assert _post(client, page, f"{_url(other)}/{upload.id}/delete").status_code == 404
    assert _post(client, page, f"{_url(other)}/{upload.id}/complete", etag=["e"]).status_code == 404
    assert upload.ready


def test_a_reviewer_reads_but_changes_nothing(client, login_as, allowed, store, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed)
    login_as(REVIEWER_SUB)
    page = client.get(_url(allowed)).text
    assert SHA in page and "Upload a SIF" not in page and "/delete" not in page
    assert _post(client, "/account/ssh-keys", _url(allowed), name="x", size=1).status_code == 403
    assert _post(client, "/account/ssh-keys", f"{_url(allowed)}/{upload.id}/delete").status_code == 403
    assert client.post(_api(allowed), headers=_as(REVIEWER_SUB), json={"name": "x", "size": 1}).status_code == 403
    assert client.delete(f"{_api(allowed)}/{upload.id}", headers=_as(REVIEWER_SUB)).status_code == 403
    assert upload.ready


def test_the_changes_need_the_csrf_token_and_weave(client, login_as, allowed, store, weave_stub, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed)
    login_as(MEMBER_SUB)
    for path in ("", f"/{upload.id}/complete", f"/{upload.id}/delete"):
        assert client.post(f"{_url(allowed)}{path}", data={"name": "x", "size": 1}).status_code == 403
    assert upload.ready


def test_a_name_from_outside_is_text(client, login_as, allowed, store, db_session) -> None:
    begun = client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": HOSTILE, "size": 5}).json()
    upload = db_session.get(SifUpload, begun["id"])
    # Whatever gets into the row, the pages escape it.
    upload.name, upload.state, upload.error, upload.finished_at = HOSTILE, "failed", HOSTILE, datetime.now(UTC)
    db_session.commit()
    login_as(MEMBER_SUB)
    page = client.get(_url(allowed)).text
    assert HOSTILE not in page and "&lt;script&gt;" in page


# -- Deleting, and turning it off ----------------------------------------------------------------------------------


def test_the_team_deletes_a_file_that_no_job_uses(client, login_as, allowed, store, registry, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed)
    body = {**JOB, "image": None, "provider": "cloud", "sif": str(upload.id)}
    assert client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body).status_code == 201
    login_as(MEMBER_SUB)
    url = f"{_url(allowed)}/{upload.id}/delete"
    _post(client, _url(allowed), url)
    assert "uses this file" in client.get(_url(allowed)).text
    refused = client.delete(f"{_api(allowed)}/{upload.id}", headers=_as(MEMBER_SUB))
    assert refused.status_code == 409 and "uses this file" in refused.json()["error"]

    job = _job(db_session)
    job.state, job.finished_at = ComputeJobState.CANCELLED, datetime.now(UTC)
    db_session.commit()
    assert _post(client, _url(allowed), url).status_code == 303
    assert "Deleted lab.sif" in client.get(_url(allowed)).text
    assert upload.state == "deleted"
    assert client.get(_api(allowed), headers=_as(MEMBER_SUB)).json()["sifs"] == []
    # The job still says what it ran, and a new one on it is refused, not run on some image.
    assert SHA in client.get(f"/projects/{allowed.id}/compute/{job.id}").text
    again = client.get(f"/projects/{allowed.id}/compute/new?from={job.id}").text
    assert f'<option value="{upload.id}" selected>The earlier file' in again
    form = {**FORM, "sif": str(upload.id), "provider": "cloud"}
    page = _post(client, _url(allowed), f"/projects/{allowed.id}/compute", **form)
    assert page.status_code == 422 and "can&#39;t run" in page.text


@pytest.mark.parametrize("off", ["scans", "project"])
def test_without_leave_or_scans_nothing_offers_an_upload(
    client, login_as, allowed, store, db_session, monkeypatch, off
) -> None:
    login_as(MEMBER_SUB)
    compute, form = f"/projects/{allowed.id}/compute", f"/projects/{allowed.id}/compute/new"
    assert _url(allowed) in client.get(compute).text
    token_page = _url(allowed)
    if off == "scans":
        monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    else:
        sif_upload.allow(db_session, actor_for(login_as(ADMIN_SUB)), allowed, False, reason="Stop.")
        db_session.commit()
        login_as(MEMBER_SUB)
    assert _url(allowed) not in client.get(compute).text
    page = client.get(form).text
    assert "job-sif" not in page and "sif-upload.js" not in page
    page = client.get(token_page).text
    assert "data-sif-upload" not in page and "SIFs" in page
    refused = _post(client, token_page, _url(allowed), name="x", size=5)
    assert refused.status_code == 409 and refused.json()["error"]
    assert client.get(_api(allowed), headers=_as(MEMBER_SUB)).json()["off"]
    assert client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": "x", "size": 5}).status_code == 409


def test_without_scans_the_pages_say_that_a_file_isnt_scanned(
    client, login_as, allowed, store, registry, db_session, monkeypatch
) -> None:
    upload = _by_api(client, db_session, store, allowed)
    login_as(MEMBER_SUB)
    page = client.get(_url(allowed)).text
    assert "checks and scans each one" in page and "Not scanned" not in page

    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    monkeypatch.setattr(get_settings(), "compute_sif_uploads_unscanned", True)
    page = client.get(_url(allowed)).text
    assert "scan it for secrets" in page and "Not scanned" in page and "data-sif-upload" in page
    assert client.get(_api(allowed), headers=_as(MEMBER_SUB)).json()["off"] is None
    form = client.get(f"/projects/{allowed.id}/compute/new").text
    assert "job-sif" in form and "sif-upload.js" in form

    body = {**JOB, "provider": "cloud", "sif": str(upload.id)}
    body.pop("image", None)
    sent = client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body)
    assert sent.status_code in (200, 201), sent.text
    job = client.get(f"/projects/{allowed.id}/compute/{_job(db_session).id}").text
    assert "scanned this SIF" in job


def test_with_compute_off_there_is_no_page(client, login_as, allowed, monkeypatch) -> None:
    login_as(MEMBER_SUB)
    monkeypatch.setattr(get_settings(), "compute_providers", [])
    assert client.get(_url(allowed)).status_code == 404
    assert client.get(_api(allowed), headers=_as(MEMBER_SUB)).status_code == 404


def test_a_storage_that_is_down_is_a_503_and_leaves_no_open_upload(
    client, login_as, allowed, store, db_session, monkeypatch
) -> None:
    def down(*args, **kwargs):
        raise StorageUnavailableError("down")

    monkeypatch.setattr(store, "create_multipart_upload", down)
    assert client.post(_api(allowed), headers=_as(MEMBER_SUB), json={"name": "x", "size": 5}).status_code == 503
    login_as(MEMBER_SUB)
    answer = _post(client, _url(allowed), _url(allowed), name="x", size=5)
    assert answer.status_code == 503 and "didn't answer" in answer.json()["error"]
    assert set(db_session.scalars(sa.select(SifUpload.state))) == {"failed"}


# -- The admin's switch --------------------------------------------------------------------------------------------


def test_an_admin_allows_and_stops_uploads_with_a_reason(client, login_as, project, db_session) -> None:
    login_as(ADMIN_SUB)
    page = f"/admin/compute/projects/{project.id}"
    assert "Allow uploaded SIFs" in client.get(page).text
    refused = _post(client, page, f"{page}/sifs", allow="yes", reason=" ")
    assert refused.status_code == 422 and "A reason is required." in refused.text
    assert not sif_upload.allowed(db_session, project.id)

    assert _post(client, page, f"{page}/sifs", allow="yes", reason="Their lab builds it.").status_code == 303
    assert sif_upload.allowed(db_session, project.id)
    assert "Stop uploaded SIFs" in client.get(page).text
    assert _post(client, page, f"{page}/sifs", allow="no", reason="Done.").status_code == 303
    assert not sif_upload.allowed(db_session, project.id)
    actions = sa.select(AuditEvent.action, AuditEvent.reason).where(AuditEvent.action.like("sif_uploads%"))
    assert set(db_session.execute(actions).all()) == {
        ("sif_uploads_allowed", "Their lab builds it."),
        ("sif_uploads_stopped", "Done."),
    }


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_an_admin_has_the_switch(client: TestClient, login_as, project, db_session, sub) -> None:
    login_as(sub)
    url = f"/admin/compute/projects/{project.id}/sifs"
    assert _post(client, "/account/ssh-keys", url, allow="yes", reason="please").status_code == 403
    assert not sif_upload.allowed(db_session, project.id)


def test_the_switch_needs_the_csrf_token(client, login_as, project, db_session) -> None:
    login_as(ADMIN_SUB)
    url = f"/admin/compute/projects/{project.id}/sifs"
    assert client.post(url, data={"allow": "yes", "reason": "x"}).status_code == 403
    assert not sif_upload.allowed(db_session, project.id)


def test_the_switch_says_when_scans_are_off(client, login_as, project, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    login_as(ADMIN_SUB)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    assert "no uploaded SIF can run" in page and "Krater scans each file first" not in page

    monkeypatch.setattr(get_settings(), "compute_sif_uploads_unscanned", True)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    assert "no uploaded SIF can run" not in page and "nobody looks in them" in page

    monkeypatch.setattr(get_settings(), "compute_image_scans", True)
    page = client.get(f"/admin/compute/projects/{project.id}").text
    assert "nobody looks in them" not in page and "Krater scans each file first" in page


def test_an_uploaded_sif_is_no_image_to_inspect(client, login_as, allowed, store, registry, db_session) -> None:
    upload = _by_api(client, db_session, store, allowed)
    body = {**JOB, "image": None, "provider": "cloud", "sif": str(upload.id)}
    client.post(f"/api/v1/projects/{allowed.id}/jobs", headers=_as(MEMBER_SUB), json=body)
    login_as(ADMIN_SUB)
    assert _job(db_session).image not in client.get("/admin/images").text
