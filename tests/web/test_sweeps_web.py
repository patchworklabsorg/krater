"""Copies and sweeps on the job form: what is queued, the one question about data, the estimate and the smoke test."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.models import ComputeJob, Project
from tests.conftest import MEMBER_SUB, OTHER_MEMBER_SUB, get_csrf_token
from tests.web.test_compute_pages import FORM, project, vast_mode  # noqa: F401

SWEEP = {"sweep": "LR=0.001,0.0003\nSEED=1,2", "copies": "1"}


def _post(client: TestClient, project: Project, **fields):  # noqa: F811
    token = get_csrf_token(client.get("/").text)
    data = {**FORM, **fields, "csrf_token": token}
    return client.post(f"/projects/{project.id}/compute", data=data, follow_redirects=False)


def _jobs(db_session) -> list[ComputeJob]:
    return list(db_session.scalars(sa.select(ComputeJob).order_by(ComputeJob.queued_at)))


@pytest.fixture(autouse=True)
def member(login_as, project) -> None:  # noqa: F811
    login_as(MEMBER_SUB)


def test_a_sweep_queues_a_job_for_each_combination(client: TestClient, project, db_session) -> None:  # noqa: F811
    response = _post(client, project, **SWEEP)

    assert response.headers["location"] == f"/projects/{project.id}/compute"
    jobs = _jobs(db_session)
    assert [job.name for job in jobs] == ["train-0", "train-1", "train-2", "train-3"]
    assert jobs[2].command == "export KRATER_SWEEP_INDEX=2 LR=0.0003 SEED=1; python train.py"
    page = client.get(response.headers["location"]).text
    assert "Queued 4 jobs, train-0 to train-3." in page
    assert page.index(">train-3</a>") < page.index(">train-0</a>")  # newest first


def test_copies_of_a_job(client: TestClient, project, db_session) -> None:  # noqa: F811
    _post(client, project, copies="3")
    assert [job.command.split(";")[0] for job in _jobs(db_session)] == [
        f"export KRATER_SWEEP_INDEX={n}" for n in range(3)
    ]


def test_one_wrong_job_queues_none_and_the_form_keeps_the_sweep(
    client: TestClient,
    project,  # noqa: F811
    db_session,
) -> None:
    for fields, said in (
        ({"sweep": "PATH=1,2"}, "Can&#39;t sweep &#39;PATH&#39;"),
        ({"copies": "101"}, "Choose 1 to 100 copies"),
        ({"sweep": f"X=1,{'y' * 1990}"}, "up to 2,000 characters"),
        ({"copies": "2", "name": "n" * 199}, "up to 200 characters"),
    ):
        page = _post(client, project, **fields)
        assert page.status_code == 422 and said in page.text
        for value in fields.values():
            assert value in page.text
    assert _jobs(db_session) == []


def test_one_question_about_the_data_of_all(client: TestClient, project, db_session) -> None:  # noqa: F811
    # Each job alone would move $1 of data, under the share of the $100 budget that Krater asks about.
    asked = _post(client, project, copies="20", data_in_gb="50")
    assert asked.status_code == 200 and "data transfer of these 20 jobs could cost up to $20.00 in all" in asked.text
    assert "queue them anyway" in asked.text and _jobs(db_session) == []

    _post(client, project, copies="20", data_in_gb="50", confirm_transfer_cost="on")
    assert len(_jobs(db_session)) == 20


def test_the_estimate_shows_the_total(client: TestClient, project, db_session) -> None:  # noqa: F811
    page = _post(client, project, action="estimate", **SWEEP).text
    assert "All 4 jobs: up to $3.20." in page and "Up to $0.80 if it runs" in page  # 8 h at $0.10
    assert "All 4" not in _post(client, project, action="estimate", smoke="on", **SWEEP).text
    assert "Can&#39;t sweep" in _post(client, project, action="estimate", sweep="HOME=1").text
    assert _jobs(db_session) == []


def test_a_smoke_test_runs_the_first_job_and_run_again_has_the_whole_sweep(
    client: TestClient,
    project,  # noqa: F811
    db_session,
) -> None:
    response = _post(client, project, smoke="on", **SWEEP)

    [job] = _jobs(db_session)
    assert job.name == "train-0" and job.smoke_minutes == 5
    page = client.get(response.headers["location"]).text
    assert "Queued the first of the 4 jobs" in page and "a sweep of 4 jobs" in page
    again = client.get(f"/projects/{project.id}/compute/new?from={job.id}").text
    assert ">python train.py</textarea>" in again and 'name="name" maxlength="200" value="train"' in again
    assert ">LR=0.001,0.0003\nSEED=1,2</textarea>" in again


def test_going_on_from_a_smoke_tests_checkpoints_is_for_that_job(client: TestClient, project, db_session) -> None:  # noqa: F811
    _post(client, project, smoke="on", **SWEEP)
    [job] = _jobs(db_session)
    page = client.get(f"/projects/{project.id}/compute/new?from={job.id}&checkpoints=1").text
    assert 'value="train-0"' in page and ">LR=0.001,0.0003" not in page and str(job.id) in page


def test_a_box_ignores_the_hidden_fields(client: TestClient, project, db_session) -> None:  # noqa: F811
    page = _post(client, project, kind="box", command="", **SWEEP)
    assert "sweep" not in page.text and all(job.name == "train" for job in _jobs(db_session))


def test_only_the_team_queues_a_sweep(client: TestClient, login_as, project, db_session) -> None:  # noqa: F811
    login_as(OTHER_MEMBER_SUB)
    assert _post(client, project, **SWEEP).status_code == 404 and _jobs(db_session) == []
