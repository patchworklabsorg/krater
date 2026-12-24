"""The queue's side of cluster jobs (`krater.compute.cluster_schedule`): what is held and stopped for them when
things go wrong, on the made-up site of `tests.compute.fleet`."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import cluster_schedule, clusters
from krater.models import (
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeJobState,
)
from krater.partner.client import PartnerRequestFailedError
from krater.services import budget, queue_priority
from tests.compute.test_clusters import QUEUED, RUNNING, _cluster, _job, _kinds, _running, fleet, on, partner

__all__ = ["fleet", "on", "partner"]
REPLACING = ComputeClusterState.REPLACING


def _asked(db_session, job) -> int:
    stmt = sa.select(sa.func.count()).where(ComputeEvent.job_id == job.id, ComputeEvent.kind == cluster_schedule.ASKED)
    return db_session.scalar(stmt)


# -- A job that made room ------------------------------------------------------------------------------------------


def test_a_job_that_made_room_isnt_cancelled_by_its_max_wait(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    single = _job(db_session, member, project, now=site.now, max_wait_minutes=5, on_max_wait=ComputeEscalation.CANCEL)
    site.run(10)
    site.machines[site.where(cluster.members[1])].on = False
    site.run(8)
    db_session.refresh(single)
    assert cluster.state is RUNNING and single.made_room_at is not None
    assert single.state is ComputeJobState.QUEUED, single.state_reason


@pytest.mark.parametrize("number", [1, 2])
def test_a_cluster_that_gave_its_machines_back_isnt_cancelled_by_its_max_wait(
    db_session, member, project, fleet, monkeypatch, number
) -> None:
    monkeypatch.setattr(clusters, "REPLACE_LIMIT", timedelta(minutes=8))
    site, cluster = _running(
        db_session, member, project, fleet, 2, 0, max_wait_minutes=5, on_max_wait=ComputeEscalation.CANCEL
    )
    lost = site.runner(number).machine
    lost.on = False
    site.run(16)
    assert "cluster_gave_up" in _kinds(db_session, cluster)
    assert cluster.state is QUEUED, cluster.state_reason
    lost.on = True
    lost.jobs.clear()
    lost.runners.clear()
    site.run(4)
    assert cluster.state is RUNNING


def test_a_refused_rental_leaves_a_job_that_made_room_first_in_line(
    db_session, member, project, fleet, monkeypatch
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    single = _job(db_session, member, project, now=site.now, max_wait_minutes=5, on_max_wait=ComputeEscalation.CANCEL)
    site.run(10)
    lost = site.machines[site.where(cluster.members[1])]
    lost.on = False
    site.run(6)

    def taken(offer_id, request):
        raise PartnerRequestFailedError("partner compute: taken", status_code=409, error="taken")

    with monkeypatch.context() as patch:
        patch.setattr(site.client, "create_instance", taken)
        lost.on = True
        lost.jobs.clear()
        lost.runners.clear()
        site.run(2)
    db_session.refresh(single)
    assert "create_refused" in list(
        db_session.scalars(sa.select(ComputeEvent.kind).where(ComputeEvent.job_id == single.id))
    )
    assert single.state is ComputeJobState.QUEUED and single.made_room_at is not None, single.state_reason


# -- What isn't held or stopped ------------------------------------------------------------------------------------


def test_no_job_is_stopped_for_a_cluster_that_cant_pay(
    db_session, member, project, other_project, fleet, monkeypatch
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    single = _job(db_session, member, project, now=site.now)
    site.run(2)
    real = budget.remaining_cents
    left = {"cents": 5}
    monkeypatch.setattr(budget, "remaining_cents", lambda session, of: left["cents"])
    site.machines[site.where(cluster.members[1])].on = False
    site.run(8)
    db_session.refresh(single)
    assert cluster.state is REPLACING and "budget" in cluster.members[1].state_reason
    assert _asked(db_session, single) == 0 and single.state is ComputeJobState.RUNNING

    monkeypatch.setattr(budget, "remaining_cents", real)
    site.run(6)
    assert cluster.state is RUNNING


def test_its_own_machines_arent_held_for_it(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    site.machines[site.where(cluster.members[1])].on = False
    site.run(8)
    assert cluster.state is REPLACING and cluster.held_machines is None
    assert cluster.members[1].state_reason == "Waiting for another machine."


def test_a_machine_that_never_gets_free_is_no_reason_to_hold_others(db_session, member, project, fleet) -> None:
    site = fleet(2)
    first = _job(db_session, member, project)
    site.run(2)
    stuck = next(machine for machine in site.machines.values() if machine.jobs)
    [key] = stuck.jobs
    stuck.runners[key].end(0)
    stuck.runners[key]._leave(0)
    # Its processes don't end: the agent goes on reporting the job, whatever Krater says.
    real = site._poll

    def poll(machine) -> None:
        real(machine)
        if machine is stuck:
            machine.jobs[key] = "running"

    site._poll = poll
    cluster = _cluster(db_session, member, project, 2)
    site.run(5)
    db_session.refresh(first)
    assert first.state is ComputeJobState.SUCCEEDED and cluster.held_machines == 2
    single = _job(db_session, member, project, now=site.now)
    site.run(30)
    db_session.refresh(single)
    assert cluster.state is QUEUED and cluster.held_machines is None
    assert single.state is ComputeJobState.RUNNING


# -- First in line -------------------------------------------------------------------------------------------------


def test_machines_that_a_cluster_gives_back_are_kept_for_it(
    db_session, admin, member, project, other_project, fleet, monkeypatch
) -> None:
    monkeypatch.setattr(clusters, "REPLACE_LIMIT", timedelta(minutes=8))
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    high = _job(db_session, member, project, now=site.now, num_gpus=2, max_runtime_minutes=20 * 60)
    queue_priority.set_for_job(db_session, admin, high, 5, reason="Urgent.")
    site.run(2)
    slow = site.runner(1)
    monkeypatch.setattr(slow, "_step", lambda: None)  # it doesn't confirm that it saved
    site.machines[site.where(cluster.members[2])].on = False
    other = _job(db_session, member, project, now=site.now, num_gpus=2, max_runtime_minutes=20 * 60)
    site.run(2)
    monkeypatch.undo()
    monkeypatch.setattr(clusters, "REPLACE_LIMIT", timedelta(minutes=8))
    asked = slow._step

    def beats() -> None:
        real = site.session.get(ComputeInstance, slow._instance().id)
        if real.stop_requested_at is None:
            asked()
        else:
            real.last_heartbeat_at = site.now

    slow._step = beats
    while "cluster_gave_up" not in _kinds(db_session, cluster):
        site.run(1)
    site.run(2)
    db_session.refresh(other)
    assert slow.machine.jobs  # one still saves
    assert other.state is ComputeJobState.QUEUED
