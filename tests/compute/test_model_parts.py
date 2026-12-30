"""A model's large files in parts (docs/compute/models.md "In parts")."""

# ruff: noqa: F811 - pytest takes fixtures by name
from __future__ import annotations

import hashlib
import json
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater.compute import model_fetch, model_layout, model_parts
from krater.config import get_settings as model_fetch_settings
from krater.models import StoredModelPart
from krater.partner import model_sharing
from krater.services import job_models
from krater.services.errors import ValidationFailed
from tests.compute.test_models import (  # noqa: F401
    NOW,
    TINY,
    _instance,
    _pass,
    _token,
    fetch,
    http,
    hub,
    room,
    store,
    submit,
)

LARGE = "model-00001-of-00003.safetensors"


def _parts(session, model) -> dict[str, list[list[str]]]:
    """The sums of the stored parts, by file."""
    rows = session.scalars(sa.select(StoredModelPart).where(StoredModelPart.model_id == model.id)).all()
    found: dict[str, dict[int, list[str]]] = {}
    for row in rows:
        found.setdefault(row.file_id, {})[row.number] = row.blocks
    return {file_id: [parts[n] for n in range(len(parts))] for file_id, parts in found.items()}


def _content(store, model, file: dict) -> bytes:
    file_id, size = model_layout.file_id(model.source, file), file["part_bytes"]
    numbers = range(-(-file["size"] // size))
    return b"".join(b"".join(store.iter_bytes(model_parts.key(model, file_id, n))) for n in numbers)


@pytest.fixture
def small_parts(monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "SUM_BLOCK", 100)
    monkeypatch.setattr(model_layout, "SUMS_FROM", 200)
    monkeypatch.setattr(model_parts, "PART", 200)
    monkeypatch.setattr(model_fetch, "BLOCK", 200)
    monkeypatch.setattr(model_fetch, "CHUNK", 100)


def cut_up(session, model, name=LARGE, *, parts: int) -> str:
    """As if the first `parts` of the file were stored so."""
    file = next(each for each in model.files if each["name"] == name)
    model.files = [{**each, "part_bytes": model_parts.PART} if each is file else each for each in model.files]
    file_id = model_layout.file_id(model.source, file)
    session.add_all(
        StoredModelPart(model_id=model.id, file_id=file_id, number=n, blocks=[f"{n}a", f"{n}b"]) for n in range(parts)
    )
    session.commit()
    return file_id


def test_a_machine_hears_of_the_parts_that_are_there(db_session, submit, store, hub, small_parts, monkeypatch) -> None:
    monkeypatch.setattr(model_parts, "MOST", 2)
    model = submit().model
    file_id = cut_up(db_session, model, parts=3)

    def ask(**asked):
        return model_parts.answer(db_session, store, model, {"file": file_id, "first": 0, **asked})

    said = ask()
    assert [each["blocks"] for each in said["parts"]] == [["0a", "0b"], ["1a", "1b"]] and said["coming"]
    assert said["parts"][1]["url"].startswith(f"fake://krater-storage/models/{model.id}/parts/{file_id}/000001?")
    assert len(ask(first=2)["parts"]) == 1
    assert ask(first=3) == {"parts": [], "coming": True}
    for wrong in ({"file": "x"}, {"file": None}, {"first": -1}, {"first": True}, {"first": "0"}, {"first": 10**5}):
        with pytest.raises(ValidationFailed):
            ask(**wrong)
    model.state = "failed"
    with pytest.raises(ValidationFailed, match="couldn't fetch"):
        ask(first=3)
    with pytest.raises(ValidationFailed):
        model_parts.answer(db_session, store, None, {"file": file_id, "first": 0})


def test_the_runner_asks_with_its_own_token(db_session, submit, fetch, client, fake, http, small_parts) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = submit()
    fetch()
    _pass(db_session, client)
    file_id = next(iter(_parts(db_session, job.model)))
    auth = {"Authorization": f"Bearer {_token(fake, _instance(db_session, job))}"}

    files = http.post("/runner/v1/model", headers=auth).json()["files"]
    assert LARGE not in files and "config.json" in files
    said = http.post("/runner/v1/model/parts", headers=auth, json={"file": file_id, "first": 1})
    assert said.status_code == 200 and len(said.json()["parts"]) == len(_parts(db_session, job.model)[file_id]) - 1
    assert http.post("/runner/v1/model/parts", headers=auth, json={"file": "x", "first": 1}).status_code == 422
    assert http.post("/runner/v1/model/parts", json={"file": file_id, "first": 1}).status_code in (401, 403)


def test_a_manifest_says_which_files_are_in_parts(submit, hub, small_parts, db_session) -> None:
    model = submit().model
    file_id = cut_up(db_session, model, parts=0)
    done = {each["name"]: [] for each in model.files}
    said, _ = model_layout.manifest(model.files, done, source=model.source)
    (in_parts,) = [each for each in said["files"] if "part_bytes" in each]
    assert in_parts["id"] == file_id and in_parts["part_bytes"] == 200 and in_parts["block_bytes"] == 100
    assert LARGE not in job_models.links(FakeLinks(), model)["files"]


class FakeLinks:
    def presign_download(self, key: str, *, expires: int) -> str:
        return key


def test_large_files_are_stored_in_parts_with_the_sums_of_their_blocks(
    db_session, submit, fetch, store, hub, small_parts
) -> None:
    submit()
    model = fetch()
    parts, large = _parts(db_session, model), [file for file in model.files if file.get("part_bytes")]
    assert model.ready and model.block_sums and len(large) >= 3 and {f["name"] for f in model.files} == set(model.done)
    for file in large:
        whole = hub.models[TINY][file["name"]]
        assert _content(store, model, file) == whole and store.head(f"{model.prefix}files/{file['name']}") is None
        sums = [hashlib.sha256(whole[at : at + 100]).hexdigest() for at in range(0, len(whole), 100)]
        assert sum(parts[model_layout.file_id(model.source, file)], []) == sums
    model_fetch.remove(db_session, store, model)
    assert _parts(db_session, model) == {} and store.list_prefix(model.prefix) == [] and not model.in_parts
    submit()
    assert fetch().ready


def _stops_after(session, model, parts: int):
    def stop() -> bool:
        return sum(len(each) for each in _parts(session, model).values()) >= parts

    return stop


def test_a_stopped_download_goes_on_after_the_last_part(db_session, submit, fetch, store, hub, small_parts) -> None:
    model = submit().model
    assert fetch(should_stop=_stops_after(db_session, model, 3)) is None
    before = _parts(db_session, model)
    assert sum(len(each) for each in before.values()) == 3 and model.arriving
    pieces = hub.models[TINY]
    hub.reads.clear()
    assert fetch().ready
    first = min(model.files, key=lambda f: (f["size"] < 200, f["name"]))
    file_id = model_layout.file_id(model.source, first)
    assert min(start for name, start in hub.reads if name == first["name"]) == 200 * len(before[file_id])
    assert "config.json" not in [name for name, _ in hub.reads]
    assert _content(store, model, first) == pieces[first["name"]]
    # Its pieces are the ones that a download in one go gives.
    whole = model_fetch._Sums(model, first)
    whole.update(pieces[first["name"]])
    whole.check()
    assert model.done[first["name"]] == whole.pieces and len(whole.pieces) > 1


def test_a_failed_try_loses_no_part(db_session, submit, fetch, hub, small_parts) -> None:
    model = submit().model
    fetch(should_stop=_stops_after(db_session, model, 2))
    hub.down = True
    fetch()
    assert model.error and model.fetched_bytes == model_fetch._stored_bytes(db_session, model) >= 400
    hub.down = False
    assert fetch(model.next_try_at).ready and model.fetched_bytes == model.total_bytes


def test_damage_that_shows_only_at_the_end_drops_the_whole_file(
    db_session, submit, fetch, store, hub, small_parts
) -> None:
    model = submit().model
    fetch(should_stop=_stops_after(db_session, model, 1))
    ((file_id, _),) = _parts(db_session, model).items()
    store.put_bytes(model_parts.key(model, file_id, 0), b"?" * 200)
    assert not fetch().ready and "isn't what Hugging Face says" in model.error
    assert file_id not in _parts(db_session, model)
    assert not [item for item in store.list_prefix(f"{model.prefix}parts/{file_id}/")]
    assert fetch(NOW + timedelta(minutes=1)).ready


def test_a_model_that_an_older_krater_began_gets_the_rest_in_parts(
    db_session, submit, store, hub, monkeypatch, small_parts
) -> None:
    model = submit().model
    with monkeypatch.context() as before:
        before.setattr(model_layout, "SUMS_FROM", 10**9)
        before.setattr(model_fetch, "SLICE", timedelta(0))
        while not any(name.endswith(".safetensors") for name in model.done):
            model_fetch.run_next(db_session, store, hub, model_fetch_settings(), clock=lambda: NOW)
    (old,) = [name for name in model.done if name.endswith(".safetensors")]
    assert model_fetch.run_next(db_session, store, hub, model_fetch_settings(), clock=lambda: NOW).ready
    assert [f["name"] for f in model.files if f["size"] >= 200 and not f.get("part_bytes")] == [old]
    assert old in job_models.links(store, model)["files"] and not model.block_sums
    assert model_fetch.add_sums(db_session, store, model_fetch_settings(), clock=lambda: NOW) is model
    assert model.block_sums  # only the old one had none


def test_machines_can_begin_before_all_is_there(db_session, submit, fetch, store, small_parts) -> None:
    job = submit()
    instance = type("Instance", (), {"job": job})
    with pytest.raises(ValidationFailed):
        job_models.for_runner(store, instance)
    fetch(should_stop=_stops_after(db_session, job.model, 1))
    said = job_models.for_runner(store, instance)
    small = {f["name"] for f in job.model.files if f["size"] < 200}
    assert set(said["files"]) == small == set(job.model.done)
    manifest = json.loads(b"".join(store.iter_bytes(job.model.manifest_key)))
    assert {f["id"] for f in manifest["files"]} == model_sharing.file_ids(job.model) and manifest["pieces"] == []
