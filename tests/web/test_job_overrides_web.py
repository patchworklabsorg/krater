"""What an admin does to a job of a team they aren't on: it takes a reason, and the team hears of it."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.config import get_settings
from krater.models import AuditEvent, ComputeEvent, ComputeJobState
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_api import _as
from tests.web.test_box_access_pages import box  # noqa: F401
from tests.web.test_clusters_web import _submit, off, on, project  # noqa: F401
from tests.web.test_job_copies_web import cluster, told  # noqa: F401


@pytest.fixture(autouse=True)
def _compute(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")


def _audited(db_session, action: str) -> list[str]:
    return list(db_session.scalars(sa.select(AuditEvent.reason).where(AuditEvent.action == action)))


def _history(db_session, job) -> str:
    return "\n".join(db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.job_id == job.id)))


def test_cancelling_takes_a_reason(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    job = cluster.members[0]
    url = f"/projects/{project.id}/compute/{job.id}"
    login_as(ADMIN_SUB)
    page = client.get(url).text
    assert 'id="override-reason"' in page
    data = {"csrf_token": get_csrf_token(page)}
    assert "Give a reason" in client.post(f"{url}/cancel", data=data).text
    assert not cluster.is_final
    client.post(f"{url}/cancel", data={**data, "reason": "Wrong data"})
    db_session.refresh(cluster)
    assert cluster.state_reason == "Cancelled by an admin. Reason: Wrong data"
    assert _audited(db_session, "compute_job_cancel") == ["Wrong data"]
    assert not told  # the notice that the job ended has the reason


def test_the_teams_own_actions_need_none(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    url = f"/projects/{project.id}/compute/{cluster.members[0].id}"
    login_as(MEMBER_SUB)
    page = client.get(url).text
    assert "override-reason" not in page and "limit-reason" not in page
    data = {"csrf_token": get_csrf_token(page)}
    client.post(f"{url}/limits", data={**data, "max_runtime_minutes": "300", "max_spend": ""})
    client.post(f"{url}/cancel", data=data)
    db_session.refresh(cluster)
    assert cluster.state_reason == "Cancelled by a team member."
    assert not told and not _audited(db_session, "compute_job_cancel") + _audited(db_session, "compute_job_limits")


def test_limits_and_the_api(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    job = cluster.members[0]
    login_as(ADMIN_SUB)
    path = f"/api/v1/jobs/{job.id}"
    without = client.post(f"{path}/limits", json={"max_runtime_minutes": 300}, headers=_as(ADMIN_SUB))
    assert without.status_code == 422 and "--reason" in without.json()["fields"]["reason"]
    body = {"max_runtime_minutes": 300, "reason": "Shorter"}
    assert client.post(f"{path}/limits", json=body, headers=_as(ADMIN_SUB)).status_code == 200
    assert "Reason: Shorter" in _history(db_session, job) and _audited(db_session, "compute_job_limits") == ["Shorter"]
    [post] = told
    assert "→ 300 minutes" in post["extra"] and post["reason"] == "Shorter"

    refused = client.post(f"{path}/cancel", headers=_as(ADMIN_SUB))
    assert refused.status_code == 422 and "Give a reason" in refused.json()["error"]
    assert client.post(f"{path}/cancel", json={"reason": 5}, headers=_as(ADMIN_SUB)).status_code == 422
    assert client.post(f"{path}/cancel", json={"reason": "x" * 1001}, headers=_as(ADMIN_SUB)).status_code == 422
    login_as(REVIEWER_SUB)
    assert client.post(f"{path}/cancel", json={"reason": "Me"}, headers=_as(REVIEWER_SUB)).status_code == 403
    login_as(ADMIN_SUB)
    assert client.post(f"{path}/cancel", json={"reason": "Done"}, headers=_as(ADMIN_SUB)).status_code == 200


@pytest.mark.parametrize("action", ["stop", "end"])
def test_a_running_box(client: TestClient, login_as, box, db_session, told, action) -> None:  # noqa: F811
    box.instances[0].runner_starts = 1  # else there is nothing to save, and it ends at once
    db_session.commit()
    login_as(ADMIN_SUB)
    url = f"/projects/{box.project_id}/compute/{box.id}"
    page = client.get(url).text
    assert f'formaction="{url}/{action}"' in page and f'action="{url}/{action}"' not in page.replace("formaction", "")
    client.post(f"{url}/{action}", data={"csrf_token": get_csrf_token(page), "reason": "Idle all day"})
    assert "an admin. Reason: Idle all day" in _history(db_session, box)
    assert _audited(db_session, f"compute_job_{action}") == ["Idle all day"]
    [post] = told
    assert post["action"] == f"compute_job_{action}" and post["reason"] == "Idle all day"


def test_a_stopped_box_can_be_moved(client: TestClient, login_as, box, db_session, told) -> None:  # noqa: F811
    box.state = ComputeJobState.STOPPED
    db_session.commit()
    login_as(ADMIN_SUB)
    url = f"/projects/{box.project_id}/compute/{box.id}"
    page = client.get(url).text
    assert f'formaction="{url}/resume"' in page
    client.post(f"{url}/move", data={"csrf_token": get_csrf_token(page), "reason": "Its machine is slow"})
    assert "Asked by an admin. Reason: Its machine is slow" in _history(db_session, box)
    assert _audited(db_session, "compute_job_move") and len(told) == 1


def test_a_priority_is_in_the_jobs_history(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    login_as(ADMIN_SUB)
    data = {"csrf_token": get_csrf_token(client.get("/admin/compute/queue").text), "priority": "5", "reason": "Demo"}
    client.post(f"/admin/compute/queue/{cluster.members[0].id}", data=data)
    assert "Normal → Highest. Reason: Demo" in _history(db_session, cluster.members[0])
    [post] = told
    assert "Normal → Highest" in post["extra"]
