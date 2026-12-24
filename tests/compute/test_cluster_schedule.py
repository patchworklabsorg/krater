"""The queue's side of cluster jobs (`krater.compute.cluster_schedule`): what is held and stopped for them when
things go wrong, on the made-up site of `tests.compute.fleet`."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import clusters
from krater.models import (
    ComputeEscalation,
    ComputeEvent,
    ComputeJobState,
)
from krater.partner.client import PartnerRequestFailedError
from tests.compute.test_clusters import QUEUED, RUNNING, _job, _kinds, _running, fleet, on, partner

__all__ = ["fleet", "on", "partner"]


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
