"""Machines go to staging and come back while production's jobs run and wait (`krater.partner.loans`), with the real
scheduler on a made-up site."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import timedelta

import sqlalchemy as sa

from krater.models import AuditEvent, ComputeEvent, ComputeJobState, PartnerMachine
from krater.partner import loans
from krater.services import job_moves
from krater.services.compute_files import JobFile
from tests.compute import test_clusters
from tests.compute.test_clusters import _cluster, _job

partner, on, fleet = test_clusters.partner, test_clusters.on, test_clusters.fleet


def _site(fleet, count: int):
    site = fleet(count)
    for machine in site.machines.values():
        machine.loan = "home"
    site.run(0.5)
    return site


def _release(site, admin, name: str, *, hours: int = 4, keep: bool = True) -> None:
    machine = site.session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == name)).one()
    loans.release(
        site.session, admin, machine.id, hours=hours, keep=keep, stop_jobs=True, reason="a test", now=site.now
    )


def _kinds(site, job) -> list[str]:
    stmt = sa.select(ComputeEvent.kind).where(ComputeEvent.job_id == job.id).order_by(ComputeEvent.seq)
    return list(site.session.scalars(stmt))


def test_a_running_job_saves_and_moves_and_then_the_machine_goes(db_session, member, project, fleet, admin) -> None:
    site = _site(fleet, 2)
    job = _job(db_session, member, project, now=site.now)
    site.run(3)
    was = site.where(job)
    [runner] = site.runners()
    assert job.state is ComputeJobState.RUNNING

    _release(site, admin, was)
    released = site.now
    site.run(20)

    assert runner.saved and "save_requested" in _kinds(site, job)
    lent = site.machines[was]
    assert lent.loan == "lent" and lent.lent_at - released <= timedelta(minutes=3)
    assert job.state is ComputeJobState.RUNNING and site.where(job) not in (None, was)


def test_a_job_with_no_other_machine_waits_until_the_loan_is_over(db_session, member, project, fleet, admin) -> None:
    site = _site(fleet, 1)
    job = _job(db_session, member, project, now=site.now)
    site.run(3)
    _release(site, admin, "m-01", hours=1)
    over = site.now + timedelta(hours=1)
    site.run(30)
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED and site.machines["m-01"].loan == "lent"
    site.run(40)
    assert site.now > over
    db_session.refresh(job)
    assert job.state is ComputeJobState.RUNNING and site.where(job) == "m-01"


def test_a_cluster_moves_off_and_the_machine_is_not_benched(db_session, member, project, fleet, admin) -> None:
    site = _site(fleet, 3)
    cluster = _cluster(db_session, member, project, 2, now=site.now)
    site.run(3)
    was = site.where(cluster.members[0])
    _release(site, admin, was)
    site.run(25)
    assert site.machines[was].loan == "lent"
    homes = {site.where(job) for job in cluster.members}
    assert len(homes) == 2 and not homes & {None, was}
    benched = db_session.scalars(sa.select(PartnerMachine.cluster_benched_at)).all()
    assert benched == [None, None, None]


# -- By itself -----------------------------------------------------------------------------------------------------


def _auto(session, on, *, most: int | None = 4, keep: int | None = None) -> None:
    on.lend_most, on.lend_keep = most, keep
    session.flush()


def _lent(site) -> set[str]:
    return {name for name, machine in site.machines.items() if machine.loan == "lent"}


def _home(site) -> set[str]:
    return {name for name, machine in site.machines.items() if machine.loan == "home"}


def test_idle_machines_go_after_half_an_hour_but_some_stay(db_session, on, fleet) -> None:
    site = _site(fleet, 8)
    site.run(40)
    assert _lent(site) == set()  # off until an admin says how many
    _auto(db_session, on)
    site.run(2)
    assert len(_lent(site)) == 4
    _auto(db_session, on, keep=6)
    site.run(8)
    assert len(_home(site)) == 6
    _auto(db_session, on, most=None)
    site.run(8)
    assert len(_home(site)) == 8


def test_a_machine_that_worked_lately_stays(db_session, on, member, project, fleet) -> None:
    site = _site(fleet, 3)
    _auto(db_session, on)
    site.run(20)
    job = _job(db_session, member, project, now=site.now)
    site.run(3)
    worked = site.where(job)
    site.runners()[0].end(0)
    site.runners()[0]._leave(0)
    site.run(12)
    assert len(_lent(site)) == 1 and worked not in _lent(site)


def test_a_waiting_job_gets_a_lent_machine_back_and_no_more_than_it_needs(
    db_session, on, member, project, fleet
) -> None:
    site = _site(fleet, 4)
    _auto(db_session, on, most=3, keep=0)
    site.run(35)
    assert len(_lent(site)) == 3
    [free] = _home(site)
    times = [site.now + timedelta(seconds=n) for n in range(3)]  # jobs of the same moment have no order
    jobs = [_job(db_session, member, project, name=f"job-{n}", now=at) for n, at in enumerate(times)]
    asked = site.now
    site.run(4)
    assert [site.where(job) for job in jobs[:2]] == [free, free]  # two GPUs
    assert len(_lent(site)) == 2  # one machine comes back, in all these passes
    site.run(5)
    assert site.where(jobs[2]) not in (None, free) and site.now - asked < timedelta(minutes=10)
    assert len(_lent(site)) == 2


def test_two_small_jobs_share_the_machine_that_comes_back(db_session, on, member, project, fleet) -> None:
    site = _site(fleet, 2)
    _auto(db_session, on, most=2, keep=0)
    site.run(35)
    assert len(_lent(site)) == 2
    jobs = [_job(db_session, member, project, name=f"job-{n}", now=site.now) for n in range(2)]
    site.run(9)
    assert len({site.where(job) for job in jobs}) == 1 and len(_lent(site)) == 1


def test_a_cluster_gets_lent_machines_before_any_job_is_stopped(db_session, on, member, project, fleet) -> None:
    on.cluster_stops_to_start = True
    site = _site(fleet, 5)
    small = _job(db_session, member, project, name="small", now=site.now)
    site.run(3)
    _auto(db_session, on, most=3, keep=0)
    site.run(65)  # it ran long enough to be stopped for a cluster
    assert len(_lent(site)) == 3
    cluster = _cluster(db_session, member, project, 4, now=site.now)
    at = site.where(small)
    site.run(12)
    assert cluster.state is test_clusters.RUNNING and site.where(small) == at
    assert "asked_to_make_room" not in _kinds(site, small)
    assert _lent(site) == set()


def test_a_cluster_that_must_wait_for_a_job_leaves_staging_its_machines_until_then(
    db_session, on, member, project, fleet
) -> None:
    site = _site(fleet, 3)
    _job(db_session, member, project, name="small", now=site.now, max_runtime_minutes=240)
    site.run(3)
    _auto(db_session, on, most=2, keep=0)
    site.run(35)
    assert len(_lent(site)) == 2
    cluster = _cluster(db_session, member, project, 3, now=site.now)
    site.run(5)
    assert len(_lent(site)) == 2 and cluster.state is test_clusters.QUEUED


def test_a_forced_loan_is_never_recalled_and_an_admins_is_with_a_record(
    db_session, on, member, project, fleet, admin
) -> None:
    site = _site(fleet, 1)
    _auto(db_session, on, most=4, keep=2)
    _release(site, admin, "m-01", hours=100)
    site.run(2)
    job = _job(db_session, member, project, now=site.now)
    site.run(15)
    assert _lent(site) == {"m-01"} and job.state is ComputeJobState.QUEUED
    _release(site, admin, "m-01", keep=False)
    site.run(9)
    assert job.state is ComputeJobState.RUNNING
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == loans.AUDIT_RECALLED))
    assert event.reason == "a job waits for a machine" and event.actor_id is None


def test_a_job_that_no_lent_machine_could_run_takes_none_back(db_session, on, member, project, fleet) -> None:
    site = _site(fleet, 3)
    _auto(db_session, on, most=2, keep=0)
    site.run(35)
    _job(db_session, member, project, gpu_names=("RTX 4090",), now=site.now)
    site.run(5)
    assert len(_lent(site)) == 2


def test_a_machine_that_staging_doesnt_give_back_is_waited_for_only_so_long(
    db_session, on, member, project, fleet
) -> None:
    site = _site(fleet, 2)
    _auto(db_session, on, most=2, keep=0)
    site.run(35)
    site.machines["m-01"].loan = site.machines["m-02"].loan = "lent"
    jobs = [_job(db_session, member, project, name="one", num_gpus=2, now=site.now)]
    site.run(1.5)
    [stuck] = [m for m in site.machines.values() if m.loan == "returning"]
    stuck.back_at = site.now + timedelta(days=1)
    site.run(10)
    assert jobs[0].state is ComputeJobState.QUEUED
    site.run(20)
    assert jobs[0].state is ComputeJobState.RUNNING and site.where(jobs[0]) != stuck.name


def test_when_the_window_is_about_to_close_nothing_new_is_lent(db_session, on, fleet) -> None:
    site = _site(fleet, 4)
    row = db_session.scalars(sa.select(PartnerMachine)).first()
    opens = site.sites.get(row.site_code).open_until(site.now, [])
    site.now = opens - loans.WINDOW_LEFT + timedelta(minutes=10)
    site.run(1)
    _auto(db_session, on, keep=0)
    site.run(40)
    assert _lent(site) == set()


def _move(site, member, job):
    """Ask for a move. The client has a session of its own, and here the scheduler's, whose savepoint must stay open."""

    @contextmanager
    def own_session():
        yield site.session
        site.session.flush() if site.session.in_nested_transaction() else site.session.commit()

    site.client._sessions = own_session
    files = [JobFile("checkpoints", "last.pt", 10, site.now)]
    move = job_moves.move(site.session, member, job=job, files=files, now=site.now)
    site.session.commit()
    return move


def test_a_machine_held_for_a_job_that_moves_isnt_lent(db_session, on, member, project, fleet) -> None:
    site = _site(fleet, 3)
    job = _job(db_session, member, project, now=site.now)
    site.run(40)
    was = site.where(job)
    move = _move(site, member, job)
    _auto(db_session, on, keep=0)
    site.run(0.5)
    held = move.target_machine
    assert held is not None
    lent = db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.lend_kind == loans.IDLE)).all()
    assert len(lent) == 1 and lent[0].name != held
    site.run(8)
    assert site.where(job) not in (None, was) and move.outcome == "It moved to another machine."


def test_a_job_that_cant_move_takes_no_machine_back(db_session, on, member, project, fleet, monkeypatch) -> None:
    site = _site(fleet, 2)
    _auto(db_session, on, keep=0, most=1)
    job = _job(db_session, member, project, now=site.now)
    site.run(40)
    assert len(_lent(site)) == 1
    move = _move(site, member, job)
    asked = []  # the trial start is undone, and here a recall with it: the client's own session would keep it
    monkeypatch.setattr(site.client, "recall_for", lambda *_, **more: asked.append(more))
    site.run(1)
    assert asked == []
    assert move.outcome == "Not moved: no other machine that fits it is free."
    assert job.state is ComputeJobState.RUNNING and len(_lent(site)) == 1
    assert db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.lend_kind == loans.IDLE)).one()
