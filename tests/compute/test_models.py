"""The model that a job names: found when it is queued, fetched and cut by the worker, handed to the machines, and split
over them by layers (docs/compute/models.md)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from krater import hub as hub_module
from krater.compute import model_fetch, model_layout, preparing, runner_api
from krater.compute.image_room import Room
from krater.config import get_settings
from krater.db import get_session
from krater.hub import FakeHub, HubError, LiveHub, NeedsLicense, NoSuchModel
from krater.models import ComputeJobKind, ComputeJobState, StorageUsage
from krater.partner import model_sharing
from krater.services import compute_jobs, job_models
from krater.services.compute_jobs import JobSpec
from krater.services.errors import ValidationFailed
from krater.storage import FakeObjectStore, StorageError
from tests.compute import tiny_model
from tests.compute.conftest import current_weave
from tests.compute.test_scheduler import NOW, _instance, _pass, _token

TINY = "acme/tiny"


@pytest.fixture
def hub(monkeypatch) -> FakeHub:
    fake = FakeHub({TINY: tiny_model.model()})
    monkeypatch.setattr(hub_module, "get_hub", lambda proxy=None: fake)
    job_models._asked.clear()
    return fake


@pytest.fixture(autouse=True)
def room(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_store_capacity_gb", 100)


@pytest.fixture
def store() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def submit(db_session, member, project, store):
    def queue(model=TINY, **rest):
        spec = {
            "name": "train",
            "image": "ghcr.io/alice/train:v3",
            "command": "python train.py",
            "gpu_names": ("RTX 3060",),
            "target_microusd": 70_000,
            "max_microusd": 100_000,
            "model": model,
            **rest,
        }
        job = compute_jobs.submit_job(
            db_session, member, project=project, spec=JobSpec(**spec), cap_cents=500, now=NOW, store=store,
            weave_client=current_weave[0],
        )  # fmt: skip

        db_session.commit()
        return job

    return queue


@pytest.fixture
def fetch(db_session, store, hub):
    def run(now=NOW, **rest):
        return model_fetch.run_next(
            db_session, store, hub, get_settings(), clock=lambda: now, sleep=lambda _: None, **rest
        )

    return run


def _manifest(store, model) -> dict:
    return json.loads(b"".join(store.iter_bytes(model.manifest_key)))


def _files(store, prefix: str, pieces: list[dict]) -> dict[str, bytes]:
    """The files that a machine makes of the pieces, checked as it checks them."""
    out = {}
    for piece in pieces:
        content = store.read_range(prefix + piece["file"], piece["start"], piece["end"] - piece["start"])
        if piece["sha256"]:
            assert hashlib.sha256(content).hexdigest() == piece["sha256"]
        header = (piece["header"] or "").encode()
        out[piece["name"]] = len(header).to_bytes(8, "little") + header + content if header else content
    return out


# -- The layout ----------------------------------------------------------------------------------------------------


def test_the_pieces_together_are_the_model_and_each_is_a_file_of_its_own(db_session, submit, fetch, store, hub) -> None:
    job = submit()
    model = fetch()

    assert model.id == job.model_id and model.ready and model.layers == 12
    manifest = _manifest(store, model)
    found: dict[str, bytes] = {}
    for name, content in _files(store, f"{model.prefix}files/", manifest["pieces"]).items():
        if name.endswith(".safetensors"):
            assert not found.keys() & tiny_model.read(content).keys()
            found |= tiny_model.read(content)
        else:
            assert content == hub.models[TINY][name]
    assert found == tiny_model.tensors_of(12)
    # What is stored is what Hugging Face has, and a machine that needs all of it gets that.
    assert {f["name"]: (f["end"], f["sha256"]) for f in manifest["files"]} == {
        n: (len(c), hashlib.sha256(c).hexdigest() if len(c) > 1000 else None) for n, c in hub.models[TINY].items()
    }
    assert store.read_prefix(f"{model.prefix}files/config.json", 100) == hub.models[TINY]["config.json"]


@pytest.mark.parametrize(("machines", "split"), [(1, [12]), (5, [2, 2, 3, 2, 3]), (12, [1] * 12)])
def test_layers_are_shared_out_evenly(machines, split) -> None:
    assert model_layout.partition(12, machines) == split


def test_each_machine_gets_its_layers_and_the_ends_get_the_rest(submit, fetch, store) -> None:
    submit()
    pieces = _manifest(store, fetch())["pieces"]
    weights = [p for p in pieces if p["header"]]
    assert {p["layer"] for p in weights} == {*range(12), None}
    rest = {name for p in weights if p["layer"] is None for name in json.loads(p["header"]) if name != "__metadata__"}
    assert rest == {"lm_head.weight", "model.embed_tokens.weight", "model.norm.weight"}
    of = lambda n: model_layout.bytes_for({"layers": 12, "pieces": pieces}, number=n, machines=4)  # noqa: E731
    side = sum(p["end"] - p["start"] for p in pieces if not p["header"])
    assert [of(n) - side for n in (1, 2, 3, 4)] == [4008, 3000, 3000, 4008]


def test_a_second_stack_of_layers_is_no_layer_of_the_model() -> None:
    every = {f"model.language_model.layers.{n}.w": b"x" * 100 for n in range(4)}
    every |= {f"model.visual.blocks.{n}.w": b"v" * 10 for n in range(9)}
    content = tiny_model.safetensors(every)
    length = int.from_bytes(content[:8], "little")
    pieces = model_layout.cut("model.safetensors", content[8 : 8 + length], len(content))
    done = {"model.safetensors": [model_layout.as_done(p, sha256=None, source="x") for p in pieces]}

    manifest, layers = model_layout.manifest([{"name": "model.safetensors", "size": len(content)}], done, source="x")

    assert layers == 4 and [p["layer"] for p in manifest["pieces"]].count(None) == 9


def test_a_model_whose_layers_are_not_all_there_or_that_has_none_is_not_split() -> None:
    for names in (["model.layers.0.w", "model.layers.2.w"], ["conv.w", "out.w"], ["model.layers.0.w"]):
        content = tiny_model.safetensors(dict.fromkeys(names, b"x" * 10))
        pieces = model_layout.cut("a.safetensors", content[8 : -10 * len(names)], len(content))
        done = {"a.safetensors": [model_layout.as_done(p, sha256=None, source="x") for p in pieces]}
        manifest, layers = model_layout.manifest([{"name": "a.safetensors", "size": len(content)}], done, source="x")
        assert layers is None and {p["layer"] for p in manifest["pieces"]} == {None}


def test_a_file_in_no_order_stays_whole(monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "MAX_PIECES", 5)
    mixed = {f"model.layers.{n % 3}.w{n}": b"x" * 10 for n in range(30)}
    content = tiny_model.safetensors(mixed)
    length = int.from_bytes(content[:8], "little")
    (piece,) = model_layout.cut("a.safetensors", content[8 : 8 + length], len(content))
    done = {"a.safetensors": [model_layout.as_done(piece, sha256=None, source="x")]}
    assert (piece.name, piece.start, piece.end) == ("a.safetensors", 8 + length, len(content))
    assert model_layout.manifest([{"name": "a.safetensors", "size": len(content)}], done, source="x")[1] is None


@pytest.mark.parametrize(
    "header",
    [
        b"[]", b"{", b'{"a": 1}', b'{"a": {"dtype": "U8", "shape": [9], "data_offsets": [0, 9]}}',
        b'{"a": {"dtype": "U8", "shape": [9], "data_offsets": [1, 10]}}', b'{"a": {"data_offsets": [0, 10]}}',
        b'{"a": {"dtype": "U8", "shape": [9], "data_offsets": ["0", "10"]}}', b"[" * 100_000,
    ],
)  # fmt: skip
def test_a_damaged_file_is_refused(header) -> None:
    with pytest.raises(model_layout.Unusable):
        model_layout.cut("a.safetensors", header, 8 + len(header) + 10)


def test_which_files_come_along() -> None:
    files = {
        "config.json": 10, "README.md": 5, "banner.png": 9, ".gitattributes": 1, "tokenizer.model": 500,
        "model-00001-of-00002.safetensors": 10**9, "model-00002-of-00002.safetensors": 10**9,
        "consolidated.safetensors": 2 * 10**9, "pytorch_model.bin": 2 * 10**9, "original/params.json": 3,
        "original/consolidated.00.pth": 2 * 10**9, "onnx/model.onnx": 10**9, "bad\\name.json": 1, "x/../y.json": 1,
    }  # fmt: skip
    assert model_layout.wanted(files.items()) == [
        "README.md", "config.json", "model-00001-of-00002.safetensors", "model-00002-of-00002.safetensors",
        "tokenizer.model",
    ]  # fmt: skip
    with pytest.raises(model_layout.Unusable, match=r"after a colon, such as :a-Q2\.gguf"):
        model_layout.wanted({"a-Q8.gguf": 9 * 10**9, "a-Q2.gguf": 2 * 10**9, "config.json": 1}.items())
    assert model_layout.wanted({"a.gguf": 9 * 10**9, "b.gguf": 1, "config.json": 1}.items(), "a.gguf") == [
        "a.gguf", "config.json",
    ]  # fmt: skip


def test_several_files_can_be_named() -> None:
    files = {"a.gguf": 9 * 10**9, "mmproj.gguf": 10**9, "sub/c.gguf": 1, "x,y.gguf": 1, "x": 1, "config.json": 1}
    assert model_layout.wanted(files.items(), "mmproj.gguf, a.gguf,") == ["a.gguf", "config.json", "mmproj.gguf", "x"]
    assert "sub/c.gguf" in model_layout.wanted(files.items(), "sub/c.gguf,a.gguf")
    assert model_layout.named_files(files, "x,y.gguf") == ["x,y.gguf"]  # one file, whose name has a comma
    assert model_layout.named_files(files, "a.gguf,a.gguf") == ["a.gguf"]
    for only, missing in (("a.gguf,none.gguf", "no file none.gguf"), (",", "no file ,")):
        with pytest.raises(model_layout.Unusable, match=missing):
            model_layout.wanted(files.items(), only)


def test_a_job_gets_the_files_it_named_and_shares_them(db_session, submit, fetch, store, hub) -> None:
    files = {"main.gguf": b"M" * 900, "mmproj.gguf": b"P" * 90, "other.gguf": b"O", "a.json": b"{}"}
    hub.models["acme/sees-GGUF"] = files
    one = submit("acme/sees-GGUF:mmproj.gguf,main.gguf")
    two = submit("https://huggingface.co/acme/sees-GGUF/blob/main/main.gguf, mmproj.gguf")
    alone = submit("acme/sees-GGUF:main.gguf")

    assert one.model_id == two.model_id != alone.model_id
    assert one.model.name == "acme/sees-GGUF:main.gguf,mmproj.gguf"
    assert alone.model.source.endswith(":main.gguf")  # as before, so that what is stored already is found
    assert one.model_share_bytes == 900 + 90 + 2
    fetch()
    db_session.refresh(one.model)
    manifest = _manifest(store, one.model)
    assert sorted(file["name"] for file in manifest["files"]) == ["a.json", "main.gguf", "mmproj.gguf"]
    assert manifest["layers"] is None  # it isn't split: each machine of a cluster gets all of it


# -- Naming one ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "meant"),
    [
        (" Qwen/Qwen3-8B ", "Qwen/Qwen3-8B"),
        ("https://huggingface.co/Qwen/Qwen3-8B", "Qwen/Qwen3-8B"),
        ("huggingface.co/Qwen/Qwen3-8B/tree/main?x=1", "Qwen/Qwen3-8B"),
        ("https://huggingface.co/Qwen/Qwen3-8B/tree/v2", "Qwen/Qwen3-8B@v2"),
        ("https://hf.co/a/b-GGUF/blob/main/b-Q4.gguf", "a/b-GGUF:b-Q4.gguf"),
        ("my-model/", "my-model/"),
    ],
)
def test_a_web_address_works_too(typed, meant) -> None:
    assert job_models.clean(typed) == meant


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("acme/nope", "no public model acme/nope. Its name is owner/name"),
        ("acme/secret", "accept its licence"),
        ("tiny", "give its owner too, such as Qwen/Qwen3-8B"),
        ("my-model/", "no folder of the project's inputs"),
        ("acme/tiny:none.gguf", "It has no file none.gguf"),
        ("a b/c?", "as owner/name"),
        ("x" * 301, "too long"),
    ],
)
def test_a_wrong_name_is_said_at_once(submit, hub, typed, said) -> None:
    hub.gated.add("acme/secret")
    with pytest.raises(ValidationFailed) as refused:
        submit(typed)
    assert said in refused.value.errors["model"]


def test_other_refusals(submit, hub, monkeypatch) -> None:
    def said(**rest) -> str:
        with pytest.raises(ValidationFailed) as refused:
            submit(**rest)
        return refused.value.errors["model"]

    assert "not boxes" in said(kind=ComputeJobKind.BOX, command=None)
    hub.down = True
    assert "didn't answer" in said()
    hub.down = False
    monkeypatch.setattr(job_models.model_fetch, "limit_bytes", lambda settings: 5_000)
    assert "Krater stores models of up to" in said()
    monkeypatch.setattr(job_models.model_fetch, "limit_bytes", lambda settings: 0)
    assert "fetches no models" in said()


def test_the_disk_grows_to_hold_the_model_and_its_size_counts_as_data_in(submit, hub, monkeypatch) -> None:
    real = hub.describe

    def big(repo, revision="main"):
        found = real(repo, revision)
        files = tuple(hub_module.HubFile(f.name, 10**10, f.sha256) if "-of-" in f.name else f for f in found.files)
        return hub_module.HubModel(found.repo, found.revision, files, found.license)

    monkeypatch.setattr(hub, "describe", big)
    job = submit(disk_gb=32)
    assert job.disk_gb == 31 + 32 and job.inputs_bytes == job.model_share_bytes > 3 * 10**10
    assert submit(disk_gb=100).disk_gb == 100


# -- Fetching --------------------------------------------------------------------------------------------------------


def test_a_job_waits_for_its_model_and_then_starts(db_session, submit, fetch, client, fake) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = submit()

    _pass(db_session, client)
    assert job.state is ComputeJobState.QUEUED
    assert job.state_reason.startswith(f"Waiting: Krater fetches the model {TINY} from Hugging Face, 0.0 of")
    assert "Not begun yet: Krater checks its storage first" in job.state_reason

    fetch(NOW + timedelta(minutes=9))
    db_session.refresh(job)
    assert job.queued_at == NOW + timedelta(minutes=9)  # its wait for a machine begins now
    _pass(db_session, client, NOW + timedelta(minutes=10))
    assert len(job.instances) == 1


@pytest.fixture
def listings(store, monkeypatch) -> list[str]:
    """When the whole storage is listed ("all"), and when the unfinished uploads are ("uploads")."""
    seen, objects, uploads = [], store.list_prefix, store.list_multipart_uploads

    def list_prefix(prefix: str):
        if not prefix:
            seen.append("all")
        return objects(prefix)

    monkeypatch.setattr(store, "list_prefix", list_prefix)
    monkeypatch.setattr(store, "list_multipart_uploads", lambda prefix: seen.append("uploads") or uploads(prefix))
    monkeypatch.setattr(model_fetch.image_room, "room_for", lambda settings: Room([store], 10_000_000, 40))
    monkeypatch.setitem(model_fetch._leftovers, "possible", True)
    return seen


def _count(db_session, size: int, at) -> None:
    db_session.query(StorageUsage).delete()
    db_session.add(StorageUsage(scope="other", project_id=None, bytes=size, objects=1, observed_at=at))
    db_session.commit()


def test_the_hourly_count_says_if_a_model_fits_without_a_listing(db_session, submit, fetch, hub, listings) -> None:
    hub.models["acme/b"] = tiny_model.model(size=501)
    _count(db_session, 1_000, NOW - timedelta(minutes=70))
    submit()
    assert fetch().ready and listings == ["uploads"]
    submit("acme/b")
    assert fetch().ready and listings == ["uploads"]  # once for each worker


def test_an_old_count_or_one_that_says_no_is_checked_in_the_storage(db_session, submit, fetch, hub, listings) -> None:
    hub.models["acme/b"] = tiny_model.model(size=501)
    submit()
    assert fetch().ready and listings == ["uploads", "all"]  # no count at all
    submit("acme/b")
    _count(db_session, 6_000_000, NOW)  # full, but most of it was deleted since
    assert fetch().ready and listings == ["uploads", "all", "all"]


def test_what_came_since_the_count_is_in_it_too(db_session, submit, fetch, hub, store, listings, monkeypatch) -> None:
    hub.models["acme/b"] = tiny_model.model(size=501)
    first = submit().model
    _count(db_session, 0, NOW - timedelta(minutes=5))
    fetch()
    room = Room([store], (first.total_bytes * 3 // 2) * 100 // 60, 40)
    monkeypatch.setattr(model_fetch.image_room, "room_for", lambda settings: room)
    submit("acme/b")
    assert "storage for models is full" in fetch().error and listings[-1] == "all"


def test_uploads_are_looked_for_again_after_the_storage_failed(submit, fetch, store, listings, monkeypatch) -> None:
    submit()
    put = store.put_stream

    def broken(*_args, **_rest):
        raise StorageError("down")

    monkeypatch.setattr(store, "put_stream", broken)
    model = fetch()
    assert model.error == "Krater couldn't store it."
    monkeypatch.setattr(store, "put_stream", put)
    assert fetch(model.next_try_at).ready and listings.count("uploads") == 2


def test_a_slow_look_at_the_storage_takes_no_time_from_a_run(submit, store, db_session, hub, monkeypatch) -> None:
    submit()
    now = [NOW]

    def slow(*_args) -> None:
        now[0] += timedelta(minutes=18)

    monkeypatch.setattr(model_fetch, "make_room", slow)
    model = model_fetch.run_next(db_session, store, hub, get_settings(), clock=lambda: now[0])
    assert model.ready


def test_two_projects_jobs_share_one_model(db_session, submit, fetch, hub) -> None:
    first, second = submit(), submit()
    assert first.model_id == second.model_id
    fetch()
    assert fetch() is None and len(hub.reads) == 7


def test_a_download_that_breaks_off_goes_on_where_it_was(submit, fetch, hub, store) -> None:
    submit()
    hub.break_after = 2_000
    model = fetch()
    assert model.ready
    ((name, start),) = [read for read in hub.reads if read[1]]
    assert start == 2_000 and store.read_prefix(f"{model.prefix}files/{name}", 10**6) == hub.models[TINY][name]


def test_a_file_comes_in_blocks_side_by_side_and_is_whole(submit, fetch, hub, store, monkeypatch) -> None:
    monkeypatch.setattr(model_fetch, "BLOCK", 1_000)
    submit()
    hub.break_after = 300  # one block breaks off and goes on; the others don't notice
    model = fetch()
    assert model.ready and model.attempts == 0 and any(start % 1_000 == 300 for _, start in hub.reads)
    for name, content in hub.models[TINY].items():
        assert store.read_prefix(f"{model.prefix}files/{name}", 10**6) == content
        assert {start for read, start in hub.reads if read == name} >= set(range(0, len(content), 1_000))
    until = time.monotonic() + 5
    while any(each.name.startswith("model-fetch") for each in threading.enumerate()):
        assert time.monotonic() < until, "a download's threads are still there"
        time.sleep(0.02)


def test_a_stopping_worker_leaves_a_download_that_hangs(submit, fetch, hub, monkeypatch) -> None:
    submit()
    let_go = threading.Event()

    @contextmanager
    def hangs(*_args):
        let_go.wait(20)
        yield iter([])

    monkeypatch.setattr(hub, "read", hangs)
    began = time.monotonic()
    assert fetch(should_stop=lambda: time.monotonic() > began + 0.2) is None
    assert time.monotonic() - began < 5
    let_go.set()


def _trickle(hub, let_go: threading.Event | None = None):
    """Each read of the weights brings 100 bytes. Then it breaks off, or hangs until `let_go`."""
    whole = hub.read

    @contextmanager
    def read(repo, revision, name, start=0, end=None):
        def chunks():
            hub.reads.append((name, start))
            yield hub.models[repo][name][start : start + 100]
            if let_go is not None:
                let_go.wait(20)
            raise HubError("The download from Hugging Face broke off (ReadTimeout).")

        if name.endswith(".safetensors"):
            yield chunks()
        else:
            with whole(repo, revision, name, start, end) as content:
                yield content

    return read


def _stored(model) -> int:
    return sum(file["size"] for file in model.files if file["name"] in model.done)


def test_a_download_that_gets_a_few_bytes_on_each_try_fails(submit, fetch, hub, monkeypatch) -> None:
    submit()
    monkeypatch.setattr(hub, "read", _trickle(hub))
    model = fetch()
    assert model.error == "The download from Hugging Face broke off (ReadTimeout)." and model.attempts == 1
    assert len([name for name, _ in hub.reads if name.endswith(".safetensors")]) == model_fetch.RESUMES
    assert model.fetched_bytes == _stored(model) < 100 and model.next_try_at == NOW + timedelta(minutes=1)


def test_a_download_that_stalls_fails_and_says_so(db_session, submit, fetch, hub, client, monkeypatch) -> None:
    job, let_go, read = submit(), threading.Event(), hub.read
    monkeypatch.setattr(model_fetch, "STALL_SECONDS", 0.5)
    monkeypatch.setattr(hub, "read", _trickle(hub, let_go))
    began = time.monotonic()
    model = fetch()
    assert time.monotonic() - began < 10
    let_go.set()
    assert model.error == "The download from Hugging Face stalled." and model.fetched_bytes == _stored(model)
    _pass(db_session, client)
    assert job.state_reason.endswith("GB. The download from Hugging Face stalled. It tries again soon.")
    monkeypatch.setattr(hub, "read", read)
    assert fetch(model.next_try_at).ready and model.error is None


def test_an_earlier_error_is_gone_while_the_next_try_runs(db_session, submit, fetch, hub, client, monkeypatch) -> None:
    job, read = submit(), hub.read
    monkeypatch.setattr(hub, "read", _trickle(hub))
    model = fetch()
    _pass(db_session, client)
    assert model.error and job.state_reason.endswith("It tries again soon.")
    monkeypatch.setattr(hub, "read", read)
    said = []

    def look() -> bool:
        said.append(job_models.waiting(model))
        return len(said) > 1  # the worker stops within the first large file

    assert fetch(model.next_try_at, should_stop=look) is None
    assert said and not any("tries again" in text or "broke off" in text for text in said)
    assert model.state == "pending" and model.error is None and model.next_try_at is None
    assert model.attempts == 1  # it still counts toward giving up


def test_the_log_says_how_far_it_came_and_why_it_ended(submit, fetch, hub, monkeypatch) -> None:
    submit()
    lines = []
    for level in ("info", "warning"):
        monkeypatch.setattr(model_fetch.logger, level, lambda text, *rest: lines.append(text % rest))
    monkeypatch.setattr(model_fetch, "PROGRESS_SECONDS", 0.0)
    monkeypatch.setattr(model_fetch, "LOG_SECONDS", 0.0)
    monkeypatch.setattr(hub, "read", _trickle(hub))
    fetch()
    text = "\n".join(lines)
    assert "begins, 0.0 of" in text and "GB came" in text
    assert text.count("a connection ended after 0.0 MB (The download from Hugging Face broke off (ReadTimeout).)") == 5
    assert "try 1 failed at 0.0 of 0.0 GB: The download from Hugging Face broke off (ReadTimeout)." in lines[-1]
    assert TINY not in text and ".safetensors" not in text


def test_the_page_counts_a_block_that_is_not_whole_yet(submit, fetch, hub, monkeypatch) -> None:
    model, let_go = submit().model, threading.Event()
    monkeypatch.setattr(model_fetch, "PROGRESS_SECONDS", 0.0)
    monkeypatch.setattr(hub, "read", _trickle(hub, let_go))

    until = time.monotonic() + 10

    def stop() -> bool:
        return model.fetched_bytes == _stored(model) + 100 or time.monotonic() > until

    assert fetch(should_stop=stop) is None
    let_go.set()
    assert model.fetched_bytes == _stored(model) + 100 and model.progress_at == NOW


def test_a_download_ends_when_no_job_waits_for_it(db_session, submit, fetch, hub, monkeypatch) -> None:
    job, let_go, read = submit(), threading.Event(), hub.read
    model = job.model
    monkeypatch.setattr(model_fetch, "PROGRESS_SECONDS", 0.0)
    monkeypatch.setattr(hub, "read", _trickle(hub, let_go))

    def cancel() -> bool:
        if model.done:
            job.state = ComputeJobState.CANCELLED
            db_session.flush()
        return False

    assert fetch(should_stop=cancel) is model
    let_go.set()
    assert model.state == "pending" and model.fetched_bytes == _stored(model) > 0
    assert model.error is None and model.next_try_at is None and model.attempts == 0
    monkeypatch.setattr(hub, "read", read)
    assert fetch() is None
    assert submit().model_id == model.id and fetch().ready  # a new job goes on with it


def test_what_is_not_what_hugging_face_says_is_not_kept(db_session, submit, fetch, hub, store) -> None:
    submit()
    name = "model-00002-of-00003.safetensors"
    good = hub.models[TINY][name]
    hub.models[TINY][name] = good[:-1] + b"?"
    model = fetch()
    assert not model.ready and "isn't what Hugging Face says" in model.error
    assert store.head(f"{model.prefix}files/{name}") is None and model.next_try_at == NOW + timedelta(minutes=1)
    assert fetch() is None  # not before its time
    hub.models[TINY][name] = good
    before = len(hub.reads)
    assert fetch(NOW + timedelta(minutes=1)).ready and model.error is None
    assert {n for n, _ in hub.reads[before:]} == {
        name,
        "model-00003-of-00003.safetensors",
        "model.safetensors.index.json",
    }


def test_a_model_that_never_comes_fails_its_job(db_session, submit, fetch, hub, client) -> None:
    job = submit()
    hub.down, now = True, NOW
    for _ in range(5):
        model = fetch(now)
        now = model.next_try_at or now
    assert model.state == "failed"
    _pass(db_session, client, now)
    assert job.state is ComputeJobState.FAILED
    assert job.state_reason == f"Krater couldn't fetch the model {TINY}. Hugging Face didn't answer (ConnectError)."
    hub.down = False
    assert submit().model_id == model.id and fetch(now).ready  # a new job tries again


def test_a_run_ends_between_two_files_and_the_next_goes_on(db_session, submit, store, hub, monkeypatch) -> None:
    submit()
    monkeypatch.setattr(model_fetch, "SLICE", timedelta(0))
    runs = 0
    while not (model := model_fetch.run_next(db_session, store, hub, get_settings(), clock=lambda: NOW)).ready:
        runs += 1
        assert model.next_try_at is None and len(model.done) == runs
    assert runs == 6 and len(hub.reads) == 7


def test_a_stopping_worker_leaves_the_model_waiting(submit, fetch) -> None:
    model = submit().model
    assert fetch(should_stop=lambda: True) is None
    assert model.state == "pending" and model.attempts == 0
    assert fetch().ready


def test_the_model_unused_for_longest_makes_room(db_session, submit, fetch, hub, store, monkeypatch) -> None:
    hub.models |= {"acme/b": tiny_model.model(size=501), "acme/c": tiny_model.model(size=502)}
    total = sum(len(c) for n, c in hub.models[TINY].items() if n != "model.safetensors.index.json")
    jobs = {}
    for name in (TINY, "acme/b"):
        jobs[name] = submit(name)
        assert fetch().ready
    monkeypatch.setattr(model_fetch, "limit_bytes", lambda settings: int(total * 2.7))
    jobs["acme/c"] = submit("acme/c")
    waits = fetch()
    assert waits.name == "acme/c" and "storage for models is full" in waits.error  # both others are needed
    assert "It tries again soon." in job_models.waiting(waits)
    jobs[TINY].state = ComputeJobState.SUCCEEDED
    db_session.flush()
    assert fetch(NOW + timedelta(minutes=10)).ready
    gone = jobs[TINY].model
    assert gone.state == "removed" and store.list_prefix(gone.prefix) == [] and jobs["acme/b"].model.ready
    assert submit(TINY).model_id == gone.id and gone.state == "pending"


# -- The project's own ------------------------------------------------------------------------------------------------


def _upload(store, project, folder: str, files: dict[str, bytes]) -> None:
    for name, content in files.items():
        store.put_bytes(runner_api.inputs_prefix(project.id) + folder + name, content)


@pytest.mark.parametrize("typed", ["mine/v1/", "mine/v1"])
def test_a_folder_of_the_inputs_is_a_model_at_once(db_session, submit, store, project, hub, typed) -> None:
    _upload(store, project, "mine/v1/", tiny_model.model(layers=4, files=1))
    job = submit(typed)
    model = job.model
    assert model.ready and model.layers == 4 and model.project_id == project.id and hub.reads == []
    found = _files(store, runner_api.inputs_prefix(project.id) + "mine/v1/", _manifest(store, model)["pieces"])
    weights = [tiny_model.read(content) for name, content in found.items() if name.endswith(".safetensors")]
    assert {k: v for each in weights for k, v in each.items()} == tiny_model.tensors_of(4)
    assert submit(typed).model_id == model.id
    _upload(store, project, "mine/v1/", tiny_model.model(layers=5, files=1))
    assert submit(typed).model_id != model.id


def test_two_jobs_naming_a_new_folder_at_once_share_its_model(db_session, submit, store, project, monkeypatch) -> None:
    _upload(store, project, "mine/", tiny_model.model(layers=4, files=1))
    read, others = store.read_range, []

    def meanwhile(*args):
        """The other job gets its model while this one still reads the folder."""
        if not others:
            others.append(None)
            others[0] = job_models._own(db_session, project, "mine/", store, NOW)
        return read(*args)

    monkeypatch.setattr(store, "read_range", meanwhile)
    assert submit("mine/").model_id == others[0].id


def test_a_folder_that_no_job_used_for_long_is_forgotten(db_session, submit, store, project) -> None:
    _upload(store, project, "mine/", tiny_model.model(layers=4, files=1))
    job = submit("mine/")
    store.put_bytes("models/0000/manifest.json", b"{}")
    store.modified["models/0000/manifest.json"] = NOW
    later = job.model.used_at + timedelta(days=40)
    assert job_models.clean_up(db_session, store, now=later) == 0  # its job still waits
    job.state = ComputeJobState.SUCCEEDED
    db_session.flush()
    assert job_models.clean_up(db_session, store, now=later) == 1
    assert [i.key for i in store.list_prefix("models/")] == [] and store.list_prefix("projects/")


# -- On the machine --------------------------------------------------------------------------------------------------


@pytest.fixture
def http(app, db_session, store, monkeypatch):
    monkeypatch.setattr("krater.web.routers.runner.get_compute_store", lambda: store)
    app.dependency_overrides[get_session] = lambda: db_session
    with TestClient(app) as test_client:
        yield test_client


def test_the_runner_learns_where_the_files_are(db_session, submit, fetch, client, fake, http) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = submit()
    fetch()
    _pass(db_session, client)
    auth = {"Authorization": f"Bearer {_token(fake, _instance(db_session, job))}"}

    said = http.post("/runner/v1/start", headers=auth).json()
    files = http.post("/runner/v1/model", headers=auth).json()

    assert said["model"] == {"name": TINY, "partition": None, "note": None}
    assert files["manifest"].startswith(f"fake://krater-storage/models/{job.model_id}/manifest.json")
    assert set(files["files"]) == set(tiny_model.model())


def test_a_split_model_tells_each_machine_the_shares(db_session, submit, fetch) -> None:
    job = submit()
    fetch()

    def start(machines: int) -> dict:
        cluster = SimpleNamespace(machines=machines)
        row = SimpleNamespace(model=job.model, model_name=TINY, model_split=True, cluster=cluster)
        return job_models.start(row, now=NOW)

    assert start(3)["partition"] == [4, 4, 4]
    said = start(13)
    assert said["partition"] is None and "all of it" in said["note"]


@pytest.mark.parametrize(
    ("beat", "said"),
    [
        ({"files_bytes": 3_200_000_000, "files_total": 16_400_000_000}, "model and large inputs: 3.2 of 16.4 GB."),
        ({"files_bytes": -1, "files_total": 5}, None),
        ({"files_bytes": True, "files_total": "x"}, None),
    ],
)
def test_the_jobs_page_says_how_far_its_files_are(db_session, submit, fetch, client, fake, beat, said) -> None:
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    job = submit()
    fetch()
    _pass(db_session, client)
    row = _instance(db_session, job)
    fake.set_status(row.provider_instance_id, "running")
    _pass(db_session, client, NOW + timedelta(minutes=1))
    row.runner_starts, row.runner_started_at = row.runner_starts_needed, NOW
    runner_api.heartbeat(db_session, row, {"phase": "running", **beat}, now=NOW + timedelta(minutes=2))
    words = preparing.words(db_session, job)
    assert (said in words) if said else words is None


# -- Hugging Face itself --------------------------------------------------------------------------------------------


def _live(handler) -> LiveHub:
    import httpx

    return LiveHub(transport=httpx.MockTransport(handler))


def test_what_hugging_face_answers() -> None:
    import httpx

    sha = "a" * 64
    body = {
        "id": "Acme/Tiny", "sha": "f" * 40, "gated": False, "cardData": {"license": "mit"},
        "siblings": [
            {"rfilename": "config.json", "size": 12},
            {"rfilename": "model.safetensors", "size": 10**10, "lfs": {"sha256": sha}},
        ],
    }  # fmt: skip
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx.Response(200, json=body)

    found = _live(answer).describe("acme/tiny")
    assert (found.repo, found.revision, found.license) == ("Acme/Tiny", "f" * 40, "mit")
    assert [(f.name, f.size, f.sha256) for f in found.files] == [
        ("config.json", 12, None), ("model.safetensors", 10**10, sha),
    ]  # fmt: skip
    assert asked == ["https://huggingface.co/api/models/acme/tiny/revision/main?blobs=true"]
    body["gated"] = "manual"
    with pytest.raises(NeedsLicense):
        _live(answer).describe("acme/tiny")
    body["gated"], body["siblings"] = False, [{"rfilename": "x"}]
    with pytest.raises(HubError):
        _live(answer).describe("acme/tiny")
    for status, error in ((401, NoSuchModel), (404, NoSuchModel), (500, HubError), (429, HubError)):
        with pytest.raises(error):
            _live(lambda request, status=status: httpx.Response(status)).describe("acme/tiny")


def test_a_file_is_read_from_where_it_redirects_to_but_only_over_https() -> None:
    import httpx

    def answer(request, to="https://cdn.example/x"):
        if request.url.host == "huggingface.co":
            assert request.url.path == "/acme/tiny/resolve/main/a b.json"
            return httpx.Response(302, headers={"Location": to})
        assert request.headers["range"] == "bytes=3-"
        return httpx.Response(206, content=iter([b"defg"]))

    with _live(answer).read("acme/tiny", "main", "a b.json", 3) as chunks:
        assert b"".join(chunks) == b"defg"
    with (
        pytest.raises(HubError, match="without HTTPS"),
        _live(lambda r: answer(r, "http://cdn.example/x")).read("acme/tiny", "main", "a b.json", 3),
    ):
        pass


# -- The sums that a site's machines check what they pass on to each other with --------------------------------------


def _shared(store, model) -> dict[str, list[str]]:
    return {each["name"]: each["blocks"] for each in _manifest(store, model)["files"] if "blocks" in each}


def _blocks(content: bytes) -> list[str]:
    size = model_layout.SUM_BLOCK
    return [hashlib.sha256(content[at : at + size]).hexdigest() for at in range(0, len(content), size)]


@pytest.fixture
def small_blocks(monkeypatch) -> None:
    monkeypatch.setattr(model_layout, "SUM_BLOCK", 100)
    monkeypatch.setattr(model_layout, "SUMS_FROM", 200)


def test_large_files_get_sums_of_their_blocks_over_several_runs(
    db_session, submit, store, hub, monkeypatch, small_blocks
) -> None:
    submit()
    monkeypatch.setattr(model_fetch, "SLICE", timedelta(0))
    while not (model := model_fetch.run_next(db_session, store, hub, get_settings(), clock=lambda: NOW)).ready:
        pass
    want = {name: _blocks(content) for name, content in hub.models[TINY].items() if len(content) >= 200}
    assert model.block_sums and want and _shared(store, model) == want
    # Krater looks for the files by the ids that the manifest gives them, also those without a published sum.
    assert any(not file.get("sha256") for file in model.files)
    assert {each["id"] for each in _manifest(store, model)["files"]} == model_sharing.file_ids(model)


def test_a_model_from_before_gets_its_sums_later(
    db_session, submit, fetch, store, hub, monkeypatch, small_blocks
) -> None:
    def add(**rest):
        return model_fetch.add_sums(db_session, store, get_settings(), clock=lambda: NOW, sleep=lambda _: None, **rest)

    with monkeypatch.context() as before:
        before.setattr(model_layout, "SUMS_FROM", 10**9)
        submit()
        model = fetch()
    model.block_sums = False
    db_session.commit()
    assert _shared(store, model) == {} and add(should_stop=lambda: True) is None
    runs = 0
    while not model.block_sums:
        assert add() is model
        runs += 1
    want = {name: _blocks(content) for name, content in hub.models[TINY].items() if len(content) >= 200}
    assert runs == len(want) and _shared(store, model) == want and add() is None


def test_a_stored_file_that_is_damaged_is_fetched_again(db_session, submit, fetch, store, small_blocks) -> None:
    submit()
    model = fetch()
    model.block_sums = False
    db_session.commit()
    name = "model-00001-of-00003.safetensors"
    store.delete(f"{model.prefix}sums/{name}")
    good = b"".join(store.iter_bytes(f"{model.prefix}files/{name}"))
    store.put_bytes(f"{model.prefix}files/{name}", good[:-1] + b"?")
    model_fetch.add_sums(db_session, store, get_settings(), clock=lambda: NOW, sleep=lambda _: None)
    assert model.state == "removed" and not model.block_sums
