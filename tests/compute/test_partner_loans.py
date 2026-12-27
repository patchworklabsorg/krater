"""A machine goes to staging while production's jobs run on it: the scheduler saves them, starts them elsewhere, and
only then the machine goes (`krater.partner.loans`)."""

from __future__ import annotations

from datetime import timedelta

import sqlalchemy as sa

from krater.models import ComputeEvent, ComputeJobState, PartnerMachine
from krater.partner import loans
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
    site.run(35)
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
