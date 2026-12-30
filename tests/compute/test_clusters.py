"""Cluster jobs from their submit to their end, on a made-up site (`tests.compute.fleet`): they start together, a lost
machine is replaced while the others keep theirs, a crash ends them, and other jobs make room or don't."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from krater import providers
from krater.compute import clusters, runner_api
from krater.compute.sif import Sif
from krater.db import get_session
from krater.models import (
    AuditEvent,
    ComputeCluster,
    ComputeClusterLink,
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeProviderSettings,
    PartnerMachine,
    ProjectComputeSettings,
)
from krater.partner import agent
from krater.providers.types import OfferQuery
from krater.services import compute_jobs, provider_settings, queue_priority
from krater.services.errors import InvalidState, ValidationFailed
from krater.web.app import create_app
from tests.compute.fleet import Fleet, new_key
from tests.compute.test_partner_provider import partner as partner_fixture
from tests.compute.test_scheduler import _submit
from tests.partner.support import STORE, TOKEN, poll_body

partner = partner_fixture

NOW = datetime(2026, 10, 11, 7, 0, tzinfo=UTC)
QUEUED, STARTING, RUNNING = ComputeClusterState.QUEUED, ComputeClusterState.STARTING, ComputeClusterState.RUNNING
REPLACING = ComputeClusterState.REPLACING


@pytest.fixture
def on(db_session, partner) -> ComputeProviderSettings:
    row = ComputeProviderSettings(provider="partner", max_cluster_machines=16)
    db_session.add(row)
    db_session.flush()
    return row


@pytest.fixture
def fleet(db_session, partner, on):
    sites, clock, client = partner

    def make(count: int) -> Fleet:
        clock.now = NOW
        return Fleet(db_session, sites, client, NOW, count)

    return make


def _job(db_session, member, project, *, now=NOW, **overrides) -> ComputeJob:
    spec = {"provider": "partner", "gpu_names": ("RTX 3090",), "target_microusd": 0, "max_microusd": 0, **overrides}
    return _submit(db_session, member, project, now=now, **spec)


def _cluster(db_session, member, project, machines: int, **overrides) -> ComputeCluster:
    return _job(db_session, member, project, machines=machines, num_gpus=2, **overrides).cluster


def _kinds(db_session, cluster) -> list[str]:
    stmt = (
        sa.select(ComputeEvent.kind)
        .join(ComputeJob, ComputeJob.id == ComputeEvent.job_id)
        .where(ComputeJob.cluster_id == cluster.id)
        .order_by(ComputeEvent.seq)
    )
    return list(db_session.scalars(stmt))


def _notices(db_session) -> list[str]:
    stmt = sa.select(AuditEvent.action).where(AuditEvent.action.like("compute_%"), AuditEvent.actor_id.is_(None))
    return sorted(db_session.scalars(stmt))


# -- Starting ----------------------------------------------------------------------------------------------------


def test_a_cluster_starts_on_all_its_machines_and_each_gets_the_others(db_session, member, project, fleet) -> None:
    site = fleet(4)
    cluster = _cluster(
        db_session, member, project, 3, command="python worker.py", machine_commands={1: "python main.py"}
    )
    assert [job.command for job in cluster.members] == ["python main.py", "python worker.py", "python worker.py"]
    site.run(3)

    assert cluster.state is RUNNING and cluster.round == 1 and cluster.restarts == 0
    assert len({site.where(job) for job in cluster.members}) == 3
    ready = site.runner(2).ready
    assert [peer["number"] for peer in ready["peers"]] == [1, 3]
    assert ready["peers"][0]["public_key"] == site.runner(1).key
    assert ready["peers"][0]["remote"] == site.runner(1).machine.addresses[0]["address"]
    assert ready["peers"][0]["local"] == site.runner(2).machine.addresses[0]["address"]
    assert all(job.num_gpus == 2 for job in cluster.members)


def test_a_machine_refusing_a_cluster_image_ends_the_other_members_too(db_session, member, project, fleet) -> None:
    site = fleet(2)
    cluster = _cluster(db_session, member, project, 2)
    site.schedule()

    [assignment] = poll(db_session, site.sites, site.now, machine="m-01")["jobs"]
    poll(
        db_session,
        site.sites,
        site.now + timedelta(seconds=30),
        machine="m-01",
        jobs=[
            {
                "id": assignment["id"],
                "phase": "interrupted",
                "detail": "the image failed verification",
                "image_unverified": True,
            }
        ],
    )
    site.now += timedelta(minutes=1)
    site.schedule()

    assert cluster.state is ComputeClusterState.FAILED
    assert all(job.state is ComputeJobState.FAILED for job in cluster.members)


def test_a_runtime_that_one_machine_already_had_is_refused(db_session, member, project, fleet) -> None:
    site = fleet(2)
    cluster = _cluster(db_session, member, project, 2)
    site.run(3)
    for job, ran in zip(cluster.members, (60, 30 * 60), strict=True):
        next(row for row in job.instances if row.is_live).run_seconds = ran

    with pytest.raises(ValidationFailed) as refused:
        compute_jobs.change_limits(db_session, member, job=cluster.members[0], now=site.now, max_runtime_minutes=20)
    assert "already run 30 minutes" in refused.value.errors["max_runtime_minutes"]
    compute_jobs.change_limits(db_session, member, job=cluster.members[0], now=site.now, max_runtime_minutes=31)
    assert [job.max_runtime_minutes for job in cluster.members] == [31, 31]


def test_renting_names_all_the_gpus_a_machine_gives_and_not_those_asked_for(db_session, member, project, fleet) -> None:
    site = fleet(2)
    cluster = _job(db_session, member, project, machines=2, num_gpus=1).cluster
    site.run(3)

    stmt = sa.select(ComputeEvent.message).join(ComputeJob, ComputeJob.id == ComputeEvent.job_id)
    said = db_session.scalars(stmt.where(ComputeJob.cluster_id == cluster.id, ComputeEvent.kind == "renting")).all()
    assert len(said) == 2 and all(each.startswith("Renting 2 × RTX 3090") for each in said)


def test_it_waits_until_all_are_free_and_has_none_before(db_session, member, project, fleet) -> None:
    site = fleet(3)
    single = _job(db_session, member, project)
    site.run(2)
    cluster = _cluster(db_session, member, project, 3)
    site.run(3)

    assert cluster.state is QUEUED and cluster.state_reason == "Gathering machines: 2 of 3 are free."
    assert all(job.state is ComputeJobState.QUEUED and not job.instances for job in cluster.members)
    compute_jobs.cancel_job(db_session, member, job=single, now=site.now)
    site.run(4)
    assert cluster.state is RUNNING


def test_too_few_machines_hold_nothing_back(db_session, member, project, fleet) -> None:
    site = fleet(2)
    cluster = _cluster(db_session, member, project, 3)
    single = _job(db_session, member, project)
    site.run(2)
    assert "it needs 3" in cluster.state_reason
    db_session.refresh(single)
    assert single.state is ComputeJobState.RUNNING


def test_machines_are_kept_free_for_the_next_cluster(db_session, member, project, fleet, on) -> None:
    site = fleet(2)
    running = _job(db_session, member, project, max_runtime_minutes=300)
    site.run(2)
    cluster = _cluster(db_session, member, project, 2)
    long, short = _job(db_session, member, project), _job(db_session, member, project, max_runtime_minutes=30)
    site.run(2)
    for job in (long, short, running):
        db_session.refresh(job)
    assert long.state is ComputeJobState.QUEUED and short.state is ComputeJobState.RUNNING
    assert cluster.state is QUEUED

    on.cluster_holds_machines = False
    site.run(2)
    db_session.refresh(long)
    assert long.state is ComputeJobState.RUNNING


def test_a_job_before_it_in_the_queue_isnt_held_back(db_session, admin, member, project, fleet) -> None:
    site = fleet(2)
    _job(db_session, member, project)
    site.run(2)
    _cluster(db_session, member, project, 2)
    first = _job(db_session, member, project)
    queue_priority.set_for_job(db_session, admin, first, 5, reason="Urgent.")
    site.run(2)
    db_session.refresh(first)
    assert first.state is ComputeJobState.RUNNING


def test_one_cluster_of_a_project_runs_at_a_time(db_session, member, project, fleet) -> None:
    site = fleet(4)
    first = _cluster(db_session, member, project, 2)
    second = _cluster(db_session, member, project, 2)
    for job in second.members:  # not in the same moment
        job.queued_at += timedelta(seconds=1)
    site.run(3)
    assert first.state is RUNNING and second.state is QUEUED and "one cluster at a time" in second.state_reason


# -- Losing a machine ------------------------------------------------------------------------------------------------


def _running(db_session, member, project, fleet, machines: int, spares: int, **overrides):
    site = fleet(machines + spares)
    cluster = _cluster(db_session, member, project, machines, **overrides)
    site.run(3)
    assert cluster.state is RUNNING
    return site, cluster


def test_a_lost_machine_is_replaced_and_the_others_keep_theirs(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    before = {job.cluster_number: site.where(job) for job in cluster.members}
    keys = {n: site.runner(n).key for n in (1, 3)}
    attempts = {job.cluster_number: job.attempts for job in cluster.members}
    for number, steps in {1: [100, 200, 300], 3: [200, 300]}.items():
        site.runner(number).machine.steps = steps
    lost = site.machines[before[2]]
    spare = next(m for name, m in site.machines.items() if name not in before.values())
    spare.steps = [100, 200]  # what was stored
    lost.on = False
    lost_at = site.now
    while cluster.state is RUNNING:
        site.run(1 / 6)
    assert site.now - lost_at <= timedelta(seconds=70)
    assert cluster.state is ComputeClusterState.REPLACING and cluster.round == 2
    site.run(2)

    assert cluster.state is RUNNING and cluster.restarts == 1 and cluster.resume_step == 200
    after = {job.cluster_number: site.where(job) for job in cluster.members}
    assert after == {1: before[1], 2: spare.name, 3: before[3]}
    assert {n: site.runner(n).key for n in (1, 3)}.items() & keys.items() == set()
    assert {job.cluster_number: job.attempts for job in cluster.members} == {**attempts, 2: 2}
    assert site.runner(1).ready["resume_step"] == 200
    assert _notices(db_session) == [clusters.AUDIT_LOST, clusters.AUDIT_BACK]


def test_a_machine_that_dies_while_all_start_again_is_replaced_soon(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 4, 0)
    off = [site.where(cluster.members[n]) for n in (1, 2)]
    _switch_off(site, cluster, 2)
    while cluster.state is RUNNING:
        site.run(1 / 6)
    site.run(1)
    _switch_off(site, cluster, 3)  # they wait for a machine 2, and no links are up that could tell
    second = site.now
    while _kinds(db_session, cluster).count(clusters.LOST_EVENT) < 2 and site.now - second < timedelta(minutes=10):
        site.run(1 / 6)
    assert timedelta(seconds=90) <= site.now - second <= timedelta(minutes=3)
    for name in off:
        site.machines[name].on = True
    site.run(8)
    assert cluster.state is RUNNING


def test_no_machine_is_given_up_for_an_outage_while_all_start_again(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 4, 0)
    _switch_off(site, cluster, 2)
    while cluster.state is RUNNING:
        site.run(1 / 6)
    runners = [site.runner(n) for n in (1, 3, 4)]
    steps = [runner._step for runner in runners]
    for runner in runners:
        runner._step = lambda: None  # nobody gets through to Krater
    site.run(3)
    for runner, step in zip(runners, steps, strict=True):  # they come back one after another
        runner._step = step
        site.run(1 / 3)
    site.run(3)
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == 1 and cluster.state is REPLACING


def test_weave_is_asked_before_a_cluster_is_locked(db_session, member, project, fleet, monkeypatch) -> None:
    from krater.compute.scheduler import Scheduler

    order: list[str] = []
    asked, locked = Scheduler._held_for_verification, clusters.lock

    def _ask(self, project):
        if project.id not in self._held:
            order.append("asked")
        return asked(self, project)

    def _lock(session, cluster_id):
        order.append("locked")
        return locked(session, cluster_id)

    site = fleet(3)
    _cluster(db_session, member, project, 3)
    monkeypatch.setattr(Scheduler, "_held_for_verification", _ask)
    monkeypatch.setattr("krater.compute.cluster_schedule.clusters.lock", _lock)
    site.run(1)
    assert "asked" in order and order[order.index("asked") + 1] == "locked"


def test_a_machine_that_only_lost_krater_runs_on(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    quiet = site.runner(2)
    quiet._step = lambda: None  # its command and its links run; Krater hears nothing
    site.run(20)
    assert cluster.state is RUNNING and cluster.round == 1


def test_a_portal_that_was_away_loses_no_machine(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    site.now += timedelta(minutes=4)
    site.run(2)
    assert cluster.state is RUNNING and cluster.round == 1


def test_machines_that_dont_hear_one_start_again_then_replace_it(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    bad = site.where(cluster.members[1])
    site.unheard = bad
    site.run(2)
    assert _kinds(db_session, cluster).count(clusters.FAULT_EVENT) == 1 and site.where(cluster.members[1]) == bad
    site.run(4)
    assert cluster.state is RUNNING and site.where(cluster.members[1]) not in (None, bad)


def test_the_partner_takes_one_machine_back(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    site.machines[site.where(cluster.members[0])].available = False
    site.run(5)
    assert cluster.state is RUNNING and cluster.restarts == 1


def test_a_smaller_job_makes_room_for_a_lost_machine_and_goes_first_after(
    db_session, admin, member, project, fleet
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    single = _job(db_session, member, project, now=site.now)
    site.run(2)
    waiting = _job(db_session, member, project, now=NOW - timedelta(hours=1), num_gpus=2)
    queued_at = single.queued_at
    site.machines[site.where(cluster.members[1])].on = False
    site.run(8)

    db_session.refresh(single)
    assert cluster.state is RUNNING and single.state is ComputeJobState.QUEUED
    assert single.queued_at == queued_at and single.made_room_at is not None
    line = [job for job, _ in queue_priority.queue(db_session)]
    assert line == [single, waiting]
    row = db_session.scalar(sa.select(ComputeInstance).where(ComputeInstance.job_id == single.id))
    assert row.last_synced_at is not None and row.destroy_reason == "made room for a cluster"


@pytest.mark.parametrize("why", ["priority", "switch"])
def test_a_job_that_may_stay_stays_and_the_cluster_gives_up(
    db_session, admin, member, project, fleet, on, why, monkeypatch
) -> None:
    monkeypatch.setattr(clusters, "REPLACE_LIMIT", timedelta(minutes=8))  # an hour takes the test too long
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    single = _job(db_session, member, project, now=site.now)
    if why == "priority":
        queue_priority.set_for_job(db_session, admin, single, 4, reason="It matters more.")
    else:
        on.cluster_stops_to_replace = False
    site.run(2)
    site.machines[site.where(cluster.members[1])].on = False
    site.run(6)
    db_session.refresh(single)
    assert single.state is ComputeJobState.RUNNING and cluster.state is ComputeClusterState.REPLACING
    if why == "switch":
        return  # how it gives up is the same
    keeper = site.runner(1)
    site.run(6)
    assert cluster.state is QUEUED and "cluster_gave_up" in _kinds(db_session, cluster) and keeper.saved
    assert cluster.state_reason == "Gathering machines: 1 of 2 are free."
    assert all(job.state is ComputeJobState.QUEUED for job in cluster.members)
    assert queue_priority.queue(db_session)[0][0].cluster_id == cluster.id


def test_a_machine_that_clusters_lose_twice_gets_no_more_of_them(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    name = site.where(cluster.members[1])
    for _ in range(2):
        site.machines[name].on = False
        site.run(3)
        site.machines[name].on = True
        site.machines[name].jobs.clear()
        site.machines[name].runners.clear()
        site.run(4)
    machine = db_session.scalar(sa.select(PartnerMachine).where(PartnerMachine.machine_key == name))
    assert machine.cluster_benched_at is not None and cluster.state is ComputeClusterState.REPLACING
    single = _job(db_session, member, project, now=site.now)
    site.run(2)
    assert site.where(single) == name  # other jobs still run there


def test_five_losses_in_an_hour_end_it(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 6)
    for _ in range(5):
        site.machines[site.where(cluster.members[1])].on = False
        site.run(4)
    assert cluster.state is ComputeClusterState.FAILED and "lost machines 5 times" in cluster.state_reason


def _switch_off(site, cluster, *numbers: int) -> None:
    for number in numbers:
        site.machines[site.where(cluster.members[number - 1])].on = False


def test_partner_machines_cost_the_project_and_not_the_organizations_caps(db_session, member, project, fleet) -> None:
    from krater.models import ComputeSettings
    from krater.services import budget, compute_halt

    assert providers.unbilled() == ["partner"]
    site, _ = _running(db_session, member, project, fleet, 3, 0)
    site.run(15)
    db_session.get(ComputeSettings, 1).org_daily_cap_cents = 1
    db_session.flush()
    snapshot = budget.latest_snapshot(db_session, project)
    assert snapshot.estimated_spend_cents >= 10 and snapshot.list_spend_cents == 0
    assert compute_halt.spend_since(db_session, None) == {project.id: snapshot.estimated_spend_cents}
    assert compute_halt.halt_reason(db_session, site.now) is None


def test_a_power_cut_is_one_loss(db_session, member, project, fleet) -> None:
    """Five machines in one moment: it waits for others and goes on, where five losses one by one would end it."""
    site, cluster = _running(db_session, member, project, fleet, 12, 5)
    _switch_off(site, cluster, 2, 4, 6, 8, 10)
    site.run(12)
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == 5
    assert clusters._losses_since(db_session, cluster, site.now - timedelta(hours=1)) == 1
    assert cluster.state is RUNNING


def test_it_waits_for_all_it_lost_and_keeps_the_one_there_is(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 5, 1)
    [spare] = set(site.machines) - {site.where(job) for job in cluster.members}
    off = [site.where(cluster.members[n]) for n in (1, 2)]
    _switch_off(site, cluster, 2, 3)
    site.run(8)
    assert cluster.state is REPLACING and cluster.held_machines == 1
    assert cluster.members[1].state_reason == "Waiting for 2 other machines. Krater keeps 1 for it so far."
    single = _job(db_session, member, project, now=site.now)
    site.run(4)
    assert single.state is ComputeJobState.QUEUED  # not on the one that is kept
    site.machines[off[0]].on = True
    site.run(10)
    assert cluster.state is RUNNING and spare in {site.where(job) for job in cluster.members}


@pytest.mark.parametrize(
    ("spares", "lost", "says"),
    [
        (2, (2, 3), "Waiting for 2 other machines: 1 of them is free now, and the jobs on the rest must end first."),
        (1, (2,), "Waiting for another machine's job to end."),
    ],
)
def test_the_page_doesnt_promise_a_machine_whose_job_stays(
    db_session, admin, member, project, fleet, spares, lost, says
) -> None:
    site, cluster = _running(db_session, member, project, fleet, 5, spares)
    single = _job(db_session, member, project, now=site.now)
    queue_priority.set_for_job(db_session, admin, single, 5, reason="It matters more.")
    site.run(2)
    _switch_off(site, cluster, *lost)
    site.run(6)
    db_session.refresh(single)
    assert cluster.state is REPLACING and single.state is ComputeJobState.RUNNING
    assert cluster.members[1].state_reason == says


def test_a_smaller_job_makes_room_when_that_makes_it_enough(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 5, 2)
    single = _job(db_session, member, project, now=site.now)
    site.run(2)
    assert single.state is ComputeJobState.RUNNING
    _switch_off(site, cluster, 2, 3)
    site.run(12)
    db_session.refresh(single)
    assert cluster.state is RUNNING and single.state is ComputeJobState.QUEUED


@pytest.mark.parametrize("free", [False, True])
def test_the_wait_for_another_machine_costs_nothing_where_an_admin_chose_so(
    db_session, member, project, fleet, on, free
) -> None:
    on.cluster_wait_is_free = free
    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    name = site.where(cluster.members[1])
    keeper = clusters.current(cluster.members[0])
    site.machines[name].on = False
    site.run(5)
    assert cluster.state is REPLACING
    before = (keeper.run_seconds, keeper.accrued_microusd)
    site.run(8)
    after = (keeper.run_seconds, keeper.accrued_microusd)
    assert after == before if free else after[0] >= before[0] + 7 * 60 and after[1] > before[1]
    site.machines[name].on = True
    site.run(6)
    assert cluster.state is RUNNING
    site.run(2)
    assert keeper.run_seconds > after[0] and keeper.accrued_microusd > after[1]
    assert keeper.run_seconds < after[0] + 10 * 60  # the wait isn't counted later either


@pytest.mark.parametrize("why", ["off", "fewer", "access"])
def test_a_cluster_in_the_queue_waits_while_an_admin_doesnt_allow_it(
    db_session, admin, member, project, fleet, on, why
) -> None:
    site = fleet(3)
    cluster = _cluster(db_session, member, project, 3)
    for job in cluster.members:
        job.max_wait_minutes, job.on_max_wait = 5, ComputeEscalation.CANCEL
    if why == "access":
        provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="No more.")
    else:
        on.max_cluster_machines = None if why == "off" else 2
    db_session.flush()
    site.run(8)  # longer than its max wait
    assert cluster.state is QUEUED and not any(job.instances for job in cluster.members)
    says = {"off": "turned off", "fewer": "2 machines at most, and this one needs 3", "access": "may not use"}
    assert says[why] in cluster.state_reason
    if why == "access":
        provider_settings.set_allowed(db_session, admin, project, ["partner"], reason="Again.")
    else:
        on.max_cluster_machines = 16
    db_session.flush()
    site.run(4)
    assert cluster.state is RUNNING


def test_one_that_runs_goes_on_though_an_admin_turned_them_off(db_session, member, project, fleet, on) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    on.max_cluster_machines = None
    _switch_off(site, cluster, 2)
    site.run(10)
    assert cluster.state is RUNNING


def test_two_machines_lost_at_once_begin_one_round(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 4, 2)
    for member_job in cluster.members[1:3]:
        clusters.current(member_job).destroy_requested_at = site.now
        member_job.state = ComputeJobState.QUEUED
    db_session.flush()
    clusters.settle(db_session, cluster.id, now=site.now)
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == 2 and cluster.round == 2


def test_a_cluster_whose_checkpoints_are_overdue_gives_one_warning(db_session, member, project, fleet) -> None:
    from krater.compute import checkpoint_watch
    from krater.storage import FakeObjectStore

    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    store, later = FakeObjectStore(), site.now + timedelta(minutes=40)
    assert checkpoint_watch.warn_overdue(db_session, store, now=later) == 1
    assert checkpoint_watch.warn_overdue(db_session, store, now=later) == 0
    warned = db_session.scalars(
        sa.select(AuditEvent).where(AuditEvent.action == compute_jobs.AUDIT_CHECKPOINT_OVERDUE)
    ).one()
    assert warned.payload["job_name"] == cluster.name
    cluster.restarts += 1  # it runs again, and still stores nothing
    db_session.flush()
    assert checkpoint_watch.warn_overdue(db_session, store, now=later) == 1


def _idle_notices(db_session) -> list[dict]:
    stmt = sa.select(AuditEvent).where(AuditEvent.action == compute_jobs.AUDIT_JOB_IDLE)  # in no order: one transaction
    return [event.payload for event in db_session.scalars(stmt)]


def _use(site: Fleet, util: float, *numbers: int) -> None:
    for runner in site.runners():
        if not numbers or runner.number in numbers:
            runner.util = util


@pytest.fixture
def warns_soon(db_session, project) -> None:
    """After 6 minutes: the made-up site moves in steps of 10 seconds."""
    db_session.merge(ProjectComputeSettings(project_id=project.id, job_idle_warn_minutes=6))
    db_session.flush()


def test_a_cluster_that_still_gets_its_files_is_not_idle(db_session, member, project, fleet, warns_soon) -> None:
    from krater.compute import checkpoint_watch, preparing
    from krater.storage import FakeObjectStore

    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    store = FakeObjectStore()
    _use(site, 0)
    site.runner(1).files = site.runner(2).files = (0, 100)
    site.run(8)
    site.runner(1).files = None  # it has its own, and waits for the other
    site.run(8)
    assert _idle_notices(db_session) == []
    assert checkpoint_watch.warn_overdue(db_session, store, now=site.now + timedelta(hours=1)) == 0

    last = site.now
    site.runner(2).files = None
    site.run(5)
    assert preparing.command_since(cluster.members[0]) == last
    assert _idle_notices(db_session) == []
    site.run(3)
    (said,) = _idle_notices(db_session)
    assert said["machines"] == 2 and said["idle_machines"] == [1, 2]
    assert checkpoint_watch.warn_overdue(db_session, store, now=last + timedelta(minutes=24)) == 0
    assert checkpoint_watch.warn_overdue(db_session, store, now=last + timedelta(minutes=26)) == 1


def test_a_cluster_with_idle_gpus_gives_one_warning(db_session, member, project, fleet, warns_soon) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    _use(site, 0, 1, 2)
    site.run(2)
    _use(site, 0, 3)  # a little later: still one message, with all three
    site.run(12)

    (said,) = _idle_notices(db_session)
    rows = [clusters.current(job) for job in cluster.members]
    assert said["idle_machines"] == [1, 2, 3] and said["job_name"] == cluster.name
    assert said["job_id"] == str(cluster.members[0].id)
    assert said["hourly_microusd"] == sum(row.full_microusd for row in rows)
    assert _kinds(db_session, cluster).count("idle_warning") == 3  # one on each machine's page

    _use(site, 90)
    site.run(2)
    _use(site, 0)
    site.run(8)
    assert len(_idle_notices(db_session)) == 2  # busy in between


def test_some_idle_machines_are_named_and_all_of_them_are_news(db_session, member, project, fleet, warns_soon) -> None:
    site, cluster = _running(db_session, member, project, fleet, 4, 0)
    _use(site, 0, 2, 4)
    site.run(8)
    (said,) = _idle_notices(db_session)
    assert said["idle_machines"] == [2, 4] and said["machines"] == 4
    assert said["whole_id"] == str(cluster.id)
    assert said["job_id"] == str(cluster.members[1].id)  # the link opens an idle machine's log

    _use(site, 0, 1)
    site.run(8)
    assert len(_idle_notices(db_session)) == 1
    _use(site, 0, 3)
    site.run(12)
    assert sorted(each["idle_machines"] for each in _idle_notices(db_session)) == [[1, 2, 3, 4], [2, 4]]


def test_idle_time_counts_anew_when_a_lost_machine_is_replaced(db_session, member, project, fleet, warns_soon) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    _use(site, 0)
    site.run(4)
    site.machines[site.where(cluster.members[1])].on = False
    while cluster.restarts == 0:
        site.run(1 / 6)
    _use(site, 0)
    site.run(5)
    assert _idle_notices(db_session) == []
    site.run(3)
    assert len(_idle_notices(db_session)) == 1


def test_a_machine_that_gets_the_rounds_checkpoint_holds_the_count_for_all(db_session, copying) -> None:
    from krater.compute import preparing

    site, cluster = copying(2, 0)
    _save(site, 100, 200)
    site.run(1)
    assert preparing.command_since(cluster.members[0]) == cluster.round_started_at
    row = clusters.current(cluster.members[1])
    link = db_session.get(ComputeClusterLink, row.id)
    cluster.fetch, link.steps = [{"machine": 2, "step": 200, "from": 1}], [100]
    preparing.note(db_session, row, None, now=row.last_heartbeat_at)
    assert preparing.command_since(cluster.members[0]) is None
    site.run(1)  # it says that it has the step now
    assert preparing.command_since(cluster.members[0]) > cluster.round_started_at


def test_a_machine_of_a_cluster_deletes_its_own_steps_and_nothing_else(db_session, member, project, fleet) -> None:
    from krater.services.errors import NotAllowed
    from krater.storage import FakeObjectStore

    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    store = FakeObjectStore()
    instance = runner_api.authenticate(db_session, site.runner(1).token)
    names = ("checkpoints/step-8/DONE", "checkpoints/best.pt", "outputs/step-8/DONE")
    for job in cluster.members:
        for name in names:
            store.put(f"projects/{job.project_id}/jobs/{job.id}/{name}", content_type="", size_bytes=1)
    for area, name in (("checkpoints", "best.pt"), ("outputs", "step-8/DONE"), ("workspace", "step-8/DONE")):
        with pytest.raises(NotAllowed):
            runner_api.delete_files(store, instance, area, [name])
    with pytest.raises(ValidationFailed):
        runner_api.delete_files(store, instance, "checkpoints", ["step-8/../best.pt"])
    assert len(store.list_prefix("projects/")) == 6
    assert runner_api.delete_files(store, instance, "checkpoints", ["step-8/DONE"]) == 1
    left = {item.key for item in store.list_prefix("projects/")}
    assert len(left) == 5 and not any(str(instance.job_id) in key and "checkpoints/step-8" in key for key in left)


# -- Copies of checkpoints ----------------------------------------------------------------------------------------


@pytest.fixture
def copying(db_session, member, project, fleet):
    """A running cluster whose machines copy their checkpoints, on a site with spares."""

    def make(machines: int, spares: int, **overrides):
        site = fleet(machines + spares)
        site.copying = True
        cluster = _cluster(db_session, member, project, machines, **overrides)
        site.run(3)
        assert cluster.state is RUNNING
        return site, cluster

    return make


def _save(site: Fleet, *steps: int, numbers=None) -> None:
    for runner in site.runners():
        if numbers is None or runner.number in numbers:
            for step in steps:
                runner.save(step)


def _same_run(site: Fleet, step: int) -> bool:
    return len({runner.steps[step] for runner in site.runners()}) == 1


def test_a_lost_machines_part_comes_back_from_another_machine(db_session, copying) -> None:
    site, cluster = copying(3, 1)
    _save(site, 100)
    assert clusters.protection(db_session, cluster) == {"step": None, "newest": None}
    site.run(1)
    assert clusters.protection(db_session, cluster) == {"step": 100, "newest": 100}
    _save(site, 200, numbers=(1, 3))  # it was lost while the machines saved
    lost = site.runner(2).machine
    lost.on = False
    site.run(5)
    assert cluster.state is RUNNING and cluster.resume_step == 100
    assert site.runner(1).ready["fetch"] == [{"machine": 2, "step": 100, "from": 3}] and _same_run(site, 100)
    # Until the copy that was on the lost machine is made again, another loss would cost more. That comes first.
    site.run(1)
    assert clusters.protection(db_session, cluster) == {"step": 100, "newest": 100}


def test_a_heartbeat_that_would_wait_for_the_cluster_answers_without_it(db_session, copying, monkeypatch) -> None:
    """Its machine's own row is written by then. Who has the cluster may want that row next: neither would go on."""
    site, cluster = copying(3, 1)
    _save(site, 100)
    with monkeypatch.context() as held:
        held.setattr(clusters, "lock_if_free", lambda session, cluster_id: None)
        site.run(2)
        assert cluster.state is RUNNING and cluster.copy_step is None

    said: list[str] = []

    @sa.event.listens_for(db_session.connection(), "before_cursor_execute")
    def _note(conn, cursor, statement, *args) -> None:
        said.append(statement)

    assert clusters.lock_if_free(db_session, cluster.id) is cluster
    assert "FOR UPDATE SKIP LOCKED" in said[-1]
    sa.event.remove(db_session.connection(), "before_cursor_execute", _note)
    site.run(2)
    assert clusters.protection(db_session, cluster)["step"] == 100


def test_a_machine_that_comes_back_with_an_old_runs_step_doesnt_mix_it_in(db_session, copying) -> None:
    site, cluster = copying(3, 1)
    _save(site, 100)
    site.run(1)
    _save(site, 200)
    site.run(1)
    away = site.runner(2).machine  # it has everybody's copies of the first run's step 200
    assert away.copies[str(cluster.id)][1][200] == (1, 1)
    away.on = False
    for number in (1, 3):  # the others' disks lose it, so all go on from 100
        site.runner(number).steps.pop(200)
        for steps in site.runner(number)._copies().values():
            steps.pop(200, None)
    site.run(5)
    assert cluster.resume_step == 100 and cluster.round == 2
    _save(site, 200)
    away.jobs, away.runners, away.on = {}, {}, True
    site.runner(3).machine.on = False
    site.run(6)
    assert cluster.state is RUNNING and _same_run(site, cluster.resume_step)


def test_after_the_window_each_goes_on_from_its_own_disk(db_session, copying) -> None:
    site, cluster = copying(3, 0, max_runtime_minutes=20 * 60)
    where = {job.cluster_number: site.where(job) for job in cluster.members}
    site.now = NOW.replace(hour=13, minute=20)
    site.run(1)
    _save(site, 100)
    site.run(40)
    assert cluster.state is QUEUED and not site.runners()
    site.now = NOW + timedelta(days=1)
    for machine in site.machines.values():
        site._poll(machine)
    site.run(5)
    assert cluster.state is RUNNING and cluster.resume_step == 100
    assert {job.cluster_number: site.where(job) for job in cluster.members} == where
    assert all(each["machine"] == each["from"] for each in cluster.fetch) and len(cluster.fetch) == 3


def test_a_free_machine_with_the_copies_comes_before_others(db_session, copying) -> None:
    site, cluster = copying(2, 2)
    spare = max(set(site.machines) - {site.where(job) for job in cluster.members})
    site.machines[spare].copies[str(cluster.id)] = {}
    site.run(1)
    site.runner(2).machine.on = False
    site.run(4)
    assert cluster.state is RUNNING and site.where(cluster.members[1]) == spare


def test_a_copy_that_cant_be_had_isnt_tried_for_ever(db_session, copying) -> None:
    site, cluster = copying(3, 1)
    _save(site, 100)
    site.stored = {n: {100: 1} for n in (1, 2, 3)}
    site.run(1)
    _save(site, 200)
    site.run(1)
    site.broken = {1, 2, 3}
    site.runner(2).machine.on = False
    site.run(8)
    assert _kinds(db_session, cluster).count("cluster_copy_failed") == 3
    assert cluster.state is RUNNING and cluster.resume_step == 100
    assert site.runner(1).ready["fetch"] == [{"machine": 2, "step": 100, "from": 0}]
    assert cluster.failed_copies == []


def test_a_cluster_ends_rather_than_begin_from_nothing(db_session, copying) -> None:
    site, cluster = copying(3, 1)
    _save(site, 100)
    site.run(1)
    site.broken = {1, 2, 3}
    site.runner(2).machine.on = False
    site.run(8)
    assert cluster.state is ComputeClusterState.FAILED and "checkpoint of step 100" in cluster.state_reason


def test_a_machine_with_a_full_disk_makes_way_for_another_one(db_session, copying) -> None:
    """The copy is good: going on without it would take all of them back to an older step."""
    site, cluster = copying(3, 2)
    site.stored = {n: {50: 1} for n in (1, 2, 3)}
    _save(site, 100)
    site.run(1)
    free = set(site.machines) - {site.where(job) for job in cluster.members}
    site.full = {min(free)}  # Krater takes this one first
    site.runner(2).machine.on = False
    site.run(8)
    assert cluster.state is RUNNING and cluster.resume_step == 100 and _same_run(site, 100)
    assert site.where(cluster.members[1]) == max(free)
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) == 2 and cluster.failed_copies == []


def test_without_another_machine_a_full_one_doesnt_end_the_cluster(db_session, copying) -> None:
    site, cluster = copying(3, 1)
    site.stored = {n: {50: 1} for n in (1, 2, 3)}
    _save(site, 100)
    site.run(1)
    [spare] = set(site.machines) - {site.where(job) for job in cluster.members}
    site.full = {spare}
    site.runner(2).machine.on = False
    site.run(30)
    assert cluster.state is clusters.ComputeClusterState.REPLACING
    assert all(100 in site.runner(number).steps for number in (1, 3))
    assert _kinds(db_session, cluster).count(clusters.LOST_EVENT) <= 3


def test_the_copies_go_when_the_cluster_is_over(db_session, copying) -> None:
    site, cluster = copying(2, 0)
    _save(site, 100)
    site.run(1)
    assert all(str(cluster.id) in machine.copies for machine in site.machines.values())
    assert {row.clusters[0] for row in db_session.scalars(sa.select(PartnerMachine))} == {str(cluster.id)}
    for runner in site.runners():
        runner.end(0)
    site.run(2)
    assert cluster.state is ComputeClusterState.SUCCEEDED
    assert not any(machine.copies for machine in site.machines.values())
    assert clusters.protection(db_session, cluster) is None


def test_a_new_runner_beside_old_ones_gets_all_from_storage_first(db_session, member, project, fleet) -> None:
    """A deploy while the cluster runs: the machine that comes in has a runner that copies, the others' can't."""
    site, cluster = _running(db_session, member, project, fleet, 2, 1)
    site.runner(1).machine.steps = [100]
    site.runner(2).machine.on = False
    new = next(m for m in site.machines.values() if not m.jobs)
    site.run(1)
    row = site.runner(1)._instance()
    other = next(i for i in cluster.members[1].instances)
    body = {"public_key": new_key(), "addresses": new.addresses, "steps": [], "stored": [100], "fetches": True}
    assert clusters.join(db_session, other, body, now=site.now)["state"] == "restore"
    answer = clusters.join(db_session, other, {**body, "steps": [100], "fetches": False}, now=site.now)
    assert answer["state"] in ("wait", "ready") and db_session.get(ComputeClusterLink, row.id).fetches is False


def test_a_new_runner_that_joins_before_an_old_one_gets_all_from_storage_too(
    db_session, member, project, fleet
) -> None:
    """Else they would begin from nothing, and the new one would take the DONE from all that it has in storage."""
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    old, new = (site.runner(number)._instance() for number in (1, 2))
    db_session.execute(sa.delete(ComputeClusterLink))  # as on machines that it gets from the queue
    db_session.expire_all()
    clusters._next_round(db_session, cluster, "again", now=site.now)
    old_says = {"public_key": new_key(), "addresses": [_address("10.0.0.1")], "steps": [100]}
    new_says = {"public_key": new_key(), "addresses": [_address("10.0.0.2")], "steps": [], "stored": [100]}
    assert clusters.join(db_session, new, {**new_says, "fetches": True}, now=site.now)["state"] == "wait"
    assert clusters.join(db_session, old, old_says, now=site.now)["state"] == "wait"
    assert clusters.join(db_session, new, {**new_says, "fetches": True}, now=site.now)["state"] == "restore"
    answer = clusters.join(db_session, new, {**new_says, "steps": [100], "fetches": False}, now=site.now)
    assert answer["state"] == "ready" and answer["resume_step"] == 100


def test_machines_that_restored_all_fetch_again_once_no_old_runner_is_left(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    instances = [site.runner(number)._instance() for number in (1, 2)]
    for instance in instances:  # as after a round beside an old runner
        db_session.get(ComputeClusterLink, instance.id).fetches = False
    clusters._next_round(db_session, cluster, "again", now=site.now)
    for instance, steps, stored in zip(instances, ([200], []), ([100], [100]), strict=True):
        body = {"public_key": new_key(), "addresses": [_address(f"10.0.0.{len(steps) + 1}")], "steps": steps}
        answer = clusters.join(db_session, instance, {**body, "stored": stored, "fetches": True}, now=site.now)
    assert answer["state"] == "ready" and answer["resume_step"] == 100
    assert [(each["machine"], each["from"]) for each in answer["fetch"]] == [(1, 0), (2, 0)]


def test_a_runner_hears_which_stored_steps_may_go(db_session, copying) -> None:
    site, cluster = copying(2, 0)
    _save(site, 100, 200)
    site.stored = {1: {100: 1}, 2: {100: 1, 200: 1}}
    site.run(1)
    runner = site.runner(1)
    said = {"round": 1, "silent": [], **runner._have()}
    answer = clusters.beat(db_session, runner._instance(), said, now=site.now)
    assert answer["stored"] == 100 and answer["safe"] == 200


# -- The image in advance ----------------------------------------------------------------------------------------------


@pytest.fixture
def image(monkeypatch) -> Sif:
    found = Sif(key="images/x.sif", sha256="ab" * 32, bytes=5 << 30)
    monkeypatch.setattr("krater.compute.sif.for_job", lambda job: found)
    return found


def test_the_next_machines_get_a_running_clusters_image(db_session, member, project, fleet, image) -> None:
    site = fleet(5)
    for machine in site.machines.values():
        machine.images = []
    cluster = _cluster(db_session, member, project, 2)
    site.run(5)
    theirs = {site.where(job) for job in cluster.members}
    offered = {name: machine.ahead for name, machine in site.machines.items() if machine.ahead}
    assert len(offered) == 2 and not offered.keys() & theirs
    assert cluster.spares == [f"PTN-4821/{name}" for name in sorted(offered)]
    [link] = next(iter(offered.values()))
    assert (link["sha256"], link["bytes"]) == (image.sha256, image.bytes) and image.key in link["url"]
    # One has it now: no more links for it, and it comes before the other when a machine is lost.
    has = max(offered)
    site.machines[has].images = [image.sha256]
    site.run(2)
    assert site.machines[has].ahead == [] and has in cluster.spares[0]
    site.runner(2).machine.on = False
    site.run(5)
    assert cluster.state is RUNNING and site.where(cluster.members[1]) == has


def test_an_unapproved_machine_gets_no_image_and_no_place(db_session, member, project, fleet, image) -> None:
    site = fleet(3)
    for machine in site.machines.values():
        machine.images = []
    cluster = _cluster(db_session, member, project, 2)
    site.run(5)
    [spare] = cluster.spares
    row = db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == spare.split("/")[1])).one()
    # An admin cancels its token before the next pass takes it off the cluster's list.
    row.token_sha256, row.site_token_ok = None, False
    db_session.flush()
    body = {**poll_body(row.machine_key), "images": []}
    answer = agent.poll(db_session, site.sites, TOKEN, body, store=STORE, now=site.now)
    assert answer["prefetch"] == [] and cluster.spares == [spare]
    assert spare not in {each.offer.machine_id for each in site.client.cluster_machines(OfferQuery(num_gpus=2))}


def test_an_image_goes_to_no_machine_without_a_reason(db_session, member, project, fleet, image) -> None:
    site = fleet(4)
    cluster = _cluster(db_session, member, project, 2)
    site.run(4)
    spare = next(m for m in site.machines.values() if not m.jobs)
    assert len(cluster.spares) == 2 and spare.ahead == []  # its agent is from before images in advance
    spare.images, spare.available = [], False
    site._poll(spare)
    assert spare.ahead == []  # the partner uses it
    spare.available = True
    site.run(2)
    assert spare.ahead
    for runner in site.runners():
        runner.end(0)
    site.run(3)
    assert cluster.is_final and spare.ahead == []


def test_a_machine_that_would_have_to_make_room_gets_the_image_too(
    db_session, admin, member, project, fleet, image
) -> None:
    """The one that a lost machine's place would go to is known before, also when a small job runs there."""
    site = fleet(3)
    site.machines["m-03"].images = []
    cluster = _cluster(db_session, member, project, 2)
    site.run(3)
    _job(db_session, member, project, now=site.now)
    site.run(3)
    assert site.machines["m-03"].jobs and cluster.spares == ["PTN-4821/m-03"] and site.machines["m-03"].ahead


@pytest.fixture
def images(monkeypatch) -> dict[str, Sif]:
    """Each job has an image of its own, by the job's name."""
    found: dict[str, Sif] = {}

    def _of(job: ComputeJob) -> Sif:
        name = job.name.split(" (")[0]  # a cluster's machines have one image
        sha256 = hashlib.sha256(name.encode()).hexdigest()
        return found.setdefault(name, Sif(key=f"images/{name}.sif", sha256=sha256, bytes=5 << 30))

    monkeypatch.setattr("krater.compute.sif.for_job", _of)
    return found


def _full_site(db_session, member, project, fleet):
    """Three machines, all with a job, whose agents have no image."""
    site = fleet(3)
    for machine in site.machines.values():
        machine.images = []
    running = [_job(db_session, member, project, num_gpus=2, name=f"now-{n}") for n in range(3)]
    site.run(3)
    assert all(job.state is ComputeJobState.RUNNING for job in running)
    return site


def _ahead(site, images) -> list[set[str]]:
    names = {image.sha256: name for name, image in images.items()}
    return [{names[each["sha256"]] for each in machine.ahead} for machine in site.machines.values()]


def test_machines_get_the_images_of_the_next_queued_jobs(db_session, member, project, fleet, images) -> None:
    site = _full_site(db_session, member, project, fleet)
    assert _ahead(site, images) == [set(), set(), set()]
    for at, name in enumerate(("first", "second", "third")):  # jobs of the same moment have no order
        _job(db_session, member, project, name=name, now=site.now + timedelta(seconds=at))
    site.run(1)
    assert _ahead(site, images) == [{"first", "second"}] * 3
    # One that has an image gets no more links to it, nor the third job's image instead.
    site.machines["m-01"].images = [images["first"].sha256]
    site.run(1)
    assert _ahead(site, images) == [{"second"}, {"first", "second"}, {"first", "second"}]


def test_a_queued_job_that_a_machine_cant_run_sends_no_image_there(db_session, member, project, fleet, images) -> None:
    site = _full_site(db_session, member, project, fleet)
    _job(db_session, member, project, name="other-gpu", gpu_names=("RTX 4090",), now=site.now)
    _job(db_session, member, project, name="more-memory", min_gpu_ram_gb=80, now=site.now)
    fits = _job(db_session, member, project, name="fits", now=site.now)
    site.run(1)
    assert _ahead(site, images) == [{"fits"}] * 3
    fits.min_cuda_major = 99
    db_session.flush()
    site.run(1)
    assert _ahead(site, images) == [set(), set(), set()]


def test_no_image_comes_for_a_job_that_may_not_start(db_session, admin, member, project, fleet, images) -> None:
    site = _full_site(db_session, member, project, fleet)
    _cluster(db_session, member, project, 2, name="several", now=site.now)
    site.run(1)
    assert _ahead(site, images) == [{"several"}] * 3
    row = db_session.get(ComputeProviderSettings, "partner")
    was, row.max_cluster_machines = row.max_cluster_machines, None
    db_session.flush()
    site.run(1)
    assert _ahead(site, images) == [set(), set(), set()]  # jobs on several machines are off
    row.max_cluster_machines = was
    provider_settings.set_allowed(db_session, admin, project, ["vast"], reason="Test")
    site.run(1)
    assert _ahead(site, images) == [set(), set(), set()]


@pytest.mark.parametrize(
    "copies",
    [None, [], {"x": {}}, {"99": {"1": 1}}, {"1": {"a": 1}}, {"1": {"1": "2"}}, {"1": {"1": 0}}, {"\u0661": {"1": 1}}],
)
def test_what_isnt_a_copy_is_left_out(copies) -> None:
    assert clusters._copies(copies, 3) == {}


# -- The window, a stop of all compute ------------------------------------------------------------------------------


def test_all_save_and_leave_when_the_window_closes_and_go_on_in_the_next(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0, max_runtime_minutes=20 * 60)
    runners = [site.runner(1), site.runner(2)]
    site.now = NOW.replace(hour=13, minute=30)
    site.run(35)
    assert cluster.state is QUEUED and all(each.saved for each in runners)
    assert all(job.state is ComputeJobState.QUEUED for job in cluster.members)
    assert clusters.LOST_EVENT not in _kinds(db_session, cluster)
    site.now = NOW + timedelta(days=1)
    for machine in site.machines.values():
        site._poll(machine)
    site.run(4)
    assert cluster.state is RUNNING and _notices(db_session) == []


# -- The end -----------------------------------------------------------------------------------------------------------


def test_it_is_done_when_every_command_ended_well(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 0)
    site.runner(2).end(0)
    site.run(2)
    assert cluster.state is RUNNING and site.where(cluster.members[1]) is not None  # it may be needed again
    site.runner(1).end(0)
    site.runner(3).end(0)
    site.run(2)
    assert cluster.state is ComputeClusterState.SUCCEEDED
    assert {job.state for job in cluster.members} == {ComputeJobState.SUCCEEDED}
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ComputeClusterLink)) == 0
    assert _notices(db_session) == [compute_jobs.AUDIT_JOB_ENDED]
    rows = db_session.scalars(sa.select(ComputeInstance.state)).all()
    assert set(rows) == {ComputeInstanceState.DESTROYED}


def test_workers_that_never_end_are_stopped_after_machine_one(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    site.runner(1).end(0)
    site.run(4)
    assert cluster.state is RUNNING
    site.run(3)
    assert cluster.state is ComputeClusterState.SUCCEEDED
    assert {job.state for job in cluster.members} == {ComputeJobState.SUCCEEDED}


def test_a_crash_ends_it_and_names_the_machine(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    site.runner(3).end(7)
    site.run(1 / 6)
    site.runner(1).end(1)
    site.run(1)
    assert cluster.state is RUNNING  # not yet: a machine may be lost
    site.run(2)
    assert cluster.state is ComputeClusterState.FAILED
    assert cluster.state_reason == "The command on machine 3 ended with code 7."
    assert all(job.state is ComputeJobState.FAILED for job in cluster.members)
    assert cluster.members[2].exit_code == 7


def test_commands_that_crash_because_a_machine_was_lost_start_again(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 3, 1)
    site.machines[site.where(cluster.members[1])].on = False
    site.runner(1).end(1)
    site.runner(3).end(1)
    site.run(4)
    assert cluster.state is RUNNING and cluster.restarts == 1


def test_a_machine_that_couldnt_prepare_ends_it(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    runner_api.report_exit(
        db_session, site.runner(2)._instance(), 125, now=site.now, setup_error="copying the job's inputs failed."
    )
    assert cluster.state_reason == "Machine 2: it never started: copying the job's inputs failed."
    site.run(2)
    assert all(job.state is ComputeJobState.FAILED for job in cluster.members)


def test_cancelling_one_machine_cancels_all(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    compute_jobs.cancel_job(db_session, member, job=cluster.members[1], now=site.now)
    assert cluster.state is ComputeClusterState.CANCELLED
    site.run(2)
    assert {job.state for job in cluster.members} == {ComputeJobState.CANCELLED} and _notices(db_session) == []
    with pytest.raises(InvalidState):
        compute_jobs.cancel_job(db_session, member, job=cluster.members[0], now=site.now)


def test_the_spend_cap_counts_all_machines(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0, max_spend_cents=10)
    site.run(25)  # two machines at $0.15 an hour: 10 cents after 20 minutes
    assert cluster.state is ComputeClusterState.FAILED and "spend cap" in cluster.state_reason
    assert all(job.max_spend_cents is None for job in cluster.members)


def test_the_max_runtime_of_one_ends_all(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0, max_runtime_minutes=10)
    site.run(12)
    assert cluster.state is ComputeClusterState.FAILED and "max runtime" in cluster.state_reason


# -- What may be asked for ---------------------------------------------------------------------------------------------


def test_clusters_are_off_until_an_admin_sets_a_size(db_session, member, project, fleet, on) -> None:
    for size, machines, words in ((None, 2, "one machine"), (4, 5, "1 to 4 machines")):
        on.max_cluster_machines = size
        with pytest.raises(ValidationFailed) as refused:
            _cluster(db_session, member, project, machines)
        assert words in refused.value.errors["machines"]


def test_a_command_needs_a_machine_that_is_there(db_session, member, project, fleet) -> None:
    for machines, commands in ((1, {1: "x"}), (2, {3: "x"}), (2, {0: "x"}), (2, {1: " "}), (2, {1: "x" * 2001})):
        with pytest.raises(ValidationFailed) as refused:
            _cluster(db_session, member, project, machines, machine_commands=commands)
        assert "machine_commands" in refused.value.errors


# -- What runners say ----


def _address(address: str, mbps: int = 1000, prefix: int = 24) -> dict:
    return {"address": address, "prefix": prefix, "mbps": mbps}


def test_two_machines_use_the_fastest_network_that_both_are_on() -> None:
    a = [_address("10.0.0.1"), _address("10.5.0.1", 10_000), _address("172.17.0.1", 99_000)]
    b = [_address("10.0.0.2"), _address("10.5.0.2", 10_000), _address("172.17.0.1", 99_000)]
    assert clusters.pair(a, b) == ("10.5.0.1", "10.5.0.2") and clusters.pair(b, a) == ("10.5.0.2", "10.5.0.1")
    assert clusters.pair(a, [_address("10.0.0.3")]) == ("10.0.0.1", "10.0.0.3")
    assert clusters.pair([_address("10.0.0.1")], [_address("10.8.0.1")]) == ("10.0.0.1", "10.8.0.1")


def test_public_addresses_are_used_in_one_network_when_no_private_one_is_shared() -> None:
    def both(a: list[dict], b: list[dict]):
        there, back = clusters.pair(a, b), clusters.pair(b, a)
        assert there == (back and back[::-1])
        return there

    fast_a, fast_b = _address("44.66.0.1", 100_000), _address("44.66.0.2", 100_000)
    assert both([fast_a], [fast_b]) == ("44.66.0.1", "44.66.0.2")
    # A private network that both are on comes first, however slow.
    slow_a, slow_b = _address("192.168.7.1", 100), _address("192.168.7.2", 100)
    assert both([fast_a, slow_a], [slow_b, fast_b]) == ("192.168.7.1", "192.168.7.2")
    # Private addresses of two networks may lead nowhere, so a public network that both are on is better.
    assert both([_address("10.0.0.1"), fast_a], [_address("10.8.0.1"), fast_b]) == ("44.66.0.1", "44.66.0.2")
    assert both([_address("10.0.0.1"), fast_a], [_address("10.8.0.1")]) == ("10.0.0.1", "10.8.0.1")
    # Never from one public network to another, nor to one address that both have.
    assert both([fast_a], [_address("44.67.0.2")]) is None
    assert both([fast_a], [_address("10.0.0.1")]) is None
    assert both([_address("192.168.122.1")], [_address("192.168.122.1")]) is None


def test_machines_with_public_addresses_only_work_together(db_session, member, project, fleet) -> None:
    site = fleet(3)
    for number, machine in enumerate(site.machines.values(), 1):
        machine.addresses = [_address(f"44.66.0.{number}")]
    cluster = _cluster(db_session, member, project, 3)
    assert clusters.public_links(db_session, cluster) is None
    site.run(3)
    assert cluster.state is RUNNING
    assert clusters.public_links(db_session, cluster) == (3, 3)
    assert site.runner(2).ready["peers"][0]["remote"] == site.runner(1).machine.addresses[0]["address"]


def test_only_the_links_without_a_private_network_are_public(db_session, member, project, fleet) -> None:
    site = fleet(3)
    for number, machine in enumerate(site.machines.values(), 1):
        private = [] if number == 3 else [_address(f"10.9.0.{number}")]
        machine.addresses = [*private, _address(f"44.66.0.{number}")]
    cluster = _cluster(db_session, member, project, 3)
    site.run(3)
    assert cluster.state is RUNNING and clusters.public_links(db_session, cluster) == (2, 3)


def test_machines_without_a_network_in_common_dont_start(db_session, member, project, fleet) -> None:
    site = fleet(2)
    for number, machine in enumerate(site.machines.values(), 1):
        machine.addresses = [_address(f"44.{number}.0.1")]
    cluster = _cluster(db_session, member, project, 2)
    site.run(3)
    assert cluster.state is ComputeClusterState.FAILED
    assert cluster.state_reason == "Machines 1 and 2 have no network in common, so they can't work together."
    assert "44." not in cluster.state_reason


def test_a_new_machine_that_reaches_nobody_is_replaced(db_session, member, project, fleet) -> None:
    site = fleet(5)
    cluster = _cluster(db_session, member, project, 3)
    site.run(3)
    assert cluster.state is RUNNING
    used = {site.where(job) for job in cluster.members}
    spares = [machine for key, machine in site.machines.items() if not any(key in place for place in used)]
    assert len(spares) == 2
    for machine in spares:
        machine.addresses = [_address("44.66.0.1")]
    clusters.lose(db_session, cluster, site.runner(2)._instance(), "a test", now=site.now)
    site.run(2)
    said = db_session.scalars(sa.select(ComputeEvent.message).where(ComputeEvent.kind == "cluster_machine_lost")).all()
    assert any("Machine 2 was lost: it has no network in common with the others" in words for words in said)
    assert not any(f"Machine {n} was lost" in words for words in said for n in (1, 3))
    assert not cluster.is_final
    for machine in spares:
        machine.addresses = [_address(f"10.9.0.{machine.addresses[0]['address'].split('.')[0]}")]
    spares[0].addresses = [_address("10.9.0.45")]
    site.run(6)
    assert cluster.state is RUNNING and cluster.restarts == 1


def test_the_step_that_every_machine_has() -> None:
    assert clusters.resume_step([[1, 2, 3], [2, 3, 4], [1, 2]]) == 2
    assert clusters.resume_step([[1], []]) is None and clusters.resume_step([]) is None


def test_a_runner_must_send_a_key_and_real_addresses(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    for wrong in [
        {"public_key": "short"},
        {"addresses": []},
        {"addresses": [_address("127.0.0.1")]},
        {"addresses": [_address("198.18.0.1")]},
        {"addresses": [_address("203.0.113.7")]},  # an example's
        {"addresses": [_address("100.64.0.9")]},  # a VPN's
        {"addresses": [{"address": "x"}]},
        {"addresses": [_address("10.0.0.1")] * 9},
    ]:
        body = {"public_key": site.runner(1).key, "addresses": [_address("10.0.0.1")], **wrong}
        with pytest.raises(ValidationFailed) as refused:
            clusters.join(db_session, site.runner(1)._instance(), body, now=site.now)
        assert "10.0.0.1" not in str(refused.value.errors), wrong


def _http(db_session, path: str, token: str | None, body: dict):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with TestClient(app) as client:
        return client.post(f"/runner/v1{path}", json=body, headers=headers)


def test_the_runner_joins_over_http(db_session, member, project, fleet) -> None:
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    runner = site.runner(1)
    body = {"public_key": runner.key, "addresses": runner.machine.addresses, "steps": [5]}
    assert _http(db_session, "/cluster/join", None, body).status_code == 403
    assert _http(db_session, "/cluster/ended", "nonsense", body).status_code == 403
    assert _http(db_session, "/cluster/join", runner.token, {**body, "public_key": "x"}).status_code == 422
    answer = _http(db_session, "/cluster/join", runner.token, body)
    assert answer.status_code == 200 and answer.json()["state"] in ("ready", "wait")
    beat = _http(db_session, "/heartbeat", runner.token, {"cluster": {"round": 1, "silent": []}})
    assert beat.json()["cluster"] == {"round": cluster.round, "state": "going"}


def test_a_runner_says_over_http_that_a_copy_cant_be_had(db_session, copying) -> None:
    site, cluster = copying(2, 1)
    _save(site, 100)
    site.run(1)
    site.runner(2).machine.on = False
    site.run(4)
    assert cluster.round == 2 and cluster.fetch == [{"machine": 2, "step": 100, "from": 1}]
    said = {"round": 2, "step": 100, "from": 1}
    assert _http(db_session, "/cluster/fetch-failed", None, said).status_code == 403
    # Another machine's fetch, and one of a round that is past, change nothing.
    for number, body in ((1, said), (2, {**said, "round": 1}), (2, {**said, "from": 0})):
        answer = _http(db_session, "/cluster/fetch-failed", site.runner(number).token, body)
        assert answer.json() == {"state": "again", "round": 2}
    answer = _http(db_session, "/cluster/fetch-failed", site.runner(2).token, said)
    assert answer.json() == {"state": "again", "round": 3} and cluster.failed_copies == [[2, 1]]


def test_a_single_job_has_no_others_to_join(db_session, member, project, fleet) -> None:
    site = fleet(1)
    _job(db_session, member, project)
    site.run(2)
    runner = site.runners()[0]
    body = {"public_key": new_key(), "addresses": runner.machine.addresses}
    assert _http(db_session, "/cluster/join", runner.token, body).status_code == 422
    assert "cluster" not in runner.info.wire()


def test_a_waiting_cluster_says_how_many_machines_are_kept_for_it(db_session, member, project, fleet) -> None:
    site = fleet(3)
    small = _job(db_session, member, project, num_gpus=2, max_runtime_minutes=180)
    site.run(2)
    cluster = _cluster(db_session, member, project, 3)
    site.run(1)
    db_session.refresh(cluster)
    assert cluster.held_machines == 3
    # The small job may run until its max runtime; the cluster starts then at the latest.
    assert abs(cluster.starts_by - (site.now + timedelta(minutes=180))) < timedelta(minutes=15)
    compute_jobs.cancel_job(db_session, member, job=small, now=site.now)
    site.run(5)
    db_session.refresh(cluster)
    assert cluster.state in (STARTING, RUNNING) and cluster.held_machines is None and cluster.starts_by is None


def test_a_finished_projects_waiting_cluster_ends_as_a_whole(db_session, member, project, fleet) -> None:
    from krater.models import ProjectStatus
    from krater.services import compute_watch

    cluster = _cluster(db_session, member, project, 2)
    project.status, project.files_delete_on = ProjectStatus.WITHDRAWN, NOW - timedelta(days=1)
    db_session.flush()
    compute_watch._cancel_queued(db_session, project.id, now=NOW)
    db_session.refresh(cluster)
    assert cluster.state is ComputeClusterState.CANCELLED
    assert {job.state for job in clusters.members_of(db_session, cluster)} == {ComputeJobState.CANCELLED}


def test_a_final_run_is_all_of_its_machines(db_session, member, project, fleet) -> None:
    from krater.services import result_archive

    cluster = _cluster(db_session, member, project, 2)
    first, second = clusters.members_of(db_session, cluster)
    cluster.state = ComputeClusterState.SUCCEEDED
    first.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    with pytest.raises(InvalidState):  # machine 2 still stores its results
        result_archive.mark_final(db_session, member, job=first, now=NOW)
    second.state = ComputeJobState.SUCCEEDED
    result_archive.mark_final(db_session, member, job=first, now=NOW)
    assert first.final_run_at == second.final_run_at == NOW


# -- Link speeds ---------------------------------------------------------------------------------------------------


def _beat(db_session, site: Fleet, number: int, **said) -> ComputeClusterLink:
    runner = site.runner(number)
    payload = {"cluster": {"round": runner.round, "silent": [], **said}}
    runner_api.heartbeat(db_session, runner._instance(), payload, now=site.now)
    link = db_session.get(ComputeClusterLink, runner._instance().id)
    db_session.refresh(link)
    return link


def test_a_runner_says_how_fast_its_links_are(db_session, member, project, fleet) -> None:
    site = fleet(3)
    cluster = _cluster(db_session, member, project, 3)
    site.run(3)
    links = [
        {"machine": 2, "in_bps": 4.0, "out_bps": 2.0, "address": "10.9.0.2"},
        {"machine": 3, "in_bps": float("nan"), "out_bps": 1.0},
        # Itself, no machine of this cluster, twice, or nonsense.
        {"machine": 1, "in_bps": 1.0},
        {"machine": 4, "in_bps": 1.0},
        {"machine": 0, "in_bps": 1.0},
    ]
    link = _beat(db_session, site, 1, links=links)

    assert link.speeds == [{"machine": 2, "in_bps": 4.0, "out_bps": 2.0}, {"machine": 3, "out_bps": 1.0}]
    found = clusters.link_speeds(db_session, cluster, now=site.now)
    assert found.machines == {1: (4.0, 3.0)} and found.slowest == (1, 3, 1.0)
    # Old ones aren't shown, and a heartbeat without any has none.
    assert clusters.link_speeds(db_session, cluster, now=site.now + timedelta(minutes=2)) is None
    assert _beat(db_session, site, 1).speeds is None


def test_speeds_that_make_no_sense_are_dropped(db_session, member, project, fleet) -> None:
    site = fleet(3)
    _cluster(db_session, member, project, 3)
    site.run(3)
    odd = [None, "fast", {}, [1], [{"machine": "2", "in_bps": 1}], [{"machine": True, "in_bps": 1}], [{"machine": 2}]]
    for links in odd:
        assert _beat(db_session, site, 1, links=[{"machine": 2, "in_bps": 1.0}]).speeds, links
        assert _beat(db_session, site, 1, links=links).speeds is None, links


def test_speeds_are_gone_when_a_round_ends(db_session, member, project, fleet) -> None:
    site = fleet(3)
    cluster = _cluster(db_session, member, project, 3)
    site.run(3)
    speeds = [{"machine": 2, "in_bps": 1.0, "out_bps": 1.0}]
    _beat(db_session, site, 1, links=speeds)
    clusters._next_round(db_session, cluster, "Again.", now=site.now)
    assert clusters.link_speeds(db_session, cluster, now=site.now) is None
    # Its next heartbeat, still of the old round, clears what is stored.
    assert _beat(db_session, site, 1, links=speeds).speeds is None

    site.run(2)
    assert cluster.state is RUNNING
    second = _beat(db_session, site, 1, links=speeds)
    assert second.speeds == speeds
    clusters.end(db_session, cluster, ComputeClusterState.FAILED, "Over.", now=site.now)
    assert clusters.link_speeds(db_session, cluster, now=site.now) is None
    assert _beat(db_session, site, 1, links=speeds).speeds is None and second.speeds is None


def test_a_shared_folder_that_is_full_too_often_ends_the_whole_job(
    db_session, member, project, fleet, monkeypatch
) -> None:
    monkeypatch.setattr(runner_api, "SHARED_FULL_MOST", 1)
    site, cluster = _running(db_session, member, project, fleet, 2, 0)
    instance = site.runner(2)._instance()

    assert "in a row" in runner_api.shared_full(db_session, instance, now=site.now)
    runner_api.report_exit(db_session, instance, 143, now=site.now)

    assert cluster.state is ComputeClusterState.FAILED
    assert cluster.state_reason.startswith("Machine 2: the project's shared folder was over its limit")
