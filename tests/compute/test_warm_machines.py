"""Jobs go where their project's model or large inputs are (`job_models.machines_that_kept`), on a made-up site."""

from __future__ import annotations

import pytest

from krater.compute import model_fetch
from krater.config import get_settings
from krater.models import ComputeJob, ComputeProviderSettings
from krater.services import compute_jobs, job_models, provider_settings
from krater.services.compute_jobs import JobSpec
from krater.storage import FakeObjectStore
from tests.compute.conftest import current_weave
from tests.compute.fleet import Fleet
from tests.compute.test_clusters import NOW
from tests.compute.test_models import TINY, _upload
from tests.compute.test_models import hub as hub_fixture
from tests.compute.test_models import room as room_fixture
from tests.compute.test_partner_provider import partner as partner_fixture

hub, room, partner = hub_fixture, room_fixture, partner_fixture


@pytest.fixture
def store() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def site(db_session, partner) -> Fleet:
    sites, clock, http = partner
    db_session.add(ComputeProviderSettings(provider="partner", max_cluster_machines=16))
    db_session.flush()
    clock.now = NOW
    return Fleet(db_session, sites, http, NOW, 6)


@pytest.fixture
def submit(db_session, member, store, hub, site):
    def queue(project, model=TINY, **rest) -> ComputeJob:
        spec = {
            "name": "train", "image": "ghcr.io/alice/train:v3", "command": "python train.py", "provider": "partner",
            "gpu_names": ("RTX 3090",), "num_gpus": 2, "target_microusd": 0, "max_microusd": 0, "model": model, **rest,
        }  # fmt: skip
        job = compute_jobs.submit_job(
            db_session, member, project=project, spec=JobSpec(**spec), cap_cents=500, now=site.now, store=store,
            weave_client=current_weave[0],
        )  # fmt: skip
        db_session.commit()
        while model_fetch.run_next(db_session, store, hub, get_settings(), clock=lambda: site.now) is not None:
            pass
        return job

    return queue


def _only(site: Fleet, *names: str) -> None:
    for name, machine in site.machines.items():
        machine.available = not names or name in names


def _runs_on(site: Fleet, jobs: list[ComputeJob]) -> list[str]:
    site.run(3)
    places = [site.where(job) for job in jobs]
    for runner in site.runners():
        runner.end(0)
    site.run(3)
    return places


def test_the_next_job_with_the_model_goes_to_the_same_machine(
    db_session, admin, project, other_project, submit, site
) -> None:
    provider_settings.set_allowed(db_session, admin, other_project, ["partner"], reason="Pilot project.")
    _only(site, "m-05")
    assert _runs_on(site, [submit(project)]) == ["m-05"]
    _only(site)
    assert _runs_on(site, [submit(project, model=None)]) != ["m-05"]
    assert _runs_on(site, [submit(other_project)]) != ["m-05"]  # it can't see the first project's files
    assert _runs_on(site, [submit(project)]) == ["m-05"]


def test_a_busy_machine_is_not_waited_for(project, submit, site) -> None:
    _only(site, "m-05")
    _runs_on(site, [submit(project)])
    _only(site, "m-01", "m-02")
    assert _runs_on(site, [submit(project)])[0] in ("m-01", "m-02")


def test_large_inputs_count_and_small_ones_do_not(db_session, project, store, submit, site) -> None:
    _upload(store, project, "data/", {"x.csv": b"x"})
    job = submit(project, model=None, inputs=("data/",))
    assert job_models.machines_that_kept(db_session, job, now=site.now) == set()
    _only(site, "m-04")
    assert _runs_on(site, [job]) == ["m-04"]
    again = submit(project, model=None, inputs=("data/",))
    assert job_models.machines_that_kept(db_session, again, now=site.now) == set()
    again.inputs_bytes = 2**30
    kept = job_models.machines_that_kept(db_session, again, now=site.now)
    assert [name.split("/")[1] for name in kept] == ["m-04"]


def test_a_split_models_layers_are_where_they_were(project, submit, site) -> None:
    _only(site, "m-02", "m-04", "m-06")
    lead = submit(project, machines=3, split_model=True)
    first = _runs_on(site, lead.cluster.members)
    assert sorted(first) == ["m-02", "m-04", "m-06"]
    _only(site)
    lead = submit(project, machines=3, split_model=True)
    assert _runs_on(site, lead.cluster.members) == first
