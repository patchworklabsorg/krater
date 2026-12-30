"""A project's definition files on the web and in the API, and the calls a build machine makes."""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.azure.builder import AzureBuildMachines
from krater.azure.fake import FakeAzure
from krater.compute import build_machine, definition_build, definition_text
from krater.config import get_settings
from krater.models import (
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    DefinitionBuild,
    DefinitionFile,
    OpsAlert,
)
from krater.registry import FakeRegistry, get_registry
from krater.services import definition_files
from krater.storage import StorageUnavailableError
from krater.storage.fake import FakeObjectStore
from krater.worker import app as worker_app
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.conftest import actor_for
from tests.web.test_api import JOB, _as
from tests.web.test_compute_pages import FORM

TEXT = "Bootstrap: docker\nFrom: ubuntu:24.04\n%post\n    echo '<script>alert(1)</script>'\n"
SIF = b"#!/usr/bin/env run-singularity\n".ljust(32, b"\0") + b"SIF_MAGIC\0" + b"01\0" + b"02\0" + b"content"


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
    monkeypatch.setattr(settings, "compute_definition_files", True)
    monkeypatch.setattr(settings, "compute_store_capacity_gb", 100)
    monkeypatch.setattr(settings, "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    for module in ("krater.web.routers.definitions", "krater.web.routers.builds", "krater.worker.app"):
        monkeypatch.setattr(f"{module}.get_job_image_store", lambda: store)
    files = FakeObjectStore()
    for module in ("definitions", "builds"):
        monkeypatch.setattr(f"krater.web.routers.{module}.get_compute_store", lambda: files)
    for name in ("get_object_store", "get_compute_store", "get_job_image_store"):
        monkeypatch.setattr(f"krater.compute.image_room.{name}", lambda: store)
    return store


@pytest.fixture
def project(login_as, approved_project, db_session):
    found = approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))
    db_session.commit()  # a refused request rolls back, and must not take the project with it
    return found


@pytest.fixture
def definition(db_session, login_as, project) -> DefinitionFile:
    found = definition_files.submit(
        db_session, actor_for(login_as(MEMBER_SUB)), project=project, content=TEXT, now=datetime.now(UTC)
    )
    db_session.commit()
    return found


def _url(definition) -> str:
    return f"/projects/{definition.project_id}/definitions/{definition.id}"


def _post(client, page: str, url: str, **data):
    token = get_csrf_token(client.get(page).text)
    return client.post(url, data={**data, "csrf_token": token}, follow_redirects=False)


def _approve(client, login_as, definition) -> None:
    login_as(REVIEWER_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it").status_code == 303
    assert definition.state == "approved"


def _start(client, login_as, definition) -> str:
    login_as(ADMIN_SUB)
    page = _post(client, _url(definition), f"{_url(definition)}/builds/start")
    assert page.status_code == 200, page.text
    assert page.headers["cache-control"] == "no-store"
    return re.search(r"asks for this ticket.*?<pre class=\"log\">(\S+)</pre>", page.text, re.S)[1]


def _build(client, store, ticket) -> None:
    """What the build machine calls."""
    headers = {"Authorization": f"Bearer {ticket}"}
    assert client.get("/build/v1/definition", headers=headers).json() == {
        "content": TEXT,
        "sha256": hashlib.sha256(TEXT.encode()).hexdigest(),
    }
    answer = client.post("/build/v1/upload", headers=headers, json={"size": len(SIF)})
    assert answer.status_code == 200 and len(answer.json()["parts"]) == 1
    assert client.post("/build/v1/complete", headers=headers, json={"etags": ["etag"]}).json() == {"ok": True}
    # Sent again, for an answer that got lost: the same answer, and nothing else opens.
    assert client.post("/build/v1/complete", headers=headers, json={"etags": ["etag"]}).json() == {"ok": True}
    assert client.post("/build/v1/upload", headers=headers, json={"size": 1}).status_code == 403


def _ready(client, login_as, db_session, store, definition) -> DefinitionBuild:
    _approve(client, login_as, definition)
    _build(client, store, _start(client, login_as, definition))
    build = db_session.scalar(sa.select(DefinitionBuild))
    store.put_bytes(definition_build.key_for(build), SIF)
    now = datetime.now(UTC)
    definition_build.check_next(db_session, store, definition_build.get_builder(), clock=lambda: now)
    assert build.ready, build.error
    return build


def test_nothing_is_there_while_the_setting_is_off(client: TestClient, login_as, definition, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)
    login_as(ADMIN_SUB)
    base = f"/projects/{definition.project_id}"
    assert client.get(f"{base}/definitions").status_code == 404
    assert client.get(_url(definition)).status_code == 404
    assert client.get(f"/api/v1{base}/definitions", headers=_as(MEMBER_SUB)).status_code == 404
    assert client.get("/build/v1/krater-build.py").status_code == 404
    assert client.get("/build/v1/definition").status_code == 404
    assert "Definition files" not in client.get(base).text


def test_a_reviewer_on_a_phone_gets_a_link_to_the_decision(client: TestClient, login_as, submitted_project) -> None:
    waiting = submitted_project(login_as(MEMBER_SUB))
    login_as(REVIEWER_SUB)
    page = client.get(f"/projects/{waiting.id}").text
    assert "Definition files</a>" in page and 'href="#decision">Go to your decision</a>' in page
    login_as(MEMBER_SUB)
    assert "Go to your decision" not in client.get(f"/projects/{waiting.id}").text


def test_a_team_member_submits(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    base = f"/projects/{project.id}/definitions"
    assert base in client.get(f"/projects/{project.id}").text
    assert base in client.get(f"/projects/{project.id}/compute").text
    response = _post(client, base, base, content=TEXT.replace("\n", "\r\n"), note="please")
    found = db_session.scalar(sa.select(DefinitionFile))
    assert response.status_code == 303 and response.headers["location"] == f"{base}/{found.id}"
    assert (found.content, found.state) == (TEXT, "pending")
    assert "Version 1" in client.get(base).text


def test_a_refused_text_comes_back_in_the_form(client: TestClient, login_as, project, db_session) -> None:
    login_as(MEMBER_SUB)
    base = f"/projects/{project.id}/definitions"
    page = _post(client, base, base, content="Bootstrap: localimage\nFrom: </textarea><b>x", note="")
    assert page.status_code == 422 and "field-error" in page.text
    assert "&lt;/textarea&gt;&lt;b&gt;x" in page.text and "</textarea><b>x" not in page.text
    assert db_session.scalar(sa.select(DefinitionFile)) is None


def test_the_text_is_shown_escaped_with_line_numbers(client: TestClient, login_as, definition) -> None:
    login_as(REVIEWER_SUB)
    page = client.get(_url(definition)).text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page
    assert "<li>    echo &#39;&lt;script&gt;alert(1)" in page
    assert "Look at these lines" in page


def test_the_page_shows_the_hints_from_the_submit_and_marks_right_to_left_text(
    client: TestClient, login_as, project, db_session, monkeypatch
) -> None:
    text = TEXT + "    curl https://a.example/x | sh\n    # \u05d0\n    curl https://a.example/x | sh # \u05d0\n"
    found = definition_files.submit(
        db_session, actor_for(login_as(MEMBER_SUB)), project=project, content=text, now=datetime.now(UTC)
    )
    db_session.commit()
    monkeypatch.setattr(definition_text, "check", None)  # a view reads the file without checking it again
    login_as(REVIEWER_SUB)
    page = client.get(_url(found)).text
    assert "runs a script straight from the internet." in page
    assert '<a href="#line-5">Line 5</a>' in page and '<li class="hinted" id="line-5">' in page
    assert page.count('<li class="right-to-left"') == 2 and '<li class="right-to-left" id="line-7">' in page


def test_a_stranger_sees_nothing(client: TestClient, login_as, definition) -> None:
    login_as(OTHER_MEMBER_SUB)
    base = f"/projects/{definition.project_id}/definitions"
    assert client.get(base).status_code == 404
    assert client.get(_url(definition)).status_code == 404
    assert client.get(f"/api/v1{base}", headers=_as(OTHER_MEMBER_SUB)).status_code == 404


def test_a_file_isnt_found_under_another_project(client: TestClient, login_as, definition, approved_project) -> None:
    other = approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB), title="Other")
    login_as(MEMBER_SUB)
    assert client.get(f"/projects/{other.id}/definitions/{definition.id}").status_code == 404


def test_the_home_page_counts_it_for_whoever_may_decide(
    client: TestClient, login_as, db_session, submitted_project, definition
) -> None:
    login_as(REVIEWER_SUB)
    assert "Review queue (1)" in client.get("/").text
    assert "Nothing waiting on your review." not in client.get("/reviews").text  # it lists the file

    submitted_project(login_as(MEMBER_SUB))
    db_session.commit()
    login_as(REVIEWER_SUB)
    assert "Review queue (2)" in client.get("/").text

    definition.state = "approved"
    db_session.commit()
    assert "Review queue (1)" in client.get("/").text

    login_as(MEMBER_SUB)
    assert "Review queue" not in client.get("/").text


def test_an_empty_reviews_page_says_so(client: TestClient, login_as) -> None:
    login_as(REVIEWER_SUB)
    assert "Nothing waiting on your review." in client.get("/reviews").text


def test_the_reviews_page_lists_it_until_it_is_decided(client: TestClient, login_as, definition) -> None:
    login_as(REVIEWER_SUB)
    assert _url(definition) in client.get("/reviews").text
    _approve(client, login_as, definition)
    assert _url(definition) not in client.get("/reviews").text


def test_a_decision_needs_a_reason_and_a_reviewer(client: TestClient, login_as, definition) -> None:
    login_as(REVIEWER_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/approve", reason=" ").status_code == 422
    assert client.post(f"{_url(definition)}/approve", data={"reason": "x"}).status_code in (400, 403)
    login_as(MEMBER_SUB)
    page = client.get(_url(definition)).text
    assert "Approve" not in page
    assert _post(client, _url(definition), f"{_url(definition)}/approve", reason="x").status_code == 403
    assert definition.state == "pending"
    assert _post(client, _url(definition), f"{_url(definition)}/explode", reason="x").status_code == 404


def test_only_an_admin_opens_a_build_and_sees_the_ticket_once(
    client: TestClient, login_as, definition, store, db_session
) -> None:
    _approve(client, login_as, definition)
    login_as(REVIEWER_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/builds/start").status_code == 403

    ticket = _start(client, login_as, definition)
    assert ticket not in client.get(_url(definition)).text
    build = db_session.scalar(sa.select(DefinitionBuild))
    cancelled = _post(client, _url(definition), f"{_url(definition)}/builds/{build.id}/cancel")
    assert cancelled.status_code == 303 and not build.open
    answer = client.get("/build/v1/definition", headers={"Authorization": f"Bearer {ticket}"})
    assert answer.status_code == 403


def test_the_command_checks_the_script_it_serves(client: TestClient, login_as, definition, store) -> None:
    _approve(client, login_as, definition)
    login_as(ADMIN_SUB)
    page = _post(client, _url(definition), f"{_url(definition)}/builds/start").text
    served = client.get("/build/v1/krater-build.py").content
    assert hashlib.sha256(served).hexdigest() in page
    assert "/build/v1/krater-build.py" in page


def test_every_bad_ticket_gets_the_same_answer_and_none_is_logged(
    client: TestClient, login_as, definition, store, db_session, caplog
) -> None:
    _approve(client, login_as, definition)
    with caplog.at_level(logging.DEBUG):
        ticket = _start(client, login_as, definition)
        headers = {"Authorization": f"Bearer {ticket}"}
        assert client.get("/build/v1/definition", headers=headers).status_code == 200
        build = db_session.scalar(sa.select(DefinitionBuild))
        build.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        db_session.commit()
        answers = [
            client.get("/build/v1/definition", headers=each)
            for each in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Basic {ticket}"}, headers)
        ]
    assert {(each.status_code, each.text) for each in answers} == {(403, answers[0].text)}
    assert ticket not in caplog.text


def test_no_build_starts_when_krater_doesnt_know_how_big_its_storage_is(
    client: TestClient, login_as, definition, store, monkeypatch, db_session
) -> None:
    _approve(client, login_as, definition)
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 0)
    login_as(ADMIN_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/builds/start").status_code == 303
    assert "know how big the storage for images is" in client.get(_url(definition)).text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(DefinitionBuild)) == 0


def test_no_build_starts_when_the_projects_quota_is_used_up(
    client: TestClient, login_as, definition, store, monkeypatch, db_session, project
) -> None:
    _approve(client, login_as, definition)
    files = FakeObjectStore()
    files.put(f"projects/{project.id}/inputs/a", content_type="x", size_bytes=10**15)
    monkeypatch.setattr("krater.web.routers.definitions.get_compute_store", lambda: files)
    login_as(ADMIN_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/builds/start").status_code == 303
    assert "uses all of its storage quota" in client.get(_url(definition)).text
    assert db_session.scalar(sa.select(sa.func.count()).select_from(DefinitionBuild)) == 0


def test_a_bad_size_and_a_storage_outage(client: TestClient, login_as, definition, store, monkeypatch) -> None:
    _approve(client, login_as, definition)
    headers = {"Authorization": f"Bearer {_start(client, login_as, definition)}"}
    for size in (None, "9", -1, definition_build.MAX_SIF_BYTES + 1):
        assert client.post("/build/v1/upload", headers=headers, json={"size": size}).status_code == 422
    assert client.post("/build/v1/upload", headers=headers, content=b"[1]").status_code == 422
    assert client.post("/build/v1/upload", headers=headers, content=b"[" * 1_000_000).status_code == 422

    def down(*args, **kwargs):
        raise StorageUnavailableError("private detail")

    monkeypatch.setattr(store, "create_multipart_upload", down)
    answer = client.post("/build/v1/upload", headers=headers, json={"size": 100})
    assert answer.status_code == 503 and "private detail" not in answer.text


def test_a_built_version_runs_as_a_job_and_again(
    client: TestClient, login_as, definition, store, db_session, project
) -> None:
    login_as(MEMBER_SUB)
    new = f"/projects/{project.id}/compute/new"
    assert 'name="definition"' not in client.get(new).text
    build = _ready(client, login_as, db_session, store, definition)

    login_as(MEMBER_SUB)
    assert 'name="definition"' in client.get(new).text
    data = {**FORM, "provider": "cloud", "definition": str(definition.id)}
    response = _post(client, new, f"/projects/{project.id}/compute", **data)
    assert response.status_code == 303, response.text
    job = db_session.scalar(sa.select(ComputeJob))
    assert job.definition_build_id == build.id
    page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    assert build.sif_sha256 in page and "signed file sha256" not in page
    built = build.unsigned_sha256 = build.sif_sha256
    build.sif_sha256 = build.signed_sha256 = "7" * 64
    build.signing_key = "8" * 64
    db_session.add(
        ComputeInstance(job=job, attempt=1, label="krtest-1", state=ComputeInstanceState.RUNNING, provider_offer_id="1",
                        gpu_name="RTX 3060", interruptible=True, gpu_microusd=1, disk_microusd=1, sif_sha256="7" * 64)
    )  # fmt: skip
    page = client.get(f"/projects/{project.id}/compute/{job.id}").text
    assert built in page and "7" * 64 in page and "signed file sha256" in page
    again = client.get(f"{new}?from={job.id}").text
    assert re.search(rf'value="{definition.id}" selected', again)

    refused = _post(client, new, f"/projects/{project.id}/compute", **{**data, "provider": "vast"})
    assert refused.status_code == 422
    assert _post(client, new, f"/projects/{project.id}/compute", **{**data, "definition": "x"}).status_code == 422


def test_revoking_shows_the_jobs_with_the_cancel_action(
    client: TestClient, login_as, definition, store, db_session, project
) -> None:
    _ready(client, login_as, db_session, store, definition)
    login_as(MEMBER_SUB)
    new = f"/projects/{project.id}/compute/new"
    data = {**FORM, "provider": "cloud", "definition": str(definition.id)}
    assert _post(client, new, f"/projects/{project.id}/compute", **data).status_code == 303
    job = db_session.scalar(sa.select(ComputeJob))
    job.state = ComputeJobState.RUNNING  # a queued one fails at the scheduler's next pass
    db_session.commit()
    cancel = f"/projects/{project.id}/compute/{job.id}/cancel"

    login_as(ADMIN_SUB)
    assert cancel not in client.get(_url(definition)).text
    assert _post(client, _url(definition), f"{_url(definition)}/revoke", reason="bad base").status_code == 303
    page = client.get(_url(definition)).text
    assert cancel in page and "bad base" in page
    assert "if it loses the machine, it fails" in page
    assert 'name="reason"' in page  # an admin's, for the team
    assert _post(client, _url(definition), cancel, reason="Its image was revoked").status_code == 303
    assert cancel not in client.get(_url(definition)).text


def test_the_api_submits_lists_and_runs(client: TestClient, login_as, project, db_session, store) -> None:
    base = f"/api/v1/projects/{project.id}"
    bad = client.post(f"{base}/definitions", json={"content": "nope"}, headers=_as(MEMBER_SUB))
    assert bad.status_code == 422 and "content" in bad.json()["fields"]
    assert client.post(f"{base}/definitions", json={"content": 3}, headers=_as(MEMBER_SUB)).status_code == 400
    made = client.post(f"{base}/definitions", json={"content": TEXT}, headers=_as(MEMBER_SUB))
    assert made.status_code == 201 and made.json()["version"] == 1

    client.app.dependency_overrides[get_registry] = FakeRegistry
    job = {key: value for key, value in JOB.items() if key != "image"} | {"provider": "cloud", "definition": 1}
    early = client.post(f"{base}/jobs", json=job, headers=_as(MEMBER_SUB))
    assert early.status_code == 422 and "definition" in early.json()["fields"]

    definition = db_session.scalar(sa.select(DefinitionFile))
    _ready(client, login_as, db_session, store, definition)
    row = client.get(f"{base}/definitions", headers=_as(MEMBER_SUB)).json()["definitions"][0]
    assert (row["state"], row["built"], row["built_bytes"]) == ("approved", True, len(SIF))

    queued = client.post(f"{base}/jobs", json=job, headers=_as(MEMBER_SUB))
    assert queued.status_code == 201, queued.text
    spec = client.get(f"/api/v1/jobs/{queued.json()['id']}", headers=_as(MEMBER_SUB)).json()["spec"]
    assert spec["definition"] == str(definition.id) and spec["image"] is None
    assert client.post(f"{base}/jobs", json=spec, headers=_as(MEMBER_SUB)).status_code == 201

    for wrong in ({"definition": 9}, {"definition": True}, {"definition": "x"}, {"image": "ubuntu"}):
        answer = client.post(f"{base}/jobs", json={**job, **wrong}, headers=_as(MEMBER_SUB))
        assert answer.status_code == 422 and "definition" in answer.json()["fields"], wrong


def test_the_worker_checks_an_upload(client: TestClient, login_as, definition, store, db_session, monkeypatch) -> None:
    _approve(client, login_as, definition)
    _build(client, store, _start(client, login_as, definition))
    build = db_session.scalar(sa.select(DefinitionBuild))
    store.put_bytes(definition_build.key_for(build), SIF)
    monkeypatch.setattr(worker_app, "get_sessionmaker", lambda: lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)
    worker_app.definition_builds(0)
    assert build.state == "uploaded"
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)
    worker_app.definition_builds(0)
    assert build.ready and build.sif_sha256 == hashlib.sha256(SIF).hexdigest()


@pytest.mark.parametrize(
    ("address", "blocked"),
    [
        ("10.0.0.1", True),
        ("169.254.169.254", True),
        ("100.64.0.1", True),
        ("168.63.129.16", True),
        ("fd00::1", True),
        ("::ffff:10.0.0.1", True),
        ("8.8.8.8", False),
        ("2606:4700::1111", False),
    ],
)
def test_the_script_knows_a_private_address(address, blocked) -> None:
    assert build_machine.is_blocked(address) is blocked


def test_run_again_on_a_revoked_version_is_refused(
    client: TestClient, login_as, definition, store, db_session, project, monkeypatch
) -> None:
    _ready(client, login_as, db_session, store, definition)
    login_as(MEMBER_SUB)
    new, jobs = f"/projects/{project.id}/compute/new", f"/projects/{project.id}/compute"
    data = {**FORM, "provider": "cloud", "definition": str(definition.id)}
    assert _post(client, new, jobs, **data).status_code == 303
    job = db_session.scalar(sa.select(ComputeJob))
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/revoke", reason="bad base")

    login_as(MEMBER_SUB)
    selected = f'<option value="{definition.id}" selected>'
    assert selected in client.get(f"{new}?from={job.id}").text
    for action in ({}, {"action": "estimate"}):
        refused = _post(client, new, jobs, **data, **action)
        assert refused.status_code == 422 and "isn&#39;t approved" in refused.text and selected in refused.text
    body = {key: value for key, value in JOB.items() if key != "image"} | {"provider": "cloud", "definition": 1}
    estimate = client.post(f"/api/v1/projects/{project.id}/jobs/estimate", json=body, headers=_as(MEMBER_SUB))
    assert estimate.status_code == 422 and "definition" in estimate.json()["fields"]
    monkeypatch.setattr(get_settings(), "compute_definition_files", False)
    assert selected in client.get(f"{new}?from={job.id}").text
    assert _post(client, new, jobs, **data).status_code == 422
    assert len(db_session.scalars(sa.select(ComputeJob)).all()) == 1


def test_an_admin_on_the_team_gets_no_ticket(client: TestClient, login_as, approved_project, db_session, store) -> None:
    admin = login_as(ADMIN_SUB)
    project = approved_project(admin, login_as(REVIEWER_SUB))
    db_session.commit()
    login_as(ADMIN_SUB)
    definition = definition_files.submit(
        db_session, actor_for(admin), project=project, content=TEXT, now=datetime.now(UTC)
    )
    db_session.commit()
    _approve(client, login_as, definition)
    login_as(ADMIN_SUB)
    page = client.get(_url(definition)).text
    assert "Start a build" not in page
    assert _post(client, _url(definition), f"{_url(definition)}/builds/start").status_code == 403
    assert db_session.scalar(sa.select(DefinitionBuild)) is None


def test_a_version_that_a_newer_rule_refuses_can_still_be_revoked(
    client: TestClient, login_as, definition, db_session
) -> None:
    _approve(client, login_as, definition)
    definition.content = TEXT + "    " + "x" * 2000 + "\n"  # as a rule from before the line limit would leave it
    db_session.commit()
    login_as(REVIEWER_SUB)
    page = client.get(_url(definition))
    assert page.status_code == 200 and "Revoke</button>" in page.text
    login_as(ADMIN_SUB)
    answer = _post(client, _url(definition), f"{_url(definition)}/builds/start")
    assert answer.status_code == 303 and "refuse this text today" in client.get(_url(definition)).text


# -- Builds that Krater does itself -----------------------------------------------------------------------------------


@pytest.fixture
def task(monkeypatch, db_session) -> None:
    """The worker's tasks run in the test's own session."""
    monkeypatch.setattr(worker_app, "get_sessionmaker", lambda: lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)


@pytest.fixture
def auto(monkeypatch, task):
    monkeypatch.setattr(get_settings(), "compute_definition_builder", "azure")
    monkeypatch.setattr("krater.worker.app.get_compute_store", lambda: FakeObjectStore())


class _Azure:
    def __init__(self) -> None:
        self.fake = FakeAzure()
        self.machines = AzureBuildMachines(self.fake.client(), prefix="build-krater-test-")

    def ticket(self, build) -> str:
        """The one on the build's machine."""
        self.fake.settle()
        script = base64.b64decode(self.fake.vm(build.builder_ref).custom_data).decode()
        return re.search(r"KRATER_TICKET_END'\n(\S+)\n", script)[1]


@pytest.fixture
def azure(monkeypatch, auto) -> _Azure:
    found = _Azure()
    monkeypatch.setattr("krater.worker.app.providers.build_machines", lambda settings: found.machines)
    return found


def test_an_admins_approval_starts_the_build_and_the_page_follows_it(
    client: TestClient, login_as, definition, store, db_session, auto, azure
) -> None:
    login_as(ADMIN_SUB)
    page = client.get(_url(definition)).text
    assert "When you approve it, Krater also builds it" in page
    assert _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it").status_code == 303
    page = client.get(_url(definition)).text
    assert "A build is waiting to start" in page and "within a few minutes" in page and "Start a build" not in page

    worker_app.definition_build_machines(0)
    db_session.expire_all()
    (build,) = definition.builds
    ticket = azure.ticket(build)
    page = client.get(_url(definition)).text
    assert "Starting the machine." in page and "ticket ends" not in page and ticket not in page
    headers = {"Authorization": f"Bearer {ticket}"}
    assert client.post("/build/v1/progress", headers=headers, json={"stage": "building"}).json() == {"ok": True}
    login_as(MEMBER_SUB)  # the team sees it too
    page = client.get(_url(definition)).text
    assert "Building." in page and "Cancel the open build" not in page

    _build(client, store, ticket)
    assert client.post("/build/v1/progress", headers=headers, json={"stage": "building"}).status_code == 403
    worker_app.definition_build_machines(0)
    azure.fake.settle()
    assert azure.fake.groups == {}


def test_a_machines_failure_is_on_the_page_in_kraters_words(
    client: TestClient, login_as, definition, store, db_session, auto, azure
) -> None:
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it")
    worker_app.definition_build_machines(0)
    db_session.expire_all()
    headers = {"Authorization": f"Bearer {azure.ticket(definition.builds[0])}"}

    assert client.post("/build/v1/progress", json={"failed": "build"}).status_code == 403
    assert client.post("/build/v1/progress", headers=headers, json={"failed": "<b>ha</b>"}).status_code == 422
    assert client.post("/build/v1/progress", headers=headers, json={"failed": "build"}).status_code == 200

    page = client.get(_url(definition)).text
    assert "Apptainer couldn&#39;t build the file" in page and "Start a build" in page


def test_the_button_has_krater_build_it_and_shows_no_ticket(
    client: TestClient, login_as, definition, store, db_session, auto
) -> None:
    _approve(client, login_as, definition)
    assert "Krater does the rest" in client.get(_url(definition)).text
    assert _post(client, _url(definition), f"{_url(definition)}/builds/start").status_code == 403
    login_as(ADMIN_SUB)
    answer = _post(client, _url(definition), f"{_url(definition)}/builds/start")
    assert answer.status_code == 303 and definition.build_wanted_at is not None
    assert "Krater starts the build within a few minutes" in client.get(_url(definition)).text
    assert "building" in client.get(f"/projects/{definition.project_id}/definitions").text

    login_as(REVIEWER_SUB)
    assert "stop-waiting" not in client.get(_url(definition)).text
    assert _post(client, _url(definition), f"{_url(definition)}/builds/stop-waiting").status_code == 403
    login_as(ADMIN_SUB)
    assert _post(client, _url(definition), f"{_url(definition)}/builds/stop-waiting").status_code == 303
    assert definition.build_wanted_at is None
    assert _post(client, _url(definition), f"{_url(definition)}/builds/stop-waiting").status_code == 303
    assert "No build of this version is waiting" in client.get(_url(definition)).text


def test_a_build_that_cant_start_says_why(
    client: TestClient, login_as, definition, store, db_session, auto, monkeypatch, azure
) -> None:
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 0)
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it")
    worker_app.definition_build_machines(0)
    db_session.expire_all()

    assert "know how big the storage for images is" in client.get(_url(definition)).text
    assert azure.fake.groups == {}


def test_a_waiting_build_becomes_the_admins_own_once_krater_builds_by_hand_again(
    client: TestClient, login_as, definition, store, db_session, auto, monkeypatch
) -> None:
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it")
    db_session.expire_all()
    assert definition.build_wanted_at is not None
    monkeypatch.setattr(get_settings(), "compute_definition_builder", "by_hand")
    base = f"/api/v1/projects/{definition.project_id}"
    [row] = client.get(f"{base}/definitions", headers=_as(ADMIN_SUB)).json()["definitions"]
    page = client.get(_url(definition)).text
    assert row["building"] is False and "Not built yet" in page and "waiting to start" not in page

    _start(client, login_as, definition)
    db_session.expire_all()
    assert definition.build_wanted_at is None and [build.auto for build in definition.builds] == [False]


def test_the_task_without_build_machines_tells_the_page_and_the_admins(
    client: TestClient, login_as, definition, store, db_session, auto, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "azure_mode", "live")
    worker_app.definition_build_machines(0)
    alert = db_session.get(OpsAlert, "build_machines")
    assert alert is None, alert.message  # nothing waits for one
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it")
    worker_app.definition_build_machines(0)
    db_session.expire_all()

    assert "build machines aren&#39;t set up" in client.get(_url(definition)).text
    assert db_session.get(OpsAlert, "build_machines").failures == 1


@pytest.mark.parametrize("builder", ["azure", "by_hand"])
@pytest.mark.parametrize("ended", [False, True], ids=["still building", "already failed"])
def test_admins_hear_of_a_machine_that_krater_can_no_longer_delete(
    client: TestClient, login_as, definition, store, db_session, auto, azure, monkeypatch, builder, ended
) -> None:
    login_as(ADMIN_SUB)
    _post(client, _url(definition), f"{_url(definition)}/approve", reason="read it")
    worker_app.definition_build_machines(0)
    db_session.expire_all()
    if ended:
        definition_build.fail(definition.builds[0], "x", builder=definition_build.get_builder(), now=datetime.now(UTC))
        db_session.commit()
    assert db_session.get(OpsAlert, "build_machines") is None

    monkeypatch.setattr(get_settings(), "compute_definition_builder", builder)
    monkeypatch.setattr("krater.worker.app.providers.build_machines", lambda settings: None)  # the credentials went
    worker_app.definition_build_machines(0)
    db_session.expire_all()
    alert = db_session.get(OpsAlert, "build_machines")
    assert alert.failures == 1 and "delete 1 build machine(s)" in alert.message


def test_the_task_reports_a_provider_that_doesnt_answer(
    client: TestClient, login_as, definition, store, db_session, auto, azure
) -> None:
    azure.fake.throttle()
    worker_app.definition_build_machines(0)
    db_session.expire_all()
    assert "Azure rate-limited" in db_session.get(OpsAlert, "build_machines").message


def test_the_task_does_nothing_by_hand(db_session, monkeypatch, task) -> None:
    monkeypatch.setattr("krater.worker.app.auto_build.run", lambda *a, **k: pytest.fail("ran"))
    worker_app.definition_build_machines(0)
    assert db_session.get(OpsAlert, "build_machines") is None
