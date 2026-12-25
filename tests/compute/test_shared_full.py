"""A job whose project's shared folder is full on every machine it gets: it ends after a few in a row."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater.compute import runner_api
from krater.db import get_session
from krater.models import ComputeEvent, ComputeInstance, ComputeInstanceState, ComputeJobState
from krater.web.app import create_app
from tests.compute.test_scheduler import NOW, _instance, _pass, _submit, _token


@pytest.fixture
def http(db_session):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def machine(db_session, member, project, client, fake):
    """A job on a machine, and the runner's token there."""
    job = _submit(db_session, member, project)
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=5))
    return job, row, {"Authorization": f"Bearer {_token(fake, row)}"}


def _earlier(db_session, job, row, *ended: str) -> None:
    """Attempts before `row`'s: "full" (the shared folder was), "other" (it ended in another way), "never" (it didn't
    start)."""
    row.attempt = len(ended) + 1
    db_session.flush()
    for number, how in enumerate(ended, start=1):
        old = ComputeInstance(
            job_id=job.id, attempt=number, provider=row.provider, state=ComputeInstanceState.DESTROYED,
            runner_starts=0 if how == "never" else 1, runner_token_hash=f"{number}" * 64,
            gpu_microusd=row.gpu_microusd, disk_microusd=row.disk_microusd, label=f"old-{number}",
            gpu_name=row.gpu_name, provider_offer_id="1", interruptible=True,
        )  # fmt: skip
        db_session.add(old)
        db_session.flush()
        if how == "full":
            db_session.add(
                ComputeEvent(
                    job_id=job.id,
                    instance_id=old.id,
                    kind=runner_api.SHARED_FULL,
                    message="",
                    at=NOW,
                    payload={"times": 1, "ends": False},
                )
            )
    db_session.flush()
    db_session.expire(job, ["instances"])


def _said(db_session, job) -> list[str]:
    kind = ComputeEvent.kind == runner_api.SHARED_FULL
    return list(db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.job_id == job.id, kind)))


def test_the_first_time_the_job_goes_on_elsewhere(http, machine, db_session) -> None:
    job, _, auth = machine
    assert http.post("/runner/v1/shared-full", headers=auth).json() == {"end": None}
    assert http.post("/runner/v1/shared-full", headers=auth).json() == {"end": None}  # the first answer got lost
    db_session.refresh(job)
    assert job.state is ComputeJobState.RUNNING
    assert len(said := _said(db_session, job)) == 1 and "(1 of 3 in a row)" in said[0]


@pytest.mark.parametrize(
    ("before", "ends"),
    [
        (("full",), False),
        (("full", "full"), True),
        (("full", "never", "full"), True),  # one that never started says nothing
        (("full", "full", "other"), False),
        (("full", "other", "full"), False),
    ],
)
def test_so_many_in_a_row_end_it(http, machine, db_session, before, ends) -> None:
    job, row, auth = machine
    _earlier(db_session, job, row, *before)
    why = http.post("/runner/v1/shared-full", headers=auth).json()["end"]
    assert (why is not None) is ends
    if ends:
        assert "over its limit 3 times in a row" in why and "KRATER_SHARED_GB" in why
        # Still the job's machine: it stores its checkpoints and its log before it reports the end.
        assert http.post("/runner/v1/heartbeat", headers=auth, json={}).status_code == 200


@pytest.mark.parametrize("code", [143, 0])
def test_the_job_then_fails_with_the_reason_whatever_its_command_answered(http, machine, db_session, code) -> None:
    job, row, auth = machine
    _earlier(db_session, job, row, "full", "full")
    why = http.post("/runner/v1/shared-full", headers=auth).json()["end"]
    assert http.post("/runner/v1/exit", headers=auth, json={"exit_code": code}).status_code == 200
    db_session.refresh(job)
    assert (job.state, job.state_reason, job.exit_code) == (ComputeJobState.FAILED, why, code)


def test_a_smoke_test_ends_that_way_too(http, machine, db_session) -> None:
    job, row, auth = machine
    job.smoke_minutes = 5
    _earlier(db_session, job, row, "full", "full")
    why = http.post("/runner/v1/shared-full", headers=auth).json()["end"]
    http.post("/runner/v1/exit", headers=auth, json={"exit_code": 0, "smoke_stopped": True})
    db_session.refresh(job)
    assert (job.state, job.state_reason) == (ComputeJobState.FAILED, why)


def test_one_that_goes_on_reports_its_own_end_as_ever(http, machine, db_session) -> None:
    job, _, auth = machine
    http.post("/runner/v1/shared-full", headers=auth)
    http.post("/runner/v1/exit", headers=auth, json={"exit_code": 0})
    db_session.refresh(job)
    assert job.state is ComputeJobState.SUCCEEDED


def test_only_a_machine_of_the_job_can_say_so(http, machine) -> None:
    assert http.post("/runner/v1/shared-full").status_code == 403
    assert http.post("/runner/v1/shared-full", headers={"Authorization": "Bearer nope"}).status_code == 403
