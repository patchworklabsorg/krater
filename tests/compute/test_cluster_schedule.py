"""The queue's side of cluster jobs (`krater.compute.cluster_schedule`): what is held and stopped for them when
things go wrong, on the made-up site of `tests.compute.fleet`."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import cluster_schedule, clusters, runner_api
from krater.models import (
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    PartnerMachine,
)
from krater.partner.client import PartnerRequestFailedError
from krater.services import budget, compute_halt, partner_usage, queue_priority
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

    def alive() -> None:  # it doesn't confirm that it saved, but it isn't lost
        slow._instance().last_heartbeat_at = site.now

    monkeypatch.setattr(slow, "_step", alive)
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


# -- Several at once -----------------------------------------------------------------------------------------------


def test_machines_that_drop_together_are_all_replaced_at_once(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 5, 2)
    for number in (2, 4):
        site.runner(number).machine.on = False
    site.run(4)
    assert cluster.state is RUNNING and cluster.restarts == 1
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == 2


def _outage(site, minutes: float) -> None:
    for machine in site.machines.values():
        machine.away = True
    site.run(minutes)
    for machine in site.machines.values():
        machine.away = False


def test_a_site_that_cant_reach_krater_loses_no_cluster(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 6, 0)
    last = site.runner(6).machine
    last.polls_at = 20
    for _ in range(2):  # twice, and no machine is blamed for it
        site.run(1.5)
        while site.now.second != 20:
            site.run(1 / 6)
        _outage(site, 9)
        assert cluster.state is QUEUED, cluster.state_reason
        site.run(6)
        assert cluster.state is RUNNING
    assert clusters.LOST_EVENT not in _kinds(db_session, cluster)
    benched = sa.select(sa.func.count()).where(PartnerMachine.cluster_benched_at.is_not(None))
    assert db_session.scalar(benched) == 0


def test_an_outage_that_ends_while_some_were_given_up_ends_no_cluster(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 7, 0)
    for number in (6, 7):
        site.runner(number).machine.polls_at = 20
    site.run(1.5)
    while site.now.second != 20:
        site.run(1 / 6)
    _outage(site, 4 + 5 / 6)
    assert sum(job.state is ComputeJobState.QUEUED for job in cluster.members) == 5
    site.run(6)
    assert cluster.state is RUNNING, cluster.state_reason
    assert clusters.LOST_EVENT not in _kinds(db_session, cluster)


def test_a_stop_of_all_compute_that_is_taken_back_ends_no_cluster(
    db_session, admin, member, project, fleet, monkeypatch
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 6, 0)
    slow = site.runner(6)
    step = slow._step

    def beats() -> None:
        row = db_session.get(ComputeInstance, slow._instance().id)
        if row.stop_requested_at is None:
            step()
        else:
            row.last_heartbeat_at = site.now  # it doesn't confirm that it saved

    monkeypatch.setattr(slow, "_step", beats)
    compute_halt.pause(db_session, admin, reason="Off.", now=site.now)
    site.run(3)
    assert [job.state is ComputeJobState.QUEUED for job in cluster.members] == [True] * 5 + [False]
    compute_halt.resume(db_session, admin, reason="Back on.", now=site.now)
    site.run(5)
    assert cluster.state is RUNNING, cluster.state_reason
    assert clusters.LOST_EVENT not in _kinds(db_session, cluster)


# -- Machines that aren't alike ------------------------------------------------------------------------------------


def test_a_cluster_goes_on_where_it_ran_when_its_machines_differ(db_session, member, project, fleet) -> None:
    site = fleet(2)
    site.machines["m-01"].gpus = 4
    site.run(1)
    cluster = _cluster(db_session, member, project, 2)
    site.run(3)
    assert cluster.state is RUNNING and sorted(job.num_gpus for job in cluster.members) == [2, 4]
    for job in cluster.members:
        clusters.current(job).make_room_at = site.now
    db_session.flush()
    site.run(6)
    assert cluster.state is RUNNING and all(job.attempts == 2 for job in cluster.members), cluster.state_reason


def test_a_machine_that_was_never_rented_isnt_waited_for(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    row = clusters.current(cluster.members[0])
    row.make_room_at, row.state = site.now, ComputeInstanceState.CREATE_FAILED
    db_session.flush()
    assert not clusters.in_motion(db_session)


# -- Locks ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("why", ["silent", "crash"])
def test_a_heartbeat_that_may_give_up_a_machine_locks_the_cluster_first(
    db_session, member, project, fleet, why
) -> None:
    """Otherwise two machines that blame each other each hold their own row and wait for the other's."""
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    if why == "crash":
        site.runner(2).end(1)
        site.run(1 / 6)
    said = {"round": cluster.round, "silent": [2] if why == "silent" else []}
    runner = site.runner(1)._instance()
    sent = []

    def note(conn, cursor, statement, *rest) -> None:
        sent.append(statement)

    connection = db_session.connection()
    sa.event.listen(connection, "before_cursor_execute", note)
    runner_api.heartbeat(db_session, runner, {"cluster": said}, now=site.now + timedelta(seconds=5))
    sa.event.remove(connection, "before_cursor_execute", note)
    locks = next(n for n, text in enumerate(sent) if "FROM compute_clusters" in text and "FOR UPDATE" in text)
    writes = next(n for n, text in enumerate(sent) if text.startswith("UPDATE compute_instances"))
    assert locks < writes


def test_a_cluster_says_how_many_machines_lack_only_the_disk(db_session, member, project, fleet) -> None:
    site = fleet(4)
    small = [machine.name for machine in db_session.scalars(sa.select(PartnerMachine))][:2]
    cluster = _cluster(db_session, member, project, 3, disk_gb=64)
    for machine in db_session.scalars(sa.select(PartnerMachine)):
        machine.disk_free_gb = 40 if machine.name in small else 380
    db_session.flush()
    site.schedule()

    assert cluster.state is ComputeClusterState.QUEUED
    assert cluster.state_reason == (
        "Waiting: 2 machines that fit are switched on and may be used now, and it needs 3. "
        "2 more are online but have too little free disk (64 GB needed)."
    )
    found = partner_usage.without_disk(db_session, cluster.members[0], now=site.now)
    assert {machine.name for machine, _ in found} == set(small)


@pytest.mark.parametrize("which", ["all that start", "all but one that start", "all that could replace one"])
def test_machines_without_room_never_fail_the_cluster(db_session, member, project, fleet, which) -> None:
    others = clusters.MAX_LOSSES + 1
    starting = which != "all that could replace one"
    if starting:
        site = fleet(others)
        cluster = _cluster(db_session, member, project, 2)
        full = list(site.machines.values())[int(which == "all but one that start") :]
    else:
        site, cluster = _running(db_session, member, project, fleet, 2, others)
        used = {site.where(job) for job in cluster.members}
        full = [machine for name, machine in site.machines.items() if name not in used]
        site.machines[site.where(cluster.members[1])].on = False
    for machine in full:
        machine.no_room = True
    site.run(9)

    assert sum(machine.refusals for machine in full) >= min(others, len(full))
    assert cluster.state is (QUEUED if which == "all that start" else REPLACING), cluster.state_reason
    for machine in full:
        machine.no_room = False
    site.run(12)  # they rest for 10 minutes
    assert cluster.state is RUNNING, cluster.state_reason
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == (0 if which == "all that start" else 1)
