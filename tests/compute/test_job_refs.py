"""A job that takes another job's files: as inputs (`job:<id>/outputs/`), and the checkpoints it starts from."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from krater.compute import job_refs, runner_api
from krater.db import get_session
from krater.models import ComputeJob, ComputeJobKind, ComputeJobState
from krater.services import compute_inputs, compute_jobs, job_models
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.storage import FakeObjectStore
from krater.web.app import create_app
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, _instance, _pass, _token


@pytest.fixture
def store(monkeypatch) -> FakeObjectStore:
    store = FakeObjectStore()
    monkeypatch.setattr("krater.web.routers.runner.get_compute_store", lambda: store)
    return store


@pytest.fixture
def http(db_session):
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def submit(db_session, member, project, store):
    def queue(*, into=project, **rest) -> ComputeJob:
        spec = {
            "name": "train", "image": "ghcr.io/alice/train:v3", "command": "python train.py",
            "gpu_names": ("RTX 3060",), "target_microusd": 70_000, "max_microusd": 100_000, **rest,
        }  # fmt: skip
        job = compute_jobs.submit_job(
            db_session, member, project=into, spec=JobSpec(**spec), cap_cents=500, now=NOW, store=store,
            weave_client=current_weave[0],
        )  # fmt: skip
        db_session.flush()
        return job

    return queue


@pytest.fixture
def ended(db_session, submit, store):
    """A finished job with stored files: `{"outputs/a.bin": size}`."""

    def make(files: dict[str, int], *, state=ComputeJobState.SUCCEEDED, **rest) -> ComputeJob:
        job = submit(**rest)
        job.state, job.ended_at = state, NOW
        _store(store, job, files)
        db_session.flush()
        return job

    return make


def _store(store, job: ComputeJob, files: dict[str, int]) -> None:
    for name, size in files.items():
        store.put(f"projects/{job.project_id}/jobs/{job.id}/{name}", content_type="", size_bytes=size)


@pytest.fixture
def on_a_machine(db_session, client, fake, http):
    """Starts `job` on a machine; answers what its runner is told, and asks for an area's files."""

    def start(job: ComputeJob, minute: int = 0):
        now = NOW + timedelta(minutes=minute)
        _pass(db_session, client, now)
        row = _instance(db_session, job)
        fake.set_status(row.provider_instance_id, "running")
        _pass(db_session, client, now + timedelta(minutes=5))
        auth = {"Authorization": f"Bearer {_token(fake, row)}"}

        def files(area: str):
            return http.post(f"/runner/v1/files/{area}/list", headers=auth)

        return http.post("/runner/v1/start", headers=auth).json(), files

    return start


def _refused(submit, **spec) -> dict[str, str]:
    with pytest.raises(ValidationFailed) as refused:
        submit(**spec)
    return refused.value.errors


# -- As inputs -----------------------------------------------------------------------------------------------


def test_a_machine_gets_another_jobs_files_beside_the_projects_inputs(submit, ended, store, on_a_machine) -> None:
    first = ended({"outputs/m/a.bin": 5, "outputs/m/b.bin": 6, "outputs/log.txt": 7, "checkpoints/c.pt": 8})
    store.put(f"projects/{first.project_id}/inputs/vocab.txt", content_type="", size_bytes=2)

    job = submit(inputs=("vocab.txt", f"job:{first.id}/outputs/m/", f"job:{first.id}/checkpoints/c.pt"))
    started, files = on_a_machine(job)

    assert started["inputs"] is True and started["resumed"] is False
    assert job.inputs_bytes == job.named_inputs_bytes == 2 + 5 + 6 + 8
    listed = {f["name"]: f for f in files("inputs").json()["files"]}
    base = f"jobs/{first.id}"
    assert sorted(listed) == sorted(
        [f"{base}/checkpoints/c.pt", f"{base}/outputs/m/a.bin", f"{base}/outputs/m/b.bin", "vocab.txt"]
    )
    assert f"/jobs/{first.id}/outputs/m/a.bin" in listed[f"{base}/outputs/m/a.bin"]["url"]
    assert len({f["version"] for f in listed.values()}) == 4
    for name in listed:  # the runner puts each at its name
        assert runner_api.check_name(name) == name


def test_the_first_characters_of_the_id_are_enough(submit, ended) -> None:
    first = ended({"outputs/a.bin": 5})
    job = submit(inputs=(f"job:{str(first.id)[:8]}/outputs", f"job:{first.id}/outputs/"))
    assert job.input_names == [f"job:{first.id}/outputs/"] and job.inputs_bytes == 5


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("job:{id}/logs/", "names no job's files"),
        ("job:{id}", "names no job's files"),
        ("job:abc/outputs/", "names no job's files"),
        ("job:{id}/outputs/../../x", "isn't a usable input name"),
        ("job:{id}/outputs/none.bin", "Nothing is stored at"),
        ("job:00000000/outputs/", "no job 00000000"),
    ],
)
def test_what_names_no_stored_file_is_refused(submit, ended, typed, said) -> None:
    first = ended({"outputs/a.bin": 5, "logs/attempt-1.log": 3})
    assert said in _refused(submit, inputs=(typed.format(id=first.id),))["inputs"]


def test_only_a_finished_job_of_the_same_project(submit, ended, store, other_project) -> None:
    running = submit()
    _store(store, running, {"outputs/a.bin": 5, "checkpoints/c.pt": 5})
    theirs = ended({"outputs/a.bin": 5, "checkpoints/c.pt": 5}, into=other_project)

    assert "hasn't finished" in _refused(submit, inputs=(f"job:{running.id}/outputs/",))["inputs"]
    assert "hasn't finished" in _refused(submit, checkpoints_from=str(running.id))["checkpoints_from"]
    assert "has no job" in _refused(submit, inputs=(f"job:{theirs.id}/outputs/",))["inputs"]
    assert "has no job" in _refused(submit, checkpoints_from=str(theirs.id))["checkpoints_from"]


def test_a_reference_is_read_within_the_asking_jobs_project_only(submit, ended, store, other_project) -> None:
    """Whatever got into the row: the storage key is built from the job's own project."""
    theirs = ended({"outputs/a.bin": 5}, into=other_project)
    job = submit()
    found, missing = runner_api.asked_for(store, job.project_id, [f"job:{theirs.id}/outputs/"])
    assert found == {} and missing == [f"job:{theirs.id}/outputs/"]


def test_files_that_are_gone_at_the_start_fail_the_listing(submit, ended, store, on_a_machine) -> None:
    first = ended({"outputs/a.bin": 5})
    job = submit(inputs=(f"job:{first.id}/outputs/",))
    _, files = on_a_machine(job)
    store.delete(f"projects/{first.project_id}/jobs/{first.id}/outputs/a.bin")
    assert files("inputs").status_code == 422


def test_another_jobs_files_are_no_model(submit, ended) -> None:
    first = ended({"outputs/model.safetensors": 5})
    assert "can't be the model" in _refused(submit, model=f"job:{first.id}/outputs/")["model"]


# -- Starting from its checkpoints ---------------------------------------------------------------------------


def test_a_job_starts_from_anothers_checkpoints(submit, ended, on_a_machine) -> None:
    first = ended({"checkpoints/step-1.pt": 10, "outputs/x": 1}, state=ComputeJobState.FAILED)

    job = submit(checkpoints_from=str(first.id)[:12])
    started, files = on_a_machine(job)

    # A resume on its first attempt: the command looks for a checkpoint, and a failed restore fails the job.
    assert started["attempt"] == 1 and started["resumed"] is True
    assert [(f["name"], f["size"]) for f in files("checkpoints").json()["files"]] == [("step-1.pt", 10)]
    assert job.checkpoints_from == str(first.id)
    assert (job.inputs_bytes, job.checkpoint_source_bytes, job.named_inputs_bytes) == (10, 10, 0)


def test_what_it_wrote_itself_is_added_and_wins(submit, ended, store, on_a_machine) -> None:
    """The runner never uploads what it restored unchanged, so a next attempt still needs the first job's files."""
    first = ended({"checkpoints/old.pt": 10, "checkpoints/last.pt": 11})
    job = submit(checkpoints_from=str(first.id))
    _, files = on_a_machine(job)
    _store(store, job, {"checkpoints/last.pt": 99, "checkpoints/new.pt": 12})

    listed = {f["name"]: f for f in files("checkpoints").json()["files"]}

    assert {name: f["size"] for name, f in listed.items()} == {"old.pt": 10, "last.pt": 99, "new.pt": 12}
    assert f"/jobs/{job.id}/" in listed["last.pt"]["url"] and f"/jobs/{first.id}/" in listed["old.pt"]["url"]


def test_a_chain_keeps_the_files_of_every_job_before(submit, ended, store) -> None:
    one = ended({"checkpoints/base.pt": 1, "checkpoints/last.pt": 2})
    two = ended({"checkpoints/last.pt": 30}, checkpoints_from=str(one.id))
    three = ended({}, checkpoints_from=str(two.id))  # it saved nothing before it failed
    four = submit(checkpoints_from=str(three.id))

    assert four.checkpoint_sources == [str(three.id), str(two.id), str(one.id)]
    assert four.checkpoint_source_bytes == 31
    found = runner_api.source_checkpoints(store, four.project_id, four.checkpoint_sources)
    assert {name: item.size_bytes for name, item in found.items()} == {"base.pt": 1, "last.pt": 30}


def test_a_chain_has_an_end(submit, ended, monkeypatch) -> None:
    monkeypatch.setattr(compute_inputs, "MAX_SOURCES", 2)
    one = ended({"checkpoints/c.pt": 1})
    two = ended({}, checkpoints_from=str(one.id))
    three = ended({}, checkpoints_from=str(two.id))
    assert "goes back over" in _refused(submit, checkpoints_from=str(three.id))["checkpoints_from"]


def test_what_cant_start_from_checkpoints(db_session, submit, ended) -> None:
    first = ended({"checkpoints/c.pt": 1})
    none = ended({"outputs/a": 1})

    def said(**spec) -> str:
        return _refused(submit, **spec)["checkpoints_from"]

    assert "stored no checkpoints" in said(checkpoints_from=str(none.id))
    assert "continues a workspace" in said(checkpoints_from=str(first.id), kind=ComputeJobKind.BOX, command=None)
    assert "several machines" in said(checkpoints_from=str(first.id), machines=2)
    first.kind = ComputeJobKind.BOX
    db_session.flush()
    assert "A box has no checkpoints" in said(checkpoints_from=str(first.id))


def test_without_a_storage_neither_is_taken(db_session, project, submit, ended) -> None:
    first = ended({"checkpoints/c.pt": 1})
    spec = JobSpec(name="x", image="y", target_microusd=1, max_microusd=1, checkpoints_from=str(first.id))
    assert spec.needs_store
    with pytest.raises(ValidationFailed) as refused:
        compute_jobs.prepare(db_session, current_weave[0], project, spec, store=None)
    assert "storage isn't set up" in refused.value.errors["checkpoints_from"]


def test_anothers_checkpoints_are_not_large_inputs_that_a_machine_keeps(db_session, submit, ended, store) -> None:
    first = ended({"checkpoints/c.pt": job_models.KEPT_INPUT_BYTES * 2})
    store.put(f"projects/{first.project_id}/inputs/vocab.txt", content_type="", size_bytes=2)
    job = submit(inputs=("vocab.txt",), checkpoints_from=str(first.id))
    assert job.named_inputs_bytes == 2
    assert job_models.machines_that_kept(db_session, job, now=NOW) == set()


def test_a_reference_reads_back_as_it_was_written() -> None:
    job = uuid.uuid4()
    for text in (f"job:{job}/outputs/", f"job:{job}/checkpoints/a/b.pt", f"job:{job}/outputs/a/"):
        assert str(job_refs.parse(text)) == text
    assert job_refs.parse(f"job:{str(job).upper()}/outputs/") is None and job_refs.parse("data/") is None
