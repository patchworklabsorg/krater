"""Copying a store to another service (`krater.storage.move`), on services in memory and, with `-m live`, real ones."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

import pytest
from botocore.exceptions import EndpointConnectionError

from krater.config import Settings
from krater.storage import move
from krater.storage.live import COPY_OF
from krater.storage.move import Copier, Limit, Stopped
from krater.storage.moving import TOOL_PREFIX, Scope
from tests.storage.services import store as new_store

BIG = b"a" * (5 << 20) + b"b" * (5 << 20) + b"c" * 1000


def _copier(old, new, **more) -> Copier:
    said: list[str] = []
    made = Copier(old, new, more.pop("scope", Scope()), rate=0, workers=1, say=said.append, patience=0, **more)
    made.said = said
    return made


def _all(store) -> dict[str, bytes]:
    return {i.key: b"".join(store.iter_bytes(i.key)) for i in store.list_prefix("") if i.size_bytes} | {
        i.key: b"" for i in store.list_prefix("") if not i.size_bytes
    }


def _files(found) -> dict[str, int]:
    return {what: count for what, count in found.files.items() if count}


def test_it_copies_everything_with_its_type_and_does_nothing_the_second_time(two_services) -> None:
    old, new = two_services
    old.put_bytes("projects/a b/ü=1.txt", b"small", content_type="text/plain")
    old.put_bytes("projects/empty", b"")
    old.put_bytes("projects/big.ckpt", BIG, content_type="application/x-big")

    plan = _copier(old, new).look()
    assert _files(plan) == {"missing": 3} and plan.bytes["missing"] == len(BIG) + 5
    assert _all(new) == {}

    assert _files(_copier(old, new).run()) == {"copied": 3}
    assert _all(new) == _all(old)
    for key in _all(old):
        mine, theirs = old.head(key), new.head(key)
        assert theirs.content_type == mine.content_type and theirs.copy_of == mine.etag
    assert new.head("projects/big.ckpt").etag != old.head("projects/big.ckpt").etag  # so ETags can't be compared

    new.client.calls.clear()
    assert _files(_copier(old, new).run()) == {"same": 1}  # only the big one needs a closer look
    assert not {"put_object", "upload_part", "delete_object"} & set(new.client.calls)
    assert _files(_copier(old, new).look()) == {"same": 3}


def test_only_the_stores_own_part_of_a_bucket_is_copied(two_services) -> None:
    old, new = two_services
    for key in ("images/a", "projects/b", "write-check"):
        old.put_bytes(key, b"x")
    _copier(old, new, scope=Scope(without=("images/",))).run()
    assert set(_all(new)) == {"projects/b"}


def test_a_stopped_copy_goes_on_with_the_next_part(two_services, monkeypatch) -> None:
    old, new = two_services
    old.put_bytes("a/big", BIG)
    old.put_bytes("b/small", b"x")
    first = _copier(old, new)
    new.client.before("upload_part", first.stop.set, skip=1)  # while the second of three parts goes up
    assert _files(first.run()) == {"stopped": 2}
    assert new.head("a/big") is None and len(new.list_multipart_uploads("a/")) == 1
    assert Scope().uploads(new) == []  # Krater's cleanups don't see it, else they would abort it
    listed = [replace(up, upload_id="another-id") for up in new.list_multipart_uploads("")]
    with monkeypatch.context() as patch:  # a service that lists it under another id than it gave
        patch.setattr(new, "list_multipart_uploads", lambda prefix: listed)
        assert Scope().uploads(new) == []

    new.client.calls.clear()
    assert _files(_copier(old, new).run()) == {"copied": 2}
    assert new.client.calls.count("upload_part") == 1 and new.client.calls.count("create_multipart_upload") == 0
    assert {k: v for k, v in _all(new).items() if not k.startswith(TOOL_PREFIX)} == _all(old)
    assert new.list_multipart_uploads("") == [] and new.list_prefix(TOOL_PREFIX) == []


def test_parts_of_an_older_version_arent_used(two_services) -> None:
    old, new = two_services
    old.put_bytes("big", BIG)
    first = _copier(old, new)
    new.client.before("upload_part", first.stop.set, skip=1)
    first.run()
    old.put_bytes("big", BIG[::-1])
    assert _files(_copier(old, new).run()) == {"copied": 1}
    assert _all(new) == {"big": BIG[::-1]} and new.list_multipart_uploads("") == []


@pytest.mark.parametrize("size", ["small", "big"])
def test_a_file_that_changes_during_its_copy_is_copied_again(two_services, size) -> None:
    old, new = two_services
    before, after = (b"v1", b"v2") if size == "small" else (BIG, BIG[::-1])
    old.put_bytes("k", before)
    wrote = "put_object" if size == "small" else "upload_part"
    new.client.before(wrote, lambda: old.put_bytes("k", after))
    assert _files(_copier(old, new).run()) == {"copied": 1}
    assert _all(new) == {"k": after} and new.list_multipart_uploads("") == []


def test_a_file_that_changed_since_its_copy_is_copied_again(two_services) -> None:
    old, new = two_services
    old.put_bytes("k", b"v1")
    _copier(old, new).run()
    old.put_bytes("k", b"v2")
    assert _files(_copier(old, new).look()) == {"old": 1}
    _copier(old, new).run()
    assert _all(new) == {"k": b"v2"}


@pytest.mark.parametrize("content", [b"v1", BIG])
def test_a_file_deleted_during_its_copy_goes_from_the_copy_too(two_services, content) -> None:
    old, new = two_services
    old.put_bytes("k", content)
    lands = "put_object" if content != BIG else "complete_multipart_upload"
    new.client.before(lands, lambda: old.delete("k"), skip=0)
    assert _files(_copier(old, new).run()) == {"deleted": 1}
    assert _all(new) == {} and new.list_multipart_uploads("") == []


def test_a_file_that_krater_writes_there_meanwhile_stays(two_services) -> None:
    """After the switch: the copy looked, found nothing, and Krater was faster."""
    old, new = two_services
    old.put_bytes("small", b"v1")
    old.put_bytes("big", BIG)
    copier = _copier(old, new, target_is_written=True)
    raw = new.client._client
    new.client.before("put_object", lambda: raw.put_object(Bucket=new.bucket, Key="small", Body=b"v2"), skip=1)
    new.client.before("complete_multipart_upload", lambda: raw.put_object(Bucket=new.bucket, Key="big", Body=b"v2"))
    assert _files(copier.run()) == {"newer there": 2}
    assert _all(new) == {"small": b"v2", "big": b"v2"} and new.list_multipart_uploads("") == []


def test_a_cleanup_that_ends_the_copys_upload_only_costs_time(two_services) -> None:
    old, new = two_services
    old.put_bytes("big", BIG)

    def sweep() -> None:
        for upload in new.list_multipart_uploads(""):
            new.abort_multipart_upload(upload.key, upload_id=upload.upload_id)

    new.client.before("upload_part", sweep, skip=1)
    assert _files(_copier(old, new).run()) == {"copied": 1}
    assert _all(new) == {"big": BIG}


def test_an_outage_is_tried_again_and_one_bad_file_stops_no_other() -> None:
    old, new = new_store("old"), new_store("new")
    for key in ("a", "b", "c"):
        old.put_bytes(key, b"content of " + key.encode())

    def outage() -> None:
        raise EndpointConnectionError(endpoint_url="https://s3.example.com")

    new.client.before("put_object", outage, times=2)
    old.client._client.buckets["old"]["b"].body = b"rotten"  # its ETag still is the one of what was stored
    copier = _copier(old, new)
    assert _files(copier.run()) == {"copied": 2, "failed": 1}
    assert set(_all(new)) == {"a", "c"}
    assert any("FAILED b" in line and "damaged" in line for line in copier.said)


def test_verify_finds_what_is_missing_changed_deleted_and_damaged(two_services) -> None:
    old, new = two_services
    for key in ("fine", "missing", "changed", "deleted", "rotten"):
        old.put_bytes(key, b"1234")
    _copier(old, new).run()
    new.delete("missing")
    old.put_bytes("changed", b"5678")
    old.delete("deleted")
    # The same size and mark, and another content: only reading it shows that.
    mark = {COPY_OF: new.head("rotten").copy_of}
    new.client.put_object(Bucket=new.bucket, Key="rotten", Body=b"12x4", Metadata=mark)

    copier = _copier(old, new)
    found = copier.look()
    assert {k: v for k, v in found.names.items() if k != "same"} == {
        "missing": ["missing"],
        "old": ["changed"],
        "deleted": ["deleted"],
    }
    assert _files(copier.content(found.names["same"])) == {"same": 1, "different": 1}

    assert _files(_copier(old, new).run(again=["rotten"])) == {"copied": 3}
    assert copier.remove_deleted(["deleted", "fine"]) == 1  # `fine` isn't gone
    assert _all(new) == _all(old)


def test_a_copy_that_was_cut_off_is_no_copy(two_services) -> None:
    old, new = two_services
    old.put_bytes("k", b"1234")
    new.client.put_object(Bucket=new.bucket, Key="k", Body=b"12", Metadata={COPY_OF: old.head("k").etag})
    assert _files(_copier(old, new).look()) == {"old": 1}
    _copier(old, new).run()
    assert _all(new) == {"k": b"1234"}


def test_the_limit_holds_for_all_threads_together_and_a_stop_ends_the_wait() -> None:
    limit, began = Limit(1000, threading.Event()), time.monotonic()
    threads = [threading.Thread(target=lambda: [limit.take(50) for _ in range(2)]) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert 0.3 <= time.monotonic() - began < 2  # 400 bytes, and the first 50 at once

    stop = threading.Event()
    limit = Limit(1, stop)
    limit.take(1000)
    threading.Timer(0.1, stop.set).start()
    with pytest.raises(Stopped):
        limit.take(1)


# -- The commands ------------------------------------------------------------------------------------------------------


@pytest.fixture
def command(monkeypatch: pytest.MonkeyPatch):
    """`python -m krater.storage.move` on two services in memory. Returns the exit code and what it said."""
    stores = {"files": new_store("files"), "moved": new_store("moved")}
    monkeypatch.setattr(move, "S3ObjectStore", lambda settings, bucket: stores[bucket])

    def run(*args: str, use: str = "old") -> tuple[int, str]:
        settings = Settings(
            s3_mode="live",
            s3_endpoint_url="http://storage:8333",
            compute_s3_move=use,
            compute_s3_old_bucket="files",
            compute_image_s3_bucket="files",
            compute_s3_endpoint_url="https://s3.example.com",
            compute_s3_bucket="moved",
            compute_s3_access_key_id="key",
            compute_s3_secret_access_key="hidden-secret",
            compute_s3_capacity_gb=10,
        )
        monkeypatch.setattr(move, "get_settings", lambda: settings)
        said: list[str] = []
        code = move.main(list(args), say=said.append)
        assert "hidden-secret" not in "\n".join(said)
        return code, "\n".join(said)

    return run, stores["files"], stores["moved"]


def test_a_whole_move_and_back_by_command(command) -> None:
    run, old, new = command
    old.put_bytes("projects/a", b"a")
    old.put_bytes("projects/b", b"b")
    code, said = run("plan")
    assert code == 0 and "2 files" in said and _all(new) == {}
    code, said = run("verify")
    assert code == 1 and "NOT complete" in said and "projects/a" in said
    assert run("copy", "--mb-per-second", "0")[0] == 0
    code, said = run("verify", "--content")
    assert code == 0 and "Complete" in said and "still writes to the source" in said

    # Switched: Krater writes to the new one, and a link from before still brings a file to the old one.
    new.put_bytes("projects/c", b"c")
    old.put_bytes("projects/late", b"late")
    upload = old.create_multipart_upload("projects/going-on")
    assert run("verify", use="new")[0] == 1
    assert run("copy", use="new")[0] == 0
    code, said = run("verify", use="new")
    assert code == 2 and "1 uploads that began on the source aren't finished" in said
    old.abort_multipart_upload("projects/going-on", upload_id=upload)
    code, said = run("verify", use="new")
    assert code == 0 and "for 2:00:00" in said
    assert "newest file" in run("status", use="new")[1]

    # And back.
    code, said = run("verify", "--back", use="new")
    assert code == 1 and "projects/c" in said and "projects/a" not in said
    assert run("copy", "--back", use="new")[0] == 0
    assert run("verify", "--back", use="old")[0] == 0
    assert _all(old) == _all(new)


def test_copies_of_deleted_files_go_only_when_there_are_as_few_as_said(command) -> None:
    run, old, new = command
    for key in "abc":
        old.put_bytes(key, b"x")
    run("copy")
    for key in "abc":
        old.delete(key)
    code, said = run("copy", "--remove-deleted", "2")
    assert code == 1 and "none removed" in said and len(_all(new)) == 3
    assert run("copy", "--remove-deleted", "3")[0] == 0 and _all(new) == {}


def test_a_new_store_that_someone_wrote_to_too_early_isnt_complete(command) -> None:
    run, old, new = command
    old.put_bytes("a", b"a")
    run("copy")
    new.put_bytes("b", b"b")
    code, said = run("verify")
    assert code == 1 and "doesn't write yet" in said


def test_without_a_move_it_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(move, "get_settings", lambda: Settings(s3_mode="live"))
    said: list[str] = []
    assert move.main(["copy"], say=said.append) == 1 and "No move is set up" in said[0]
