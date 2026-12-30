"""An admin lets jobs use a partner machine again that Krater leaves out after a failure (`partner_usage.clear`)."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater import providers
from krater.compute import scheduler
from krater.models import AuditEvent, ComputeJobState, PartnerMachine
from krater.providers.types import OfferQuery
from krater.services import compute_jobs, partner_usage
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from tests.compute.test_clusters import RUNNING, _cluster, _job, fleet, on, partner  # noqa: F401


def _fails(db_session, member, project, site, reason):  # noqa: F811
    """A job whose machine is given back for `reason`, and which then waits again. Returns it and the machine."""
    job = _job(db_session, member, project)
    site.run(2)
    row = job.instances[-1]
    row.destroy_reason, row.destroy_requested_at = reason, site.now
    compute_jobs.cancel_job(db_session, member, job=job, now=site.now)
    site.run(3)
    return job, db_session.scalar(sa.select(PartnerMachine))


@pytest.mark.parametrize("reason", [scheduler.HOST_FAILED, scheduler.UNAVAILABLE])
def test_a_machine_that_failed_a_job_takes_one_again(db_session, admin, member, project, fleet, reason) -> None:  # noqa: F811
    site = fleet(1)
    _, machine = _fails(db_session, member, project, site, reason)
    job = _job(db_session, member, project, now=site.now)
    site.run(3)
    db_session.refresh(job)
    assert job.state is ComputeJobState.QUEUED
    [line] = partner_usage.machines(db_session, now=site.now)
    assert line.kept_out_until > site.now

    partner_usage.clear(db_session, admin, machine.id, reason="New power cable", now=site.now)
    db_session.commit()
    [line] = partner_usage.machines(db_session, now=site.now)
    assert line.kept_out_until is None
    site.run(3)
    db_session.refresh(job)
    assert job.state is ComputeJobState.RUNNING
    [event] = db_session.scalars(sa.select(AuditEvent).where(AuditEvent.action == partner_usage.AUDIT_CLEARED))
    assert event.reason == "New power cable" and event.payload["kept_out_until"] and not event.payload["benched_at"]


def test_a_cluster_gets_it_again_too(db_session, admin, member, project, fleet) -> None:  # noqa: F811
    site = fleet(2)
    failed, _ = _fails(db_session, member, project, site, scheduler.HOST_FAILED)
    cluster = _cluster(db_session, member, project, 2, now=site.now)
    site.run(3)
    assert cluster.state is not RUNNING
    name = failed.instances[-1].provider_machine_id
    [machine] = [row for row in db_session.scalars(sa.select(PartnerMachine)) if row.name == name]
    partner_usage.clear(db_session, admin, machine.id, reason="Fine", now=site.now)
    db_session.commit()
    site.run(3)
    assert cluster.state is RUNNING


def test_a_new_failure_counts_again_and_disk_always_does(db_session, admin, member, project, fleet) -> None:  # noqa: F811
    site = fleet(1)
    failed, machine = _fails(db_session, member, project, site, scheduler.HOST_FAILED)
    partner_usage.clear(db_session, admin, machine.id, reason="Fine", now=site.now)
    info = providers.registered()["partner"]
    assert not scheduler.bad_machines(db_session, info, now=site.now)
    failed.instances[-1].destroy_requested_at = site.now + timedelta(minutes=1)
    db_session.flush()
    assert set(scheduler.bad_machines(db_session, info, now=site.now + timedelta(minutes=2))) == {machine.name}

    failed.instances[-1].destroy_requested_at = site.now - timedelta(minutes=1)
    machine.disk_free_gb = 40
    db_session.commit()
    assert site.client.search_offers(OfferQuery(disk_gb=30)) and not site.client.search_offers(OfferQuery(disk_gb=50))


def test_only_an_admin_with_a_reason_and_only_one_that_is_left_out(db_session, admin, member, project, fleet) -> None:  # noqa: F811
    site = fleet(1)
    machine = db_session.scalar(sa.select(PartnerMachine))
    with pytest.raises(InvalidState):
        partner_usage.clear(db_session, admin, machine.id, reason="Fine", now=site.now)
    _fails(db_session, member, project, site, scheduler.HOST_FAILED)
    with pytest.raises(NotAllowed):
        partner_usage.clear(db_session, member, machine.id, reason="Fine", now=site.now)
    with pytest.raises(ValidationFailed):
        partner_usage.clear(db_session, admin, machine.id, reason=" ", now=site.now)
