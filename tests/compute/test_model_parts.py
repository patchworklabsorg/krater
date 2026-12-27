"""A model's large files in parts (docs/compute/models.md "In parts")."""

# ruff: noqa: F811 - pytest takes fixtures by name
from __future__ import annotations

import pytest

from krater.compute import model_layout, model_parts
from krater.models import StoredModelPart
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


@pytest.fixture
def small_parts(monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "SUM_BLOCK", 100)
    monkeypatch.setattr(model_layout, "SUMS_FROM", 200)
    monkeypatch.setattr(model_parts, "PART", 200)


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
    with pytest.raises(ValidationFailed, match="any more"):
        ask(first=3)
    with pytest.raises(ValidationFailed):
        model_parts.answer(db_session, store, None, {"file": file_id, "first": 0})


def test_the_runner_asks_with_its_own_token(db_session, submit, fetch, client, fake, http, small_parts) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = submit()
    fetch()
    _pass(db_session, client)
    file_id = cut_up(db_session, job.model, parts=2)
    auth = {"Authorization": f"Bearer {_token(fake, _instance(db_session, job))}"}

    files = http.post("/runner/v1/model", headers=auth).json()["files"]
    assert LARGE not in files and "config.json" in files
    said = http.post("/runner/v1/model/parts", headers=auth, json={"file": file_id, "first": 1})
    assert said.status_code == 200 and len(said.json()["parts"]) == 1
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
