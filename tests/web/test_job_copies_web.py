"""An admin's changed copy of a team's job, on the job's page and in the API (`krater.services.job_copies`)."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import ComputeJob, ComputeJobState
from krater.worker import app as worker
from tests.conftest import ADMIN_SUB, MEMBER_SUB, REVIEWER_SUB, get_csrf_token
from tests.web.test_api import _as
from tests.web.test_clusters_web import _clusters, _submit, off, on, project  # noqa: F401


@pytest.fixture
def told(monkeypatch) -> list[dict]:
    """What the project's channel would hear."""
    posts: list[dict] = []
    monkeypatch.setattr(worker.slack_post_admin_override, "defer", lambda **said: posts.append(said))
    return posts


@pytest.fixture
def cluster(client, project, on, db_session, told):  # noqa: F811
    _submit(client, project, machine_commands={"1": "bash main.sh", "3": "bash last.sh"})
    return _clusters(db_session)[0]


def test_an_admin_starts_it_on_fewer_machines(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    url = f"/projects/{project.id}/compute/{cluster.members[0].id}"
    login_as(ADMIN_SUB)
    assert "Start a changed copy" in client.get(url).text
    page = client.get(f"{url}/copy").text
    assert 'name="machines" value="3"' in page and "bash main.sh" in page
    data = {
        "seen_state": "queued",
        "csrf_token": get_csrf_token(page),
        "machines": "2",
        "disk_gb": "64",
        "max_runtime_minutes": "480",
        "command": "python work.py\r\necho done",
        "command_machine": ["1", "3"],
        "machine_command": ["bash main.sh", "bash last.sh"],
        "reason": "Only 2 fit",
    }
    refused = client.post(f"{url}/copy", data=data)
    assert refused.status_code == 422 and "there is no 3" in refused.text and "Only 2 fit" in refused.text
    assert client.post(f"{url}/copy", data={**data, "reason": ""}).status_code == 422
    assert len(_clusters(db_session)) == 1 and not told

    data["machine_command"] = ["bash main.sh", ""]
    done = client.post(f"{url}/copy", data=data, follow_redirects=False)
    assert done.status_code == 303
    db_session.expire_all()
    [new] = [each for each in _clusters(db_session) if each.id != cluster.id]
    assert [job.command for job in new.members] == ["bash main.sh", "python work.py\necho done"]
    assert new.machines == 2 and cluster.state.value == "cancelled"
    shown = client.get(done.headers["location"]).text
    assert "machines 3 → 2" in shown and "Only 2 fit" in shown
    [post] = told
    assert (
        post["reason"] == "Only 2 fit" and "machines 3 → 2" in post["extra"] and str(new.members[0].id) in post["extra"]
    )

    # Sent twice: still one copy.
    before = db_session.scalar(sa.select(sa.func.count(ComputeJob.id)))
    assert "nothing was queued" in client.post(f"{url}/copy", data=data).text
    assert db_session.scalar(sa.select(sa.func.count(ComputeJob.id))) == before and len(told) == 1

    # The old one is over, and can be copied again; the copy's own page belongs to the team.
    login_as(MEMBER_SUB)
    assert "Cancel" in client.get(done.headers["location"]).text


@pytest.mark.parametrize("sub", [MEMBER_SUB, REVIEWER_SUB])
def test_nobody_else_can(client: TestClient, login_as, project, cluster, db_session, sub) -> None:  # noqa: F811
    job = cluster.members[0].id
    login_as(sub)
    page = client.get(f"/projects/{project.id}/compute/{job}").text
    assert "Start a changed copy" not in page
    assert client.get(f"/projects/{project.id}/compute/{job}/copy").status_code == 403
    data = {"csrf_token": get_csrf_token(page), "machines": "2", "disk_gb": "64", "reason": "Me too"}
    assert client.post(f"/projects/{project.id}/compute/{job}/copy", data=data).status_code == 403
    answer = client.post(f"/api/v1/jobs/{job}/copy", json={"machines": 2, "reason": "Me too"}, headers=_as(sub))
    assert answer.status_code == 403
    assert len(_clusters(db_session)) == 1


def test_the_api(client: TestClient, login_as, project, cluster, db_session, told) -> None:  # noqa: F811
    login_as(ADMIN_SUB)
    path = f"/api/v1/jobs/{cluster.members[0].id}/copy"
    assert client.post(path, json={"machines": 2}, headers=_as(ADMIN_SUB)).status_code == 422
    kept = client.post(path, json={"machines": 2, "reason": "Fits"}, headers=_as(ADMIN_SUB))
    assert "Machine 3" in kept.json()["fields"]["machine_commands"]
    assert client.post(path, json={"command": 5, "reason": "Fits"}, headers=_as(ADMIN_SUB)).status_code == 422

    body = {"machines": 2, "command": "work", "machine_commands": {}, "reason": "Fits"}
    done = client.post(path, json=body, headers=_as(ADMIN_SUB))
    assert done.status_code == 201, done.text
    assert done.json()["machines"] == 2 and done.json()["copy_of"] == str(cluster.members[0].id)
    assert len(told) == 1
    again = client.post(path, json={**body, "reason": "Again"}, headers=_as(ADMIN_SUB))
    assert again.status_code == 201  # from the cancelled one


def test_a_running_job_sends_the_admin_back(client: TestClient, login_as, project, on, db_session, told) -> None:  # noqa: F811
    _submit(client, project, machines=1, machine_commands={}, max_spend_cents=None)
    job = db_session.scalar(sa.select(ComputeJob))
    job.state = ComputeJobState.RUNNING
    db_session.commit()
    login_as(ADMIN_SUB)
    url = f"/projects/{project.id}/compute/{job.id}"
    assert client.get(f"{url}/copy", follow_redirects=False).headers["location"] == url
    answer = client.post(f"/api/v1{url.replace(f'/projects/{project.id}/compute', '/jobs')}/copy",
                         json={"disk_gb": 50, "reason": "Now"}, headers=_as(ADMIN_SUB))  # fmt: skip
    assert answer.status_code == 409 and "running" in answer.json()["error"]
