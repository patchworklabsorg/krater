"""An admin's changed copy of a team's job (`krater.services.job_copies`)."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.models import (
    AuditEvent,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    FundingHold,
)
from krater.services import compute_jobs, job_copies, queue_priority, teams
from krater.services.errors import DomainError, InvalidState, NotAllowed, ValidationFailed
from krater.services.job_copies import Changes
from tests.compute.conftest import current_weave
from tests.compute.test_clusters import QUEUED, RUNNING, _cluster, fleet, on, partner  # noqa: F401
from tests.compute.test_scheduler import NOW, _pass, _running_job, _submit

LATER = NOW + timedelta(minutes=30)


def _copy(
    db_session, admin, job, *, reason="It was stuck", confirm_restart=False, now=LATER, **changes
) -> job_copies.Copied:
    return job_copies.copy(
        db_session,
        admin,
        job=job,
        changes=Changes(**changes),
        reason=reason,
        cap_cents=500,
        now=now,
        weave_client=current_weave[0],
        confirm_restart=confirm_restart,
    )


def _messages(db_session, job, kind) -> list[str]:
    stmt = sa.select(ComputeEvent.message).where(ComputeEvent.job_id == job.id, ComputeEvent.kind == kind)
    return list(db_session.scalars(stmt))


def test_a_queued_job_is_replaced_and_the_copy_takes_its_place(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project, disk_gb=500, max_wait_minutes=60, max_spend_cents=700)
    queue_priority.set_for_job(db_session, admin, job, 5, reason="Urgent")

    copied = _copy(db_session, admin, job, disk_gb=100, max_runtime_minutes=60, command="python other.py")
    new = copied.job

    assert (new.disk_gb, new.max_runtime_minutes, new.command) == (100, 60, "python other.py")
    assert (new.name, new.image, new.gpu_names, new.max_spend_cents) == (job.name, job.image, job.gpu_names, 700)
    assert (new.target_microusd, new.max_microusd) == (job.target_microusd, job.max_microusd)
    assert new.queued_at == job.queued_at and new.queue_priority == 5
    # The team's job still: its notices go to the member who queued the first one.
    assert new.submitter_id == member.user.id
    assert new.state is ComputeJobState.QUEUED and job.state is ComputeJobState.CANCELLED
    assert job.end_notified_at is not None  # one notice for the channel, not two

    [said] = _messages(db_session, new, job_copies.COPIED)
    assert "disk 500 → 100 GB" in said and "another command" in said and "Reason: It was stuck" in said
    assert "It was stuck" in _messages(db_session, job, job_copies.REPLACED)[0]
    event = db_session.scalar(sa.select(AuditEvent).where(AuditEvent.action == job_copies.AUDIT_COPY))
    assert event.actor_id == admin.user.id and event.reason == "It was stuck"
    assert event.payload["copy_of"] == str(job.id) and event.payload["replaced"]


def test_the_admin_stays_a_reviewer_without_a_conflict(db_session, admin, member, project) -> None:  # noqa: F811
    _copy(db_session, admin, _submit(db_session, member, project), disk_gb=50)
    assert not teams.has_conflict(project, admin.user.id)
    # Nor may they start jobs as a member would.
    with pytest.raises(NotAllowed):
        _submit(db_session, admin, project)


def test_a_cancelled_job_is_copied_as_it_is(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    compute_jobs.cancel_job(db_session, member, job=job, now=NOW)
    copied = _copy(db_session, admin, job)
    assert not copied.replaced and copied.job.queued_at == LATER
    assert "nothing changed" in copied.summary


def test_who_may_not(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    with pytest.raises(NotAllowed, match="Only an admin"):
        _copy(db_session, member, job, disk_gb=50)
    teams.invite(db_session, member, current_weave[0], project=project, query=admin.user.weave_sub)
    db_session.refresh(project)
    with pytest.raises(NotAllowed, match="invited"):
        _copy(db_session, admin, job, disk_gb=50)
    assert not job_copies.can_copy(admin, job) and job.state is ComputeJobState.QUEUED


def test_what_is_refused(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    for wrong in (
        {"reason": " ", "disk_gb": 50},
        {"reason": "x" * 1001, "disk_gb": 50},
        {"disk_gb": 1},
        {"command": ""},
    ):
        with pytest.raises(ValidationFailed):
            _copy(db_session, admin, job, **wrong)
    with pytest.raises(InvalidState, match="Nothing to change"):
        _copy(db_session, admin, job)
    job.state = ComputeJobState.RUNNING
    with pytest.raises(InvalidState, match="running"):
        _copy(db_session, admin, job, disk_gb=50)
    job.state, job.kind = ComputeJobState.QUEUED, ComputeJobKind.BOX
    with pytest.raises(InvalidState, match="box"):
        _copy(db_session, admin, job, disk_gb=50)


def test_the_projects_rules_hold_and_the_old_job_stays(db_session, admin, member, project) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    db_session.commit()
    project.funding_hold = FundingHold.AWAITING_FUNDING
    with pytest.raises(DomainError):
        _copy(db_session, admin, job, disk_gb=50)
    db_session.rollback()
    assert job.state is ComputeJobState.QUEUED
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ComputeJob)) == 1


def test_a_job_that_got_a_machine_meanwhile_isnt_replaced(db_session, admin, member, project, monkeypatch) -> None:  # noqa: F811
    job = _submit(db_session, member, project)
    db_session.commit()
    really = compute_jobs.queue_jobs

    def slow(session, *args, **kwargs):
        jobs = really(session, *args, **kwargs)
        # The scheduler's write, which this session hasn't read.
        table = ComputeJob.__table__
        session.execute(sa.update(table).where(table.c.id == job.id).values(state=ComputeJobState.STARTING))
        return jobs

    monkeypatch.setattr(compute_jobs, "queue_jobs", slow)
    with pytest.raises(InvalidState, match="isn't queued any more"):
        _copy(db_session, admin, job, disk_gb=50)


def test_a_job_that_ran_needs_a_yes_to_start_over(db_session, admin, member, project, client, fake) -> None:  # noqa: F811
    job, row = _running_job(db_session, member, project, client, fake)
    compute_jobs.cancel_job(db_session, member, job=job, now=LATER)
    assert db_session.get(ComputeInstance, row.id).runner_starts == 1
    with pytest.raises(job_copies.RestartRequired):
        _copy(db_session, admin, job)
    copied = _copy(db_session, admin, job, confirm_restart=True)
    _pass(db_session, client, LATER + timedelta(minutes=1))
    assert copied.job.state in (ComputeJobState.STARTING, ComputeJobState.QUEUED)


def test_a_cluster_that_is_too_big_runs_on_fewer_machines(db_session, admin, member, project, fleet) -> None:  # noqa: F811
    site = fleet(2)
    cluster = _cluster(db_session, member, project, 3, command="work", machine_commands={1: "lead", 3: "last"})
    site.run(2)
    assert cluster.state is QUEUED
    third = cluster.members[2]

    # Machine 3 had a command of its own, and is gone: the admin must say so.
    with pytest.raises(ValidationFailed, match="Machine 3"):
        _copy(db_session, admin, third, machines=2, now=site.now)
    # And three different commands: which one is everyone's isn't Krater's to guess.
    with pytest.raises(ValidationFailed, match="different commands"):
        _copy(db_session, admin, third, machines=2, machine_commands={1: "lead"}, now=site.now)
    copied = _copy(db_session, admin, third, machines=2, command="work", machine_commands={1: "lead"}, now=site.now)
    db_session.commit()

    assert [job.command for job in copied.job.cluster.members] == ["lead", "work"]
    assert "machines 3 → 2" in copied.summary and "The old job was cancelled." in copied.summary
    assert {job.state for job in cluster.members} == {ComputeJobState.CANCELLED}
    assert _messages(db_session, cluster.members[0], job_copies.REPLACED)  # on the cluster's own page
    assert copied.job.cluster.submitter_id == member.user.id
    site.run(3)
    assert copied.job.cluster.state is RUNNING


def test_a_max_wait_that_cancels_starts_anew(db_session, admin, member, project, client, fake) -> None:  # noqa: F811
    job = _submit(db_session, member, project, max_wait_minutes=31, on_max_wait=ComputeEscalation.CANCEL)
    new = _copy(db_session, admin, job, disk_gb=50).job
    db_session.commit()
    assert new.queued_at == LATER
    fake.offers.clear()
    _pass(db_session, client, NOW + timedelta(minutes=40))
    db_session.refresh(new)
    assert new.state is ComputeJobState.QUEUED
