"""Jobs go where their project's model or large inputs are (`job_models.machines_that_kept`), on a made-up site."""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from krater.compute import model_fetch, model_layout
from krater.config import get_settings
from krater.models import ComputeInstance, ComputeJob, ComputeProviderSettings, PartnerMachine
from krater.partner import model_sharing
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
    # Without a kept copy any machine will do, m-05 too, so where such a job runs shows nothing.
    without, others = submit(project, model=None), submit(other_project)  # another project can't see its files
    assert not job_models.machines_that_kept(db_session, without, now=site.now)
    assert not job_models.machines_that_kept(db_session, others, now=site.now)
    _runs_on(site, [without, others])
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


# -- While a job waits (`krater.partner.models_ahead`) ----------------------------------------------------------------


def _fetching(site: Fleet) -> dict[str, str]:
    """What each machine was told to download at its last poll."""
    return {name: machine.model["id"] for name, machine in site.machines.items() if machine.model}


@pytest.fixture
def busy(project, submit, site) -> tuple[Fleet, str, str]:
    """Two machines, each with a job, and which of them has the longer and the shorter one."""
    _only(site, "m-01", "m-02")
    longer = submit(project, model=None, max_runtime_minutes=600)
    site.run(2)
    shorter = submit(project, model=None, max_runtime_minutes=120)
    site.run(2)
    for machine in site.machines.values():
        machine.fetches_models = True
    return site, site.where(longer), site.where(shorter)


def _all_end(site: Fleet) -> None:
    for runner in site.runners():
        runner.end(0)


@pytest.mark.parametrize("swap", [False, True])
def test_one_machine_downloads_a_waiting_jobs_model_and_gets_the_job(db_session, project, submit, busy, swap) -> None:
    site, last, first = busy
    if swap:  # not by its name
        for job in db_session.query(ComputeJob):
            job.max_runtime_minutes = 720 - job.max_runtime_minutes
        db_session.commit()
        last, first = first, last
    job = submit(project)
    site.run(1)
    assert _fetching(site) == {first: str(job.model_id)} and job.model_ahead_on == f"PTN-4821/{first}"
    machine = db_session.scalars(sa.select(PartnerMachine).where(PartnerMachine.machine_key == first)).one()
    file_id = min(model_sharing.file_ids(job.model))
    assert model_sharing.model_ahead(db_session, machine, file_id) is job.model
    assert model_sharing.model_ahead(db_session, machine, "0" * 64) is None
    links = site.machines[first].model
    assert links["project"] == str(project.id) and "config.json" in links["files"] and links["manifest"]
    _all_end(site)  # both are free at once
    site.run(3)
    assert site.where(job) == first and _fetching(site) == {}


def test_nothing_is_downloaded_where_a_machine_has_the_model(project, submit, busy) -> None:
    site, _, _ = busy
    _all_end(site)
    site.run(1)
    _runs_on(site, [submit(project)])
    for _ in range(2):
        submit(project, model=None)
    site.run(2)
    waits = submit(project)
    site.run(1)
    assert site.where(waits) is None and _fetching(site) == {}


def test_another_machine_downloads_it_when_the_first_is_gone(project, submit, busy) -> None:
    site, last, first = busy
    job = submit(project)
    site.run(1)
    site.machines[first].on = False
    site.run(4)
    assert _fetching(site)[last] == str(job.model_id) and job.model_ahead_on == f"PTN-4821/{last}"


def test_older_agents_and_split_models_get_nothing(project, submit, busy) -> None:
    site, _, _ = busy
    submit(project, machines=2, split_model=True)
    site.run(1)
    assert _fetching(site) == {}
    for machine in site.machines.values():
        machine.fetches_models = False
    submit(project)
    site.run(1)
    assert _fetching(site) == {}


def test_an_agent_that_cant_read_parts_gets_no_model_that_is_stored_so(db_session, project, submit, busy) -> None:
    site, _, first = busy
    model = submit(project).model
    model.files = [{**each, "part_bytes": 200} for each in model.files]
    db_session.commit()
    for machine in site.machines.values():
        machine.model_parts = False
    site.run(1)
    assert _fetching(site) == {}
    for machine in site.machines.values():
        machine.model_parts = True
    site.run(1)
    assert _fetching(site) == {first: str(model.id)}


def test_a_job_goes_where_the_site_has_the_model_and_its_jobs_keep_it(db_session, project, submit, site) -> None:
    """Machines that say what they have are believed, over what this project's jobs had there."""
    _only(site, "m-01", "m-02")
    job = submit(project)
    site.run(2)
    used = site.where(job)
    other = "m-02" if used == "m-01" else "m-01"
    rows = {each.machine_key: each for each in db_session.scalars(sa.select(PartnerMachine))}
    ids = sorted(model_sharing.file_ids(job.model))
    share = {"port": 21099, "cert": "a" * 64, "key": "b" * 64, "coming": [], "idle": ids}
    share["addresses"] = [{"address": "10.0.0.1", "prefix": 24, "mbps": 1000}]
    rows[used].share, rows[other].share = {**share, "files": []}, {**share, "files": ids}
    db_session.flush()

    assert ids
    assert set(ids) <= model_sharing._wanted(db_session, rows[used], site.now)  # its job is there
    assert not model_sharing._wanted(db_session, rows[other], site.now)  # it runs elsewhere
    again = submit(project)
    assert set(ids) <= model_sharing._wanted(db_session, rows[other], site.now)  # one waits
    again.model_ahead_on = None
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(model_layout, "SUMS_FROM", 1)
        assert job_models.machines_that_kept(db_session, again, now=site.now) == {rows[other].name}
        # A job that gave its machine back before all of the model was there finds the first parts on it.
        job.made_room_at = site.now
        assert job_models.machines_that_kept(db_session, job, now=site.now) == {rows[other].name, rows[used].name}


def test_a_machine_hears_which_files_its_new_job_uses(db_session, project, submit, site, monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "SUMS_FROM", 1)
    _only(site, "m-01")
    job = submit(project)
    site.run(2)
    label = db_session.scalars(sa.select(ComputeInstance.label).where(ComputeInstance.job_id == job.id)).one()
    assert model_sharing.files_of_job(db_session, label) == sorted(model_sharing.file_ids(job.model))
    repo, job.model.repo = job.model.repo, None  # a project's own
    assert model_sharing.files_of_job(db_session, label) == []
    job.model.repo, job.model_split = repo, True
    assert model_sharing.files_of_job(db_session, label) == []
    assert model_sharing.files_of_job(db_session, "another") == []
