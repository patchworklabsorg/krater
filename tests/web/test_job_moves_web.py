"""Moving a running job to another machine, on its page and in the API (`krater.services.job_moves`)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.compute import moves, runner_api
from krater.models import (
    AuditEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeMove,
    PartnerMachine,
)
from krater.services import job_moves
from krater.services.compute_files import JobFile
from tests.conftest import ADMIN_SUB, MEMBER_SUB, OTHER_MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_api import _as
from tests.web.test_clusters_web import BODY, off, project  # noqa: F401
from tests.web.test_job_copies_web import told  # noqa: F401

SITE = "PTN-4821"


@pytest.fixture
def stored(monkeypatch) -> list[JobFile]:
    """What the job has in the storage."""
    files = [JobFile("checkpoints", "last.pt", 10, datetime.now(UTC))]
    monkeypatch.setattr(job_moves.compute_files, "list_files", lambda *_, **__: list(files))
    return files


@pytest.fixture
def running(client: TestClient, project, off, db_session, stored, told) -> ComputeJob:  # noqa: F811
    """A job whose command runs on one of a site's two machines."""
    body = {key: value for key, value in BODY.items() if key not in ("machines", "machine_commands")}
    answer = client.post(f"/api/v1/projects/{project.id}/jobs", json=body, headers=_as(MEMBER_SUB))
    assert answer.status_code == 201, answer.text
    job = db_session.scalars(sa.select(ComputeJob)).one()
    now = datetime.now(UTC)
    for key in ("m-1", "m-2"):
        db_session.add(
            PartnerMachine(
                site_code=SITE,
                machine_key=key,
                gpu_name=job.gpu_names[0],
                num_gpus=8,
                gpu_ram_mb=100_000,
                available=True,
                token_sha256=key * 20,
                first_seen_at=now,
                last_seen_at=now,
            )
        )
    since = now - timedelta(hours=1)
    token, hashed = runner_api.new_token()
    row = ComputeInstance(
        job_id=job.id,
        attempt=1,
        provider="partner",
        label="krater-job-web-1",
        provider_instance_id="6b1f0c9e-0000-4000-8000-000000000001",
        provider_offer_id="offer",
        provider_machine_id=f"{SITE}/m-1",
        state=ComputeInstanceState.RUNNING,
        gpu_name=job.gpu_names[0],
        interruptible=True,
        gpu_microusd=150_000,
        disk_microusd=0,
        running_since=since,
        entered_running_at=since,
        runner_starts=1,
        runner_started_at=since,
        last_heartbeat_at=now,
        last_heartbeat={"phase": "running"},
        runner_token_hash=hashed,
    )
    db_session.add(row)
    job.state, job.attempts, job.started_at = ComputeJobState.RUNNING, 1, since
    db_session.commit()
    db_session.refresh(job)
    job.runner_token = token
    return job


def _url(job) -> str:
    return f"/projects/{job.project_id}/compute/{job.id}"


def _moves(db_session) -> list[ComputeMove]:
    return list(db_session.scalars(sa.select(ComputeMove)))


def test_the_team_moves_it_and_stops_that(client, login_as, running, db_session, told, compute_kicks) -> None:  # noqa: F811
    login_as(MEMBER_SUB)
    page = client.get(_url(running)).text
    assert "Move to another machine" in page and "confirm_loss" not in page
    assert SITE not in page and 'name="machine"' not in page
    data = {"csrf_token": get_csrf_token(page), "wait": "on"}
    before = len(compute_kicks)
    page = client.post(f"{_url(running)}/move", data=data).text
    [move] = _moves(db_session)
    assert move.state == "waiting" and move.waits and move.chosen_machine is None
    assert len(compute_kicks) == before + 1
    assert "Stop the move" in page and "Krater looks for one" in page and 'id="move"' not in page
    assert "already moving" in client.post(f"{_url(running)}/move", data=data).text

    page = client.post(f"{_url(running)}/stay", data=data).text
    db_session.refresh(move)
    assert move.state == "called_off" and "stopped by a team member" in page and 'id="move"' in page
    assert not told and not list(db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action.like("%move%"))))


@pytest.mark.parametrize("sub", [REVIEWER_SUB, OTHER_MEMBER_SUB])
def test_nobody_else_can(client, login_as, running, db_session, sub) -> None:
    login_as(sub)
    page = client.get(_url(running))
    assert "Move to another machine" not in page.text
    data = {"csrf_token": get_csrf_token(client.get("/").text)}
    for action in ("move", "stay"):
        assert client.post(f"{_url(running)}/{action}", data=data).status_code in (403, 404)
        assert client.post(f"/api/v1/jobs/{running.id}/{action}", headers=_as(sub)).status_code in (403, 404)
    assert not _moves(db_session)


def test_an_admin_gives_a_reason_and_may_choose_the_machine(
    client,
    login_as,
    running,
    db_session,
    told,  # noqa: F811
) -> None:
    login_as(ADMIN_SUB)
    page = client.get(_url(running)).text
    assert f'<option value="{SITE}/m-2">' in page and f'<option value="{SITE}/m-1">' not in page
    data = {"csrf_token": get_csrf_token(page), "machine": f"{SITE}/m-2"}
    assert "Give a reason" in client.post(f"{_url(running)}/move", data=data).text and not _moves(db_session)
    client.post(f"{_url(running)}/move", data={**data, "reason": "It is needed"})
    [move] = _moves(db_session)
    assert move.chosen_machine == f"{SITE}/m-2"
    [post] = told
    assert post["reason"] == "It is needed" and "to another machine" in post["extra"] and SITE not in str(post)
    audited = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == "compute_job_move")).one()
    assert audited.payload["machine"] == f"{SITE}/m-2"
    login_as(MEMBER_SUB)
    page = client.get(_url(running)).text
    assert "It is needed" in page and SITE not in page
    login_as(ADMIN_SUB)
    data = {"csrf_token": get_csrf_token(client.get(_url(running)).text)}
    client.post(f"{_url(running)}/stay", data={**data, "reason": "Not any more"})
    db_session.refresh(move)
    assert move.state == "called_off" and told[-1]["reason"] == "Not any more"


def test_lost_work_is_said_and_confirmed(client, login_as, running, stored, db_session) -> None:
    stored.clear()
    login_as(MEMBER_SUB)
    page = client.get(_url(running)).text
    assert "never stored a checkpoint" in page and 'name="confirm_loss"' in page
    data = {"csrf_token": get_csrf_token(page)}
    assert "To move it anyway, confirm that below" in client.post(f"{_url(running)}/move", data=data).text
    assert not _moves(db_session)
    path = f"/api/v1/jobs/{running.id}/move"
    asked = client.post(path, headers=_as(MEMBER_SUB))
    assert asked.status_code == 409 and asked.json()["confirm"] == "confirm_loss"
    assert "never stored a checkpoint" in asked.json()["error"]
    done = client.post(path, json={"confirm_loss": True}, headers=_as(MEMBER_SUB))
    assert done.status_code == 200 and len(_moves(db_session)) == 1


def test_the_api(client, running, db_session, told) -> None:  # noqa: F811
    path = f"/api/v1/jobs/{running.id}"
    chosen = client.post(f"{path}/move", json={"machine": f"{SITE}/m-2"}, headers=_as(MEMBER_SUB))
    assert chosen.status_code == 403
    bad = client.post(f"{path}/move", json={"machine": 2}, headers=_as(MEMBER_SUB))
    assert bad.status_code == 422
    without = client.post(f"{path}/move", headers=_as(ADMIN_SUB))
    assert without.status_code == 422 and "--reason" in without.json()["fields"]["reason"]
    moved = client.post(f"{path}/move", json={"wait": True}, headers=_as(MEMBER_SUB))
    assert moved.status_code == 200 and moved.json()["state"] == "running" and _moves(db_session)[0].waits
    assert client.post(f"{path}/move", headers=_as(MEMBER_SUB)).status_code == 409
    assert client.post(f"{path}/stay", headers=_as(MEMBER_SUB)).status_code == 200
    assert client.post(f"{path}/stay", headers=_as(MEMBER_SUB)).status_code == 409


def test_a_confirmed_save_is_acted_on_at_once(client, running, db_session, compute_kicks) -> None:
    headers = {"Authorization": f"Bearer {running.runner_token}"}
    before = len(compute_kicks)
    assert client.post("/runner/v1/synced", headers=headers).status_code == 200
    assert len(compute_kicks) == before
    row = running.instances[-1]
    row.stop_requested_at, row.stop_reason = datetime.now(UTC), moves.MOVED
    db_session.commit()
    assert client.post("/runner/v1/synced", headers=headers).status_code == 200
    assert len(compute_kicks) == before + 1
