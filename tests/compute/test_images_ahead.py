"""A waiting job's image goes to one machine (`krater.partner.images_ahead`), on a made-up site."""

from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import sif
from krater.models import ComputeJob, ComputeJobState, PartnerMachine
from krater.partner import images_ahead, loans
from tests.compute import test_clusters, test_warm_machines
from tests.compute.test_clusters import _ahead, _cluster, _full_site, _job
from tests.compute.test_partner_provider import partner as partner_fixture

partner, on, fleet, images = partner_fixture, test_clusters.on, test_clusters.fleet, test_clusters.images
hub, room, store = test_warm_machines.hub, test_warm_machines.room, test_warm_machines.store
submit = test_warm_machines.submit


def _getting(site, images) -> dict[str, set[str]]:
    return {name: found for name, found in zip(site.machines, _ahead(site, images), strict=True) if found}


def _row(db_session, name: str) -> PartnerMachine:
    return db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == name)).one()


def _until(db_session, site, name: str, minutes: int) -> None:
    """The job on the machine may run this much longer."""
    for job in db_session.scalars(sa.select(ComputeJob).where(ComputeJob.state == ComputeJobState.RUNNING)):
        if site.where(job) == name:
            job.max_runtime_minutes = minutes
    db_session.commit()


@pytest.fixture
def full(db_session, member, project, fleet, images):
    return _full_site(db_session, member, project, fleet)


def test_one_download_for_one_job_and_the_job_goes_there(db_session, member, project, full, images) -> None:
    _until(db_session, full, "m-02", 60)
    job = _job(db_session, member, project, name="next", now=full.now)
    seen = set()
    for _ in range(6):
        full.run(0.5)
        seen |= _getting(full, images).keys()
    assert seen == {"m-02"} and job.image_ahead_on == "PTN-4821/m-02"
    for runner in full.runners():  # all are free at once, and the image isn't whole yet
        runner.end(0)
    full.run(3)
    assert full.where(job) == "m-02"


def test_a_job_goes_to_the_machine_that_has_its_image(db_session, member, project, full, images) -> None:
    job = _job(db_session, member, project, name="next", now=full.now)
    full.machines["m-03"].images = [sif.for_job(job).sha256]
    full.run(1)
    assert _getting(full, images) == {}  # one that could run it has the image
    for runner in full.runners():
        runner.end(0)
    full.run(3)
    assert full.where(job) == "m-03"


@pytest.mark.parametrize("gone", ["silent", "unavailable", "lent", "other gpus", "older agent", "no token", "closed"])
def test_another_gets_it_when_the_chosen_one_is_gone(db_session, member, project, full, images, gone) -> None:
    job = _job(db_session, member, project, name="next", now=full.now)
    full.run(1)
    assert _getting(full, images) == {"m-01": {"next"}}
    machine, row = full.machines["m-01"], _row(db_session, "m-01")
    if gone == "silent":
        machine.on, machine.ahead = False, []
    elif gone == "unavailable":
        machine.available = False
    elif gone == "lent":
        machine.on, machine.ahead = False, []
        row.lend_kind = loans.ADMIN
    elif gone == "other gpus":
        job.min_gpu_ram_gb, row.gpu_ram_mb = 20, 8_000
        machine.on, machine.ahead = False, []
    elif gone == "older agent":
        machine.images = None
    elif gone == "closed":  # its site's window: its agent polls on, and gets nothing
        machine.on, machine.ahead = False, []
        row.gets_ahead, row.last_seen_at = [], full.now + timedelta(hours=1)
    else:
        machine.on, machine.ahead = False, []
        row.token_sha256, row.site_token_ok = None, False
    db_session.commit()
    full.run(4)
    # The job that ran on it may wait too now, and its image goes to one of the others as well.
    assert [name for name, found in _getting(full, images).items() if "next" in found] == ["m-02"]
    assert job.image_ahead_on == "PTN-4821/m-02"


def test_a_job_that_a_poll_looked_at_can_still_be_locked(db_session, member, project, full, images) -> None:
    job = _job(db_session, member, project, name="next", now=full.now)
    db_session.expunge_all()  # as when the poll is the first to load it
    machine = _row(db_session, "m-01")
    machine.last_seen_at, machine.available = full.now, True
    images_ahead.for_machine(db_session, machine, now=full.now)
    again = db_session.get(ComputeJob, job.id)
    db_session.refresh(again, with_for_update=True)
    assert again.name == "next"


def test_the_choice_stays_while_the_machine_can_run_the_job(db_session, member, project, full, images) -> None:
    _job(db_session, member, project, name="next", now=full.now)
    full.run(1)
    _until(db_session, full, "m-03", 60)  # another is free sooner now
    full.run(1)
    assert _getting(full, images) == {"m-01": {"next"}}


def test_jobs_with_one_image_share_the_download(db_session, member, project, full, images) -> None:
    first = _job(db_session, member, project, name="same", now=full.now)
    full.run(1)
    assert _getting(full, images) == {"m-01": {"same"}}
    _until(db_session, full, "m-02", 60)
    second = _job(db_session, member, project, name="same", now=full.now)
    assert sif.for_job(second) == sif.for_job(first)
    full.run(1)
    assert _getting(full, images) == {"m-01": {"same"}}


def test_nothing_comes_while_a_job_brings_the_image(db_session, member, project, full, images) -> None:
    _until(db_session, full, "m-02", 60)
    waits = _job(db_session, member, project, name="now-1", now=full.now)  # as the one that runs, not whole there yet
    full.run(1)
    assert _getting(full, images) == {} and waits.image_ahead_on is None


def test_a_waiting_clusters_image_goes_to_one_machine(db_session, member, project, fleet, images) -> None:
    site = fleet(4)
    for machine in site.machines.values():
        machine.images = []
    running = [_job(db_session, member, project, num_gpus=2, name=f"now-{n}") for n in range(4)]
    site.run(3)
    _row(db_session, "m-01").cluster_benched_at = site.now  # it gets no cluster
    db_session.commit()
    cluster = _cluster(db_session, member, project, 2, name="several", now=site.now)
    site.run(1)
    assert _getting(site, images) == {"m-02": {"several"}}
    assert cluster.members[0].image_ahead_on == "PTN-4821/m-02"
    for runner in site.runners():
        runner.end(0)
    site.run(4)
    assert "m-02" in {site.where(job) for job in cluster.members} and running


# -- With a model ------------------------------------------------------------------------------------------------------


@pytest.fixture
def both(db_session, project, submit, site, images):
    for machine in site.machines.values():
        machine.available, machine.images, machine.fetches_models = machine.name in ("m-01", "m-02", "m-03"), [], True
    for n in range(3):
        submit(project, model=None, name=f"now-{n}", max_runtime_minutes=600)
    site.run(2)
    return site


site = test_warm_machines.site


def _models(site) -> set[str]:
    return {name for name, machine in site.machines.items() if machine.model}


def test_a_jobs_image_and_model_go_to_one_machine(db_session, project, submit, both, images) -> None:
    job = submit(project, name="next")
    both.run(1)
    assert _getting(both, images) == {"m-01": {"next"}} and _models(both) == {"m-01"}
    assert job.image_ahead_on == job.model_ahead_on
    both.machines["m-01"].available = False
    both.run(2)
    assert "next" in _getting(both, images).pop("m-02") and _models(both) == {"m-02"}


@pytest.mark.parametrize("first", ["image", "model"])
def test_the_one_that_comes_later_follows_the_other(db_session, project, submit, both, images, first) -> None:
    job = submit(project, name="next")
    # Another machine will be free sooner, so only the other file says to go to m-02.
    setattr(job, f"{first}_ahead_on", "PTN-4821/m-02")
    _until(db_session, both, "m-03", 60)
    both.run(1)
    assert _getting(both, images) == {"m-02": {"next"}} and _models(both) == {"m-02"}


def test_a_machine_that_can_get_both_comes_first(db_session, project, submit, both, images) -> None:
    both.machines["m-01"].fetches_models = False
    both.run(1)
    submit(project, name="next")
    both.run(1)
    assert _getting(both, images) == {"m-02": {"next"}} and _models(both) == {"m-02"}


def test_the_image_goes_where_the_model_is(db_session, project, submit, both, images) -> None:
    earlier = submit(project, name="earlier")
    earlier.model_ahead_on = "PTN-4821/m-03"  # an earlier job's model came there
    earlier.state, earlier.ended_at = ComputeJobState.SUCCEEDED, both.now - timedelta(hours=1)
    db_session.commit()
    submit(project, name="next")
    both.run(1)
    assert _getting(both, images) == {"m-03": {"next"}} and _models(both) == set()
