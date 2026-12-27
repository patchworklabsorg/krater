"""Machines start shortly before all of their model came from Hugging Face (docs/compute/models.md)."""

# ruff: noqa: F811 - pytest takes fixtures by name
from __future__ import annotations

from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import clusters, model_fetch, model_layout, model_parts, preparing, scheduler
from krater.models import ComputeClusterState, ComputeEvent, ComputeInstanceState, ComputeJobState
from tests.compute.test_model_parts import _stops_after
from tests.compute.test_models import NOW, _instance, _pass
from tests.compute.test_models import fetch as fetch_fixture
from tests.compute.test_models import submit as submit_fixture
from tests.compute.test_warm_machines import hub, partner, room, site, store  # noqa: F401
from tests.compute.test_warm_machines import submit as at_site  # noqa: F401

rented, fetch = submit_fixture, fetch_fixture


@pytest.fixture(autouse=True)
def small_parts(monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "SUM_BLOCK", 100)
    monkeypatch.setattr(model_layout, "SUMS_FROM", 200)
    monkeypatch.setattr(model_parts, "PART", 200)
    monkeypatch.setattr(model_fetch, "BLOCK", 200)
    monkeypatch.setattr(model_fetch, "CHUNK", 100)


@pytest.fixture
def offer(fake) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)


def _on_its_way(session, fetch, model, *, now=NOW, left=timedelta(minutes=10)) -> None:
    """A few parts are stored, and the rest should take `left`."""
    fetch(now, should_stop=_stops_after(session, model, 2))
    assert model.arriving
    model.progress_at, model.expected_at = now, now + left
    session.commit()


def _waits(session, fake, row, now) -> None:
    fake.set_status(row.provider_instance_id, "running")
    row.state, row.runner_starts, row.runner_started_at = ComputeInstanceState.RUNNING, 1, now
    row.last_heartbeat_at, row.last_heartbeat = now, {"phase": "restoring", "files_bytes": 1, "files_total": 9}
    session.commit()


def test_how_long_the_rest_takes(monkeypatch) -> None:
    clock = [1000.0]
    monkeypatch.setattr(model_fetch.time, "monotonic", lambda: clock[0])
    pace = model_fetch._Pace(100)
    clock[0] += 30
    assert pace.left(400, 1000) is None  # too early to say
    clock[0] += 30
    assert pace.left(700, 1000) == timedelta(seconds=30)
    for _ in range(20):  # it got slower, and what was long ago doesn't count
        clock[0] += 60
        pace.left(700, 1000)
    clock[0] += 60
    assert pace.left(760, 1000) == timedelta(minutes=20)


def test_a_job_starts_shortly_before_its_model_is_there(db_session, rented, fetch, client, offer) -> None:
    job = rented(max_wait_minutes=60)
    late = NOW + timedelta(hours=5)  # much longer than its max wait
    _on_its_way(db_session, fetch, job.model, now=late, left=timedelta(minutes=16))
    _pass(db_session, client, late)
    assert job.state is ComputeJobState.QUEUED and "fetches the model" in job.state_reason

    job.model.expected_at = late + timedelta(minutes=15)
    db_session.commit()
    _pass(db_session, client, late)
    assert job.state is ComputeJobState.STARTING and len(job.instances) == 1


@pytest.mark.parametrize("why", ["an error", "it hangs", "unknown", "split", "not begun"])
def test_it_doesnt_start_when_the_rest_may_not_come(db_session, rented, fetch, client, offer, why) -> None:
    job = rented()
    if why != "not begun":
        _on_its_way(db_session, fetch, job.model)
    if why == "an error":
        job.model.error = "The download from Hugging Face stalled."
    elif why == "it hangs":
        job.model.progress_at = NOW - timedelta(minutes=3)
    elif why == "unknown":
        job.model.expected_at = None
    elif why == "split":
        job.model_split = True
    db_session.commit()
    _pass(db_session, client)
    assert job.state is ComputeJobState.QUEUED and job.instances == []


def test_a_machine_that_waited_in_vain_leaves_and_comes_back_for_the_whole_model(
    db_session, rented, fetch, client, fake, offer
) -> None:
    job = rented()
    _on_its_way(db_session, fetch, job.model)
    _pass(db_session, client)
    row = _instance(db_session, job)
    _waits(db_session, fake, row, NOW)
    assert "still coming from Hugging Face" in preparing.words(db_session, job)

    later = NOW + timedelta(minutes=29)
    _pass(db_session, client, later)
    assert row.make_room_at is None and job.state is not ComputeJobState.QUEUED
    row.last_heartbeat_at = later = NOW + timedelta(minutes=31)
    job.model.progress_at, job.model.expected_at = later, later + timedelta(minutes=5)
    db_session.commit()
    _pass(db_session, client, later)
    assert row.destroy_reason == scheduler.MADE_ROOM and job.state is ComputeJobState.QUEUED
    assert "fetches the model" in job.state_reason and job.queued_at == NOW
    said = {each.kind: each.message for each in db_session.scalars(sa.select(ComputeEvent))}
    assert "took too long to come from Hugging Face" in said["model_late"]
    assert "command hadn't begun" in said["made_room"]
    _pass(db_session, client, later)
    assert len(job.instances) == 1  # not again before it is stored
    assert fetch(later).ready
    _pass(db_session, client, later)
    assert len(job.instances) == 2


@pytest.mark.parametrize("why", ["all came", "it runs"])
def test_a_machine_that_isnt_waiting_for_hugging_face_stays(
    db_session, rented, fetch, client, fake, offer, monkeypatch, why
) -> None:
    job = rented()
    _on_its_way(db_session, fetch, job.model)
    _pass(db_session, client)
    row = _instance(db_session, job)
    _waits(db_session, fake, row, NOW)
    if why == "all came":  # Krater reads it once more
        monkeypatch.setattr(model_fetch, "_stored_bytes", lambda session, model: model.total_bytes)
    else:
        row.last_heartbeat = {"gpu_util": 90.0}
    row.last_heartbeat_at = later = NOW + timedelta(minutes=40)
    db_session.commit()
    _pass(db_session, client, later)
    assert row.make_room_at is None and row.destroy_reason is None


def test_a_model_that_fails_ends_the_job_that_waits_on_its_machine(
    db_session, rented, fetch, client, fake, offer
) -> None:
    job = rented()
    _on_its_way(db_session, fetch, job.model)
    _pass(db_session, client)
    row = _instance(db_session, job)
    _waits(db_session, fake, row, NOW)
    job.model.state, job.model.error = "failed", "Hugging Face didn't answer (ConnectError)."
    db_session.commit()
    _pass(db_session, client, NOW + timedelta(minutes=1))
    assert job.state is ComputeJobState.FAILED and "couldn't fetch the model" in job.state_reason
    assert row.destroy_reason == "its model couldn't be fetched"


def test_a_cluster_leaves_as_a_whole(db_session, project, at_site, site, fetch, monkeypatch) -> None:
    with monkeypatch.context() as before:
        before.setattr(model_fetch, "run_next", lambda *_args, **_rest: None)
        job = at_site(project, machines=3)
    _on_its_way(db_session, fetch, job.model, now=site.now)

    def keeps_coming(minutes: int) -> None:
        for _ in range(minutes):
            job.model.progress_at, job.model.expected_at = site.now, site.now + timedelta(minutes=10)
            db_session.commit()
            site.run(1)

    monkeypatch.setattr(scheduler, "MODEL_WAIT", timedelta(minutes=4))
    monkeypatch.setattr(clusters, "join", lambda *_args, **_rest: {"state": "wait", "round": 0})
    monkeypatch.setattr(preparing, "gets_files", lambda instance: instance.runner_starts > 0)
    keeps_coming(3)
    cluster = job.cluster
    members = clusters.members_of(db_session, cluster)
    assert cluster.state is ComputeClusterState.STARTING and all(site.where(each) for each in members)
    keeps_coming(6)
    db_session.refresh(cluster)
    assert cluster.state is ComputeClusterState.QUEUED and [site.where(each) for each in members] == [None] * 3
    assert all(len(each.instances) == 1 and each.made_room_at for each in members)
    assert fetch(site.now).ready
    site.run(3)
    assert all(site.where(each) for each in members)
