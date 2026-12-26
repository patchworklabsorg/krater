"""The CLI's API (`/api/v1/`): bearer tokens from the CLI's Weave app only, JSON in and out."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeOutbid,
)
from krater.registry import FakeRegistry, get_registry
from krater.services import project_secrets
from krater.weave import StubWeaveClient
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB

JOB = {
    "name": "train",
    "image": "ghcr.io/alice/train:v3",
    "command": "python train.py",
    "gpu_names": ["RTX 3060"],
    "disk_gb": 32,
    "target_usd_per_hour": "0.07",
    "max_usd_per_hour": "0.10",
    "max_runtime_minutes": 60,
}


@pytest.fixture(autouse=True)
def cli_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")


@pytest.fixture
def project(login_as, approved_project):
    member = login_as(MEMBER_SUB)
    reviewer = login_as(REVIEWER_SUB)
    return approved_project(member, reviewer)


def _as(sub: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {StubWeaveClient.cli_token_for(sub)}"}


def test_cli_config_says_how_to_sign_in(client: TestClient) -> None:
    config = client.get("/api/v1/cli-config").json()

    assert config["client_id"] == "krater-cli-app"
    assert config["redirect_uri"] == "urn:ietf:wg:oauth:2.0:oob"


def test_the_api_is_off_without_the_cli_app_or_compute(client: TestClient, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "")
    assert client.get("/api/v1/cli-config").status_code == 404
    monkeypatch.setattr(get_settings(), "weave_cli_client_id", "krater-cli-app")
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    assert client.get("/api/v1/me", headers=_as(MEMBER_SUB)).status_code == 404


def test_no_token_or_a_bad_one_is_a_json_401(client: TestClient, login_as) -> None:
    login_as(MEMBER_SUB)  # a browser session cookie is not enough

    missing = client.get("/api/v1/me")
    wrong = client.get("/api/v1/me", headers={"Authorization": "Bearer someone-elses-token"})

    assert missing.status_code == 401 and "krater login" in missing.json()["error"]
    assert wrong.status_code == 401 and wrong.headers["www-authenticate"].startswith("Bearer")


def test_a_weave_user_who_never_signed_in_to_krater_is_asked_to(client: TestClient) -> None:
    response = client.get("/api/v1/me", headers=_as(MEMBER_SUB))

    assert response.status_code == 403 and "browser" in response.json()["error"]


def test_a_body_that_isnt_an_object_is_refused(client: TestClient, project) -> None:
    for body in (b"{", b"[1]", b"[" * 1_000_000):  # the last is too deep for Python to read
        response = client.post(f"/api/v1/projects/{project.id}/jobs", content=body, headers=_as(MEMBER_SUB))
        assert response.status_code == 400, response.text


def test_a_member_sees_their_projects_and_queues_a_job(client: TestClient, project, db_session) -> None:
    me = client.get("/api/v1/me", headers=_as(MEMBER_SUB)).json()
    assert me["member"] is True

    projects = client.get("/api/v1/projects", headers=_as(MEMBER_SUB)).json()["projects"]
    assert [p["id"] for p in projects] == [str(project.id)] and projects[0]["can_launch"]

    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))

    assert response.status_code == 201, response.text
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert response.json()["id"] == str(job.id) and job.state is ComputeJobState.QUEUED
    assert (job.target_microusd, job.max_microusd) == (70_000, 100_000)
    listed = client.get(f"/api/v1/projects/{project.id}/jobs", headers=_as(MEMBER_SUB)).json()["jobs"]
    assert listed[0]["target_usd_per_hour"] == "0.0700"
    detail = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()
    assert detail["events"][0]["kind"] == "queued" and detail["machine"] is None


def test_a_stopped_box_says_what_it_costs_now_when_it_is_destroyed_and_when_it_was_saved(
    client: TestClient, project, db_session
) -> None:
    client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))
    job = db_session.scalars(sa.select(ComputeJob)).one()
    job.kind, job.command, job.state = ComputeJobKind.BOX, None, ComputeJobState.STOPPED
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label="krater-job-x-1",
            provider_instance_id=123,
            state=ComputeInstanceState.STOPPED,
            provider_offer_id="1",
            gpu_name="RTX 3060",
            interruptible=True,
            gpu_microusd=55_000,
            disk_microusd=8_767,
            stopped_at=datetime(2026, 11, 13, 9, 30, tzinfo=UTC),
            last_synced_at=datetime(2026, 11, 13, 9, 29, tzinfo=UTC),
        )
    )
    db_session.flush()

    detail = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()

    assert detail["machine"]["usd_per_hour"] == "0.0638"  # what it costs running, as before
    assert detail["machine"]["usd_per_hour_now"] == "0.0088"  # stopped: the disk only
    assert detail["box"] == {
        "destroy_at": "2026-11-14T09:30:00+00:00",
        "destroy_after_hours": 24,
        "workspace_saved_at": "2026-11-13T09:29:00+00:00",
        "workspace_save_minutes": 10,
        "workspace_files": None,
        "workspace_bytes": None,
        "save_trouble": None,
    }


def test_a_job_has_no_box_details(client: TestClient, project, db_session) -> None:
    client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))
    job = db_session.scalars(sa.select(ComputeJob)).one()

    assert "box" not in client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()


def test_an_estimate_starts_a_live_price_check_the_cli_can_poll(
    client: TestClient, project, db_session, monkeypatch
) -> None:
    from krater.web import live_quote

    kicked: list[str] = []
    monkeypatch.setattr(live_quote, "kick_live_quote", kicked.append)

    estimate = client.post(f"/api/v1/projects/{project.id}/jobs/estimate", json=JOB, headers=_as(MEMBER_SUB))

    assert estimate.status_code == 200, estimate.text
    live = estimate.json()["live"]
    assert live["status"] == "checking" and kicked == [live["key"]]
    assert live["poll"] == f"/projects/{project.id}/jobs/quotes/{live['key']}"
    polled = client.get(f"/api/v1{live['poll']}", headers=_as(MEMBER_SUB))
    assert polled.status_code == 200 and polled.json()["status"] == "checking"
    assert client.get(f"/api/v1{live['poll']}", headers=_as(OTHER_MEMBER_SUB)).status_code == 403
    assert client.get(f"/api/v1/projects/{project.id}/jobs/quotes/nope", headers=_as(MEMBER_SUB)).status_code == 404


def test_a_jobs_events_are_listed_in_the_order_they_happened(client: TestClient, project, db_session) -> None:
    """Production, 2026-11-13: a scheduler pass stamps its events with the time it began, which was before the job was
    queued, and its events shared one time: the page showed "Queued" after the first rental and "Rented" before
    "Renting"."""
    assert client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB)).status_code == 201
    job = db_session.scalars(sa.select(ComputeJob)).one()
    queued_at = db_session.scalars(sa.select(ComputeEvent.at).where(ComputeEvent.job_id == job.id)).one()
    pass_began = queued_at.replace(second=0, microsecond=0) - timedelta(seconds=1)
    for kind in ("renting", "unavailable", "renting_again", "rented"):
        db_session.add(ComputeEvent(job_id=job.id, kind=kind, message=kind, payload={}, at=pass_began))
        db_session.flush()

    events = client.get(f"/api/v1/jobs/{job.id}", headers=_as(MEMBER_SUB)).json()["events"]

    assert [event["kind"] for event in events] == ["rented", "renting_again", "unavailable", "renting", "queued"]


def test_an_image_its_registry_refuses_gets_a_field_error(client: TestClient, project, db_session) -> None:
    registry = FakeRegistry()
    registry.missing.add("ghcr.io/you/train:v1.")
    client.app.dependency_overrides[get_registry] = lambda: registry
    body = {**JOB, "image": "ghcr.io/you/train:v1."}

    # The estimate first: a refused submit rolls back the test's session, project and all.
    estimate = client.post(f"/api/v1/projects/{project.id}/jobs/estimate", json=body, headers=_as(MEMBER_SUB))
    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=body, headers=_as(MEMBER_SUB))

    assert response.status_code == 422 and estimate.status_code == 422
    assert "can't be pulled: ghcr.io has no you/train:v1.." in response.json()["fields"]["image"]
    assert db_session.scalars(sa.select(ComputeJob)).all() == []


def test_a_bad_job_gets_field_errors(client: TestClient, project) -> None:
    response = client.post(
        f"/api/v1/projects/{project.id}/jobs",
        json={**JOB, "target_usd_per_hour": "0.20", "max_usd_per_hour": "0.10"},
        headers=_as(MEMBER_SUB),
    )

    assert response.status_code == 422 and response.json()["fields"]


def test_a_member_places_a_limit_order(client: TestClient, project, db_session) -> None:
    order = {k: v for k, v in JOB.items() if not k.endswith("_usd_per_hour")} | {"limit_usd_per_hour": "0.08"}

    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=order, headers=_as(MEMBER_SUB))

    assert response.status_code == 201, response.text
    assert response.json()["limit_order"] is True and response.json()["on_outbid"] == "hold"
    job = db_session.scalars(sa.select(ComputeJob)).one()
    assert (job.target_microusd, job.max_microusd, job.on_outbid) == (80_000, 80_000, ComputeOutbid.HOLD)


def test_a_limit_and_a_target_together_are_refused(client: TestClient, project) -> None:
    response = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "limit_usd_per_hour": "0.08"}, headers=_as(MEMBER_SUB)
    )

    assert response.status_code == 422 and "limit_usd_per_hour" in response.json()["fields"]


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"max_usd_per_hour": "NaN"}, "max_usd_per_hour"),
        ({"target_usd_per_hour": "Infinity"}, "target_usd_per_hour"),
        ({"command": ["sleep", "1"]}, "command"),
        ({"gpu_names": ["RTX 3060"] * 51}, "gpu_names"),
    ],
)
def test_malformed_job_fields_are_refused_not_a_500(client: TestClient, project, change, field) -> None:
    response = client.post(f"/api/v1/projects/{project.id}/jobs", json={**JOB, **change}, headers=_as(MEMBER_SUB))

    assert response.status_code == 422 and field in response.json()["fields"]


def test_an_unknown_choice_names_its_field(client: TestClient, project) -> None:
    response = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**JOB, "on_outbid": "panic"}, headers=_as(MEMBER_SUB)
    )

    assert response.status_code == 422
    assert response.json()["fields"] == {"on_outbid": "Choose one of: move, hold."}


def test_a_member_cancels_their_job(client: TestClient, project) -> None:
    job = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB)).json()

    response = client.post(f"/api/v1/jobs/{job['id']}/cancel", headers=_as(MEMBER_SUB))

    assert response.status_code == 200 and response.json()["state"] == "cancelled"


def test_outsiders_see_no_project_and_reviewers_cannot_launch(client: TestClient, project, login_as) -> None:
    login_as(OTHER_MEMBER_SUB)

    assert client.get(f"/api/v1/projects/{project.id}/jobs", headers=_as(OTHER_MEMBER_SUB)).status_code == 404
    assert client.get(f"/api/v1/projects/{project.id}/jobs", headers=_as(REVIEWER_SUB)).status_code == 200
    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(REVIEWER_SUB))
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "projects/{project}/inputs/upload", {"name": "data.tar", "size": 1}),
        ("POST", "projects/{project}/inputs/complete", {"name": "data.tar", "upload_id": "u"}),
        ("DELETE", "projects/{project}/inputs/data.tar", None),
        ("GET", "projects/{project}/files", None),
        ("GET", "projects/{project}/workspaces/{nothing}/files", None),
        ("DELETE", "projects/{project}/workspaces/{nothing}", None),
        ("POST", "projects/{project}/updates", {"body": "It works."}),
        ("POST", "projects/{project}/definitions", {"content": "Bootstrap: docker"}),
        ("PUT", "projects/{project}/secrets/HF_TOKEN", {"value": "hf_x"}),
        ("DELETE", "projects/{project}/secrets/HF_TOKEN", None),
        ("GET", "jobs/{job}/logs", None),
        ("GET", "jobs/{job}/files", None),
    ],
)
def test_someone_outside_the_team_is_refused_with_the_reason(
    client: TestClient, project, login_as, monkeypatch, method, path, body
) -> None:
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 100)
    login_as(REVIEWER_SUB)
    job = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB)).json()
    url = "/api/v1/" + path.format(project=project.id, job=job["id"], nothing=uuid.uuid4())

    refused = client.request(method, url, json=body, headers=_as(REVIEWER_SUB))

    assert refused.status_code == 403
    assert list(refused.json()) == ["error"] and "team" in refused.json()["error"]


@pytest.mark.parametrize("path", ["workspaces/7b0c7a5e-3c1f-4c53-9d0b-3d5f7f0c1a11", "secrets/HF_TOKEN"])
def test_deleting_what_isnt_there_is_a_json_404(client: TestClient, project, path) -> None:
    missing = client.delete(f"/api/v1/projects/{project.id}/{path}", headers=_as(MEMBER_SUB))

    assert missing.status_code == 404
    assert list(missing.json()) == ["error"]


def test_a_member_locked_in_weave_is_refused_at_once(client: TestClient, project, weave_stub) -> None:
    weave_stub.set_active(MEMBER_SUB, False)

    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB))

    # Weave stops honouring a locked account's CLI token, so the request never reaches the directory check.
    assert response.status_code == 401


def test_secrets_can_be_set_and_listed_but_never_read_back(client: TestClient, project, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "project_secrets_key", Fernet.generate_key().decode())
    url = f"/api/v1/projects/{project.id}/secrets"

    assert client.put(f"{url}/HF_TOKEN", json={"value": "hf_abc"}, headers=_as(MEMBER_SUB)).status_code == 200
    listing = client.get(url, headers=_as(MEMBER_SUB))
    assert listing.json()["secrets"][0]["name"] == "HF_TOKEN" and "hf_abc" not in listing.text
    assert client.put(f"{url}/HF_TOKEN", json={"value": "x"}, headers=_as(REVIEWER_SUB)).status_code == 403
    bad = client.put(f"{url}/KRATER_X", json={"value": "x"}, headers=_as(MEMBER_SUB))
    assert bad.status_code == 422
    assert client.delete(f"{url}/HF_TOKEN", headers=_as(MEMBER_SUB)).status_code == 200
    assert project_secrets.list_secrets(project._sa_instance_state.session, project) == []


def test_prices_list_the_newest_samples(client: TestClient, project, login_as) -> None:
    login_as(ADMIN_SUB)

    response = client.get("/api/v1/prices", headers=_as(ADMIN_SUB))

    assert response.status_code == 200 and response.json() == {"prices": []}


def test_unknown_routes_under_the_api_are_json(client: TestClient) -> None:
    response = client.get("/api/v1/nothing-here", headers={"accept": "text/html"})

    assert response.status_code == 404 and response.json()["error"]


def test_a_member_reads_a_jobs_output_and_lists_its_files(client: TestClient, project, monkeypatch) -> None:
    from krater.storage.fake import FakeObjectStore

    store = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.api.get_compute_store", lambda: store)
    job = client.post(f"/api/v1/projects/{project.id}/jobs", json=JOB, headers=_as(MEMBER_SUB)).json()
    prefix = f"projects/{project.id}/jobs/{job['id']}"
    store.put(f"{prefix}/logs/attempt-1.log", content_type="", size_bytes=6, content=b"hello\n")
    store.put(f"{prefix}/outputs/score.txt", content_type="", size_bytes=5, content=b"0.93\n")

    logs = client.get(f"/api/v1/jobs/{job['id']}/logs", headers=_as(MEMBER_SUB)).json()
    files = client.get(f"/api/v1/jobs/{job['id']}/files", headers=_as(MEMBER_SUB)).json()["files"]
    refused = client.get(f"/api/v1/jobs/{job['id']}/files", headers=_as(REVIEWER_SUB))

    said = {"attempt": 1, "text": "hello\n", "size_bytes": 6, "truncated": False}
    assert logs == {**said, "latest_attempt": None, "preparing": None}
    assert [(f["area"], f["name"], f["size_bytes"]) for f in files] == [
        ("outputs", "score.txt", 5),
        ("logs", "attempt-1.log", 6),
    ]
    assert all("expires=900" in f["url"] for f in files)
    assert refused.status_code == 403


def test_a_costly_transfer_estimate_asks_for_confirmation(client: TestClient, project, db_session) -> None:
    db_session.commit()  # the refusal rolls the request back, which mustn't take the test's project with it
    order = {**JOB, "data_in_gb": 100_000}

    asked = client.post(f"/api/v1/projects/{project.id}/jobs", json=order, headers=_as(MEMBER_SUB))

    assert asked.status_code == 409
    assert asked.json()["confirm"] == "confirm_transfer_cost"
    assert "could cost up to $2,000.00" in asked.json()["error"]
    assert db_session.scalars(sa.select(ComputeJob)).all() == []

    queued = client.post(
        f"/api/v1/projects/{project.id}/jobs", json={**order, "confirm_transfer_cost": True}, headers=_as(MEMBER_SUB)
    )

    assert queued.status_code == 201, queued.text
    assert queued.json()["data_in_gb"] == 100_000 and queued.json()["data_out_gb"] is None


def test_a_limit_on_demand_has_nothing_to_hold(client: TestClient, project) -> None:
    order = {k: v for k, v in JOB.items() if not k.endswith("_usd_per_hour")}
    order |= {"limit_usd_per_hour": "0.08", "interruptible": False}

    response = client.post(f"/api/v1/projects/{project.id}/jobs", json=order, headers=_as(MEMBER_SUB))

    assert response.status_code == 201, response.text
    assert response.json()["on_outbid"] == "move"
