"""Queue priorities (`krater.services.queue_priority`): who sets them, what a job gets, and the queue's order."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.models import AuditEvent, ComputeJobState
from krater.services import compute_settings, queue_priority
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.compute.test_scheduler import NOW, _pass, _submit


def _order(db_session) -> list[str]:
    return [job.name for job, _ in queue_priority.queue(db_session)]


def test_a_job_has_its_own_priority_else_its_projects_else_normal(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    assert queue_priority.of_job(db_session, job) == queue_priority.NORMAL

    assert queue_priority.set_for_project(db_session, admin, project, 4, reason="Demo week")
    assert queue_priority.of_job(db_session, job) == 4
    assert queue_priority.set_for_job(db_session, admin, job, 1, reason="Can wait")
    assert queue_priority.of_job(db_session, job) == 1
    assert queue_priority.set_for_job(db_session, admin, job, None, reason="As its project")
    assert queue_priority.of_job(db_session, job) == 4
    assert not queue_priority.set_for_job(db_session, admin, job, None, reason="Again")

    actions = db_session.scalars(sa.select(AuditEvent.action)).all()
    assert actions.count(queue_priority.AUDIT_JOB) == 2 and actions.count(queue_priority.AUDIT_PROJECT) == 1


def test_the_queue_is_by_priority_then_by_the_longest_wait(db_session, admin, member, project) -> None:  # noqa: F811
    jobs = {
        n: _submit(db_session, member, project, name=n, now=NOW + timedelta(minutes=i)) for i, n in enumerate("abcd")
    }
    assert _order(db_session) == ["a", "b", "c", "d"]

    queue_priority.set_for_job(db_session, admin, jobs["d"], 5, reason="Urgent")
    queue_priority.set_for_job(db_session, admin, jobs["a"], 2, reason="Later")
    assert _order(db_session) == ["d", "b", "c", "a"]


def test_the_scheduler_starts_the_highest_priority_first(db_session, admin, member, project, client, fake) -> None:  # noqa: F811
    first = _submit(db_session, member, project, name="first")
    urgent = _submit(db_session, member, project, name="urgent", now=NOW + timedelta(minutes=1))
    queue_priority.set_for_job(db_session, admin, urgent, 5, reason="Urgent")
    compute_settings.set_project_overrides(
        db_session, admin, project=project, overrides={"max_machines": 1}, reason="One at a time"
    )
    _pass(db_session, client, NOW + timedelta(minutes=2))

    assert urgent.state is ComputeJobState.STARTING and first.state is ComputeJobState.QUEUED


def test_only_admins_with_a_reason_and_a_real_priority(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    with pytest.raises(NotAllowed):
        queue_priority.set_for_job(db_session, member, job, 5, reason="Me first")
    with pytest.raises(NotAllowed):
        queue_priority.set_for_project(db_session, member, project, 5, reason="Us first")
    with pytest.raises(ValidationFailed):
        queue_priority.set_for_job(db_session, admin, job, 5, reason=" ")
    with pytest.raises(ValidationFailed):
        queue_priority.set_for_job(db_session, admin, job, 9, reason="Off the scale")
    for raw in ("0", "6", "high", "-1", "²"):
        with pytest.raises(ValidationFailed):
            queue_priority.parse(raw)
    assert queue_priority.parse(" ") is None and queue_priority.parse("5") == 5
    job.state = ComputeJobState.CANCELLED
    db_session.flush()
    with pytest.raises(InvalidState):
        queue_priority.set_for_job(db_session, admin, job, 5, reason="Too late")
