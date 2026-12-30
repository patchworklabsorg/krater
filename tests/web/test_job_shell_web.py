"""Shells in running jobs in the API, on the job's page and on the admin pages (`krater.compute.job_shell`)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.compute import job_shell, runner_api
from krater.config import get_settings
from krater.models import (
    AuditEvent,
    ComputeCluster,
    ComputeClusterState,
    ComputeEscalation,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeProviderSettings,
    ComputeShellSession,
    User,
    UserSshKey,
)
from krater.partner import shells
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB
from tests.web.test_api import _as
from tests.web.test_definitions_web import _post

HOST_KEY = "ssh-ed25519 " + "A" * 68
TOKEN = "runner-token-for-tests"


@pytest.fixture(autouse=True)
def on(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "compute_mode", "off")
    monkeypatch.setattr(settings, "compute_providers", ["vast", "partner"])
    monkeypatch.setattr(settings, "weave_cli_client_id", "krater-cli-app")
    monkeypatch.setattr(shells, "agreed", lambda session, instance: True)
    monkeypatch.setattr(shells, "proven", lambda session, instance: True)


@pytest.fixture
def project(login_as, approved_project, db_session):
    found = approved_project(login_as(MEMBER_SUB), login_as(REVIEWER_SUB))
    login_as(ADMIN_SUB)
    login_as(OTHER_MEMBER_SUB)
    for sub in (MEMBER_SUB, ADMIN_SUB, OTHER_MEMBER_SUB):
        user = db_session.scalars(sa.select(User).where(User.weave_sub == sub)).one()
        key = {"name": "k", "key_type": "ssh-ed25519", "key_base64": sub, "fingerprint": f"SHA256:{sub}"}
        db_session.add(UserSshKey(user_id=user.id, **key))
    db_session.commit()
    return found


def _row(db_session, project, *, name="train", cluster=None, number=None, token=TOKEN) -> ComputeJob:
    now = datetime.now(UTC)
    job = ComputeJob(
        project_id=project.id,
        submitter_id=project.submitter_id,
        kind=ComputeJobKind.JOB,
        name=name,
        provider="partner",
        image="ghcr.io/alice/train:v3",
        command="python train.py",
        gpu_names=["RTX 3090"],
        disk_gb=32,
        target_microusd=1,
        max_microusd=1,
        max_wait_minutes=60,
        on_max_wait=ComputeEscalation.KEEP_WAITING,
        max_runtime_minutes=60,
        state=ComputeJobState.RUNNING,
        queued_at=now,
        cluster_id=cluster,
        cluster_number=number,
    )
    db_session.add(job)
    db_session.flush()
    db_session.add(
        ComputeInstance(
            job_id=job.id,
            attempt=1,
            label=f"krater-{job.id}-1",
            provider="partner",
            state=ComputeInstanceState.RUNNING,
            provider_offer_id="1",
            gpu_name="RTX 3090",
            interruptible=True,
            gpu_microusd=1,
            disk_microusd=0,
            runner_token_hash=runner_api.hash_token(token),
            shell_offered=True,
            last_heartbeat_at=now,
            last_heartbeat={"shell": {"ready": True, "host_key": HOST_KEY}},
        )
    )
    db_session.flush()
    return job


@pytest.fixture
def job(db_session, project) -> ComputeJob:
    db_session.add(ComputeProviderSettings(provider="partner", shells=True))
    found = _row(db_session, project)
    db_session.commit()
    return found


def _open(client, job, sub=MEMBER_SUB, **body):
    return client.post(f"/api/v1/jobs/{job.id}/shell", headers=_as(sub), json=body)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_a_shell_from_the_api_to_its_end(client: TestClient, db_session, job) -> None:
    answer = _open(client, job)
    assert answer.status_code == 201 and answer.headers["cache-control"] == "no-store"
    opened = answer.json()
    assert (opened["host_key"], opened["machine"], opened["machines"]) == (HOST_KEY, None, 1)
    assert (opened["minutes"], opened["idle_minutes"], opened["as_admin"]) == (60, 10, False)

    runner = {"headers": _bearer(TOKEN)}
    beat = {"shell": {"ready": True, "host_key": HOST_KEY}}
    session = client.post("/runner/v1/heartbeat", json=beat, **runner).json()["shell"]["session"]
    assert session["id"] == opened["session"] and session["keys"] == [f"ssh-ed25519 {MEMBER_SUB}"]
    for side, ticket in (("member", opened["ticket"]), ("runner", session["ticket"])):
        met = client.post("/shell/v1/accept", json={"side": side}, headers=_bearer(ticket))
        assert met.status_code == 200 and met.json()["session"] == opened["session"]
        again = client.post("/shell/v1/accept", json={"side": side}, headers=_bearer(ticket))
        assert again.status_code == 403
    said = {"session": session["id"], "reason": "logout", "bytes_in": 5, "bytes_out": 6}
    assert client.post("/runner/v1/shell/ended", json=said, **runner).json() == {"ok": True}
    row = db_session.scalars(sa.select(ComputeShellSession)).one()
    assert (row.end_reason, row.bytes_in, row.bytes_out) == ("logout", 5, 6)
    assert client.post("/runner/v1/heartbeat", json=beat, **runner).json()["shell"] == {"session": None}


def test_the_gateway_gets_nothing_without_a_ticket(client: TestClient, job) -> None:
    for headers in ({}, _bearer("x"), _bearer(TOKEN)):
        assert client.post("/shell/v1/accept", json={"side": "member"}, headers=headers).status_code == 403
    assert client.post("/shell/v1/accept", content=b"[", headers=_bearer("x")).status_code == 403


def test_a_refusal_is_kept(client: TestClient, db_session, job) -> None:
    # A reviewer sees the job, and may not enter it. Another member doesn't even see it.
    assert _open(client, job, REVIEWER_SUB).status_code == 403
    assert _open(client, job, OTHER_MEMBER_SUB).status_code == 404
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == job_shell.AUDIT_REFUSED))
    assert event.actor_sub == REVIEWER_SUB and event.payload == {"job_id": str(job.id)}
    assert db_session.scalars(sa.select(ComputeShellSession)).all() == []


def test_an_admin_needs_a_reason_and_wrong_input_is_named(client: TestClient, job) -> None:
    refused = _open(client, job, ADMIN_SUB)
    assert refused.status_code == 422 and refused.json()["error"] == job_shell.NO_REASON
    assert _open(client, job, machine=2).json()["error"] == "The job runs on one machine."
    assert _open(client, job, machine="1").status_code == 422
    assert _open(client, job, ADMIN_SUB, reason=["x"]).status_code == 422
    assert _open(client, job, ADMIN_SUB, reason="It hangs.").json()["as_admin"] is True


def test_the_channel_hears_of_an_admins_shell_and_not_of_the_teams(client, db_session, job, monkeypatch) -> None:
    told: list[dict] = []
    monkeypatch.setattr("krater.worker.app.slack_post_admin_override.defer", lambda **sent: told.append(sent))
    assert _open(client, job).status_code == 201
    end = f"/api/v1/jobs/{job.id}/end-shell"
    assert client.post(end, headers=_as(ADMIN_SUB)).status_code == 422  # it is the member's, so it takes a reason
    assert client.post(end, headers=_as(MEMBER_SUB)).status_code == 200
    assert told == []
    assert _open(client, job, ADMIN_SUB, reason="It hangs.").status_code == 201
    assert client.post(end, headers=_as(ADMIN_SUB)).status_code == 200  # their own
    [sent] = told
    assert (sent["action"], sent["reason"]) == ("compute_job_shell", "It hangs.")
    assert sent["extra"].startswith("Opened a shell in train.")


def test_on_several_machines_it_opens_on_the_first_or_the_one_named(
    client: TestClient, db_session, project, job
) -> None:
    cluster = ComputeCluster(
        project_id=project.id,
        submitter_id=project.submitter_id,
        provider="partner",
        name="big",
        machines=2,
        state=ComputeClusterState.RUNNING,
    )
    db_session.add(cluster)
    db_session.flush()
    first, second = (_row(db_session, project, cluster=cluster.id, number=n, token=f"t{n}") for n in (1, 2))
    db_session.commit()
    assert _open(client, second).json()["machine"] == 1  # whichever machine's id it has
    opened = _open(client, first, machine=2).json()
    assert (opened["machine"], opened["machines"]) == (2, 2)
    assert "numbered from 1 to 2" in _open(client, first, machine=3).json()["error"]
    # One for the whole job.
    assert _open(client, first, ADMIN_SUB, reason="Look.").status_code == 409


def test_an_old_agent_is_named_and_nothing_is_offered(client, login_as, project, job, monkeypatch) -> None:
    url, page = f"/api/v1/jobs/{job.id}", f"/projects/{project.id}/compute/{job.id}"
    login_as(MEMBER_SUB)
    assert client.get(url, headers=_as(MEMBER_SUB)).json()["shell"] == {"ready": True, "why_not": None}
    assert "krater ssh" in client.get(page).text
    monkeypatch.setattr(shells, "proven", lambda session, instance: None)
    shown = client.get(url, headers=_as(MEMBER_SUB)).json()["shell"]
    assert shown["ready"] is False and "agent, Krater's program there, is too old" in shown["why_not"]
    refused = _open(client, job)
    assert (refused.status_code, refused.json()["error"]) == (409, shown["why_not"])
    text = client.get(page).text
    assert "is too old for a shell" in text and "krater ssh" not in text


def test_a_job_where_none_ever_has_a_shell_says_nothing_of_it(client, login_as, db_session, project, job) -> None:
    job.provider = "vast"
    db_session.commit()
    login_as(MEMBER_SUB)
    assert 'id="shell"' not in client.get(f"/projects/{project.id}/compute/{job.id}").text
    assert _open(client, job).json()["error"] == "Jobs have no shell there."


def test_the_page_shows_who_was_there_and_ends_a_session(client, login_as, db_session, project, job) -> None:
    page = f"/projects/{project.id}/compute/{job.id}"
    login_as(MEMBER_SUB)
    assert f"krater ssh {job.id}" in client.get(page).text
    assert _open(client, job, ADMIN_SUB, reason="<b>It hangs.</b>").status_code == 201
    text = client.get(page).text
    assert "(admin)" in text and "&lt;b&gt;It hangs.&lt;/b&gt;" in text and "End session" in text
    login_as(REVIEWER_SUB)
    assert 'id="shell"' not in client.get(page).text  # not the reviewers' business
    login_as(MEMBER_SUB)
    assert _post(client, page, f"{page}/end-shell").status_code == 303
    row = db_session.scalars(sa.select(ComputeShellSession)).one()
    assert row.end_reason == "stopped"
    text = client.get(page).text
    assert "Earlier sessions" in text and "ended on the job&#39;s page" in text and "End session" not in text


def test_an_admin_stops_a_project_and_sets_the_provider(client, login_as, db_session, project) -> None:
    login_as(ADMIN_SUB)
    page = f"/admin/compute/projects/{project.id}"
    assert "Shells are off for every provider" in client.get(page).text
    assert _post(client, page, f"{page}/shells", allow="no", reason=" ").status_code == 422
    assert _post(client, page, f"{page}/shells", allow="no", reason="Not here.").status_code == 303
    assert not job_shell.allowed(db_session, project.id) and "Allow shells" in client.get(page).text
    assert _post(client, page, f"{page}/shells", allow="yes", reason="A crash.").status_code == 303
    assert job_shell.allowed(db_session, project.id) and "Stop shells" in client.get(page).text

    form = {"price_multiplier": "1", "transfer_cap": "", "reason": "Try it.", "shell_rules": "1", "shells": "on"}
    limits = {"shell_minutes": "30", "shell_idle_minutes": "", "shell_max_mb": "5"}
    url = "/admin/compute/providers/partner"
    wrong = _post(client, "/admin/compute", url, **form, **{**limits, "shell_minutes": "9999"})
    assert wrong.status_code == 422 and "Enter 1 to 480 minutes" in wrong.text
    assert _post(client, "/admin/compute", url, **form, **limits).status_code == 303
    assert job_shell.on_for(db_session, "partner")
    assert job_shell.limits(db_session, "partner") == job_shell.Limits(30, 10, 5)
    # A form from before these fields leaves them as they are.
    old = {name: form[name] for name in ("price_multiplier", "transfer_cap", "reason")}
    assert _post(client, "/admin/compute", url, **old).status_code == 303
    assert job_shell.on_for(db_session, "partner")


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_only_an_admin_has_the_switch(client: TestClient, login_as, db_session, project, sub) -> None:
    login_as(sub)
    url = f"/admin/compute/projects/{project.id}/shells"
    assert _post(client, f"/projects/{project.id}", url, allow="no", reason="x").status_code == 403
    assert job_shell.allowed(db_session, project.id)
