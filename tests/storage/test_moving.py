"""A store that moves (`krater.storage.moving`), on services in memory and, with `-m live`, real ones: what Krater
reads, writes and deletes before, during and after the switch, and after going back."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest

from krater.storage import moving
from krater.storage.errors import StorageUnavailableError
from krater.storage.move import Copier
from krater.storage.moving import MovingObjectStore, Scope, other_is_newer, same
from krater.storage.types import ObjectMeta
from tests.storage.services import fetch, send
from tests.storage.services import store as new_store

BIG = b"a" * (5 << 20) + b"b" * 1000


def _copy(old, new, **more):
    return Copier(old, new, Scope(), rate=0, workers=1, say=lambda line: None, patience=0, **more).run()


def _read(store, key: str) -> bytes:
    """Every way to read a file gives the same version."""
    content = b"".join(store.iter_bytes(key))
    assert store.head(key).size_bytes == len(content)
    assert store.read_prefix(key, len(content)) == content == store.read_range(key, 0, len(content))
    assert store.read_tail(key, 2) == content[-2:]
    with store.open_stream(key) as body:
        assert body.read() == content
    assert fetch(store.presign_download(key)) == content
    [listed] = [item for item in store.list_prefix(key) if item.key == key]
    assert listed.size_bytes == len(content)
    assert fetch(store.presign_download(key)) == content  # after a listing it may remember where the file is
    return content


def test_new_files_go_to_the_side_in_use_and_reads_find_both(two_services) -> None:
    old, new = two_services
    old.put_bytes("a", b"old")
    store = MovingObjectStore(new, old)
    store.put_bytes("b", b"new")
    send(store.presign_put("c", content_length=2), b"cc")
    assert _read(store, "a") == b"old" and _read(store, "b") == b"new" and _read(store, "c") == b"cc"
    assert [item.key for item in store.list_prefix("")] == ["a", "b", "c"]
    assert [item.key for item in old.list_prefix("")] == ["a"]
    assert store.head("none") is None and store.read_prefix("none", 1) is None

    # Before the switch it is the other way round, so processes that switch at different moments see the same files.
    before = MovingObjectStore(old, new)
    assert _read(before, "b") == b"new" and [item.key for item in before.list_prefix("")] == ["a", "b", "c"]


@pytest.mark.parametrize("late", [b"v2", b"version two"])
def test_the_last_write_over_an_old_link_isnt_hidden_by_the_copy(two_services, late) -> None:
    """A machine got a link for its log before the switch, and uses it after the log was copied."""
    old, new = two_services
    link = MovingObjectStore(old, new).presign_put("log", content_length=len(late))
    old.put_bytes("log", b"v1")
    _copy(old, new)
    store = MovingObjectStore(new, old)
    assert _read(store, "log") == b"v1"
    send(link, late)
    store = MovingObjectStore(new, old)  # another request, that didn't list it a moment ago
    assert store.head("log").size_bytes == len(late)
    assert fetch(store.presign_download("log")) == late
    _copy(old, new, target_is_written=True)
    assert b"".join(new.iter_bytes("log")) == late and _read(store, "log") == late


def test_an_upload_ends_where_it_began(two_services) -> None:
    old, new = two_services
    before, after = MovingObjectStore(old, new), MovingObjectStore(new, old)
    parts = [BIG[: 5 << 20], BIG[5 << 20 :]]

    upload = before.create_multipart_upload("ckpt")
    links = [
        before.presign_upload_part("ckpt", upload_id=upload, part_number=n, content_length=len(part))
        for n, part in enumerate(parts, start=1)
    ]
    etags = [(1, send(links[0], parts[0]))]
    # The switch. The machine goes on with its links, and tells Krater, which writes to the new side now.
    assert [up.key for up in after.list_multipart_uploads("")] == ["ckpt"]
    assert after.last_part_at("ckpt", upload_id=upload) is not None
    etags.append((2, send(links[1], parts[1])))
    after.complete_multipart_upload("ckpt", upload_id=upload, parts=etags)
    assert _read(after, "ckpt") == BIG and new.head("ckpt") is None

    _copy(old, new, target_is_written=True)
    assert b"".join(new.iter_bytes("ckpt")) == BIG

    # One that began after the switch, on the new side; and the end of one that is over is the storage's own answer.
    upload = after.create_multipart_upload("second")
    link = after.presign_upload_part("second", upload_id=upload, part_number=1, content_length=3)
    after.complete_multipart_upload("second", upload_id=upload, parts=[(1, send(link, b"end"))])
    assert _read(after, "second") == b"end" and old.head("second") is None
    with pytest.raises(StorageUnavailableError):
        after.complete_multipart_upload("other", upload_id="0123_none", parts=[(1, etags[0][1])])


def test_an_upload_is_aborted_where_it_began(two_services) -> None:
    old, new = two_services
    store = MovingObjectStore(new, old)
    for side in (old, new):
        upload = side.create_multipart_upload("k")
        store.abort_multipart_upload("k", upload_id=upload)
        assert side.list_multipart_uploads("") == []
        store.abort_multipart_upload("k", upload_id=upload)  # gone already
        assert store.last_part_at("k", upload_id=upload) is None


def test_a_deleted_file_is_gone_on_both_sides(two_services) -> None:
    old, new = two_services
    old.put_bytes("k", b"v1")
    _copy(old, new)
    store = MovingObjectStore(new, old)
    store.delete("k")
    assert old.head("k") is None and new.head("k") is None and store.list_prefix("") == []
    store.delete("k")


@pytest.mark.parametrize("uses_new", [False, True])
def test_a_file_deleted_while_it_is_copied_doesnt_come_back(two_services, uses_new) -> None:
    old, new = two_services
    old.put_bytes("k", b"v1")
    store = MovingObjectStore(new, old) if uses_new else MovingObjectStore(old, new)
    new.client.before("put_object", lambda: store.delete("k"))
    _copy(old, new, target_is_written=uses_new)
    assert old.head("k") is None and new.head("k") is None


def test_going_back_loses_nothing_that_was_written_since(two_services, monkeypatch) -> None:
    old, new = two_services
    monkeypatch.setattr(moving, "CLOCKS_DIFFER", timedelta(0))  # one computer, and the test writes twice in 2 seconds
    for key in ("kept", "changed", "deleted"):
        old.put_bytes(key, b"v1")
    _copy(old, new)
    time.sleep(1.1)  # SeaweedFS counts in seconds
    on_new = MovingObjectStore(new, old)
    on_new.put_bytes("changed", b"longer v2")
    on_new.put_bytes("added", b"v2")
    on_new.delete("deleted")

    # Back at once, before anything was copied back.
    back = MovingObjectStore(old, new)
    assert back.head("changed").size_bytes == 9
    assert _read(back, "added") == b"v2" and _read(back, "kept") == b"v1"
    assert back.head("deleted") is None

    _copy(new, old, target_is_written=True)
    assert {item.key: b"".join(old.iter_bytes(item.key)) for item in old.list_prefix("")} == {
        "kept": b"v1",
        "changed": b"longer v2",
        "added": b"v2",
    }


def test_the_images_in_the_old_bucket_are_not_its(two_services) -> None:
    old, new = two_services
    for key in ("images/a", "projects/b"):
        old.put_bytes(key, b"x")
        old.create_multipart_upload(key)
    rest = MovingObjectStore(new, old, Scope(without=("images/",)))
    assert [i.key for i in rest.list_prefix("")] == [u.key for u in rest.list_multipart_uploads("")] == ["projects/b"]


def test_it_never_says_that_a_file_is_missing_when_it_couldnt_look_everywhere() -> None:
    old, new = new_store("old"), new_store("new")
    new.put_bytes("here", b"x")
    store = MovingObjectStore(new, old)
    old.client._client.down = True
    for look in (store.head, store.list_prefix, store.presign_download, store.delete):
        with pytest.raises(StorageUnavailableError):
            look("here")
    store.put_bytes("there", b"x")  # but a job can go on saving
    assert new.head("there") is not None

    # A bucket that isn't there answers 404, like a file that isn't.
    lost = new_store("old")
    lost.client._client.buckets.clear()
    with pytest.raises(StorageUnavailableError, match="no bucket"):
        MovingObjectStore(new, lost).head("none")


def test_a_listing_saves_the_question_where_each_file_is() -> None:
    """A box restores thousands of files: Krater lists them and signs a link to each."""
    old, new = new_store("old"), new_store("new")
    for n in range(20):
        old.put_bytes(f"w/{n}", b"x")
    _copy(old, new)
    old.put_bytes("w/more", b"x")
    store = MovingObjectStore(new, old)
    listed = store.list_prefix("w/")
    assert len(listed) == 21
    for side in (old, new):
        side.client.calls.clear()
    assert all(fetch(store.presign_download(item.key)) == b"x" for item in listed)
    assert old.client.calls == new.client.calls == []
    # Not once it was written again.
    store.put_bytes("w/more", b"y")
    assert fetch(store.presign_download("w/more")) == b"y"


def test_quick_covers_both_sides() -> None:
    old, new = new_store("old"), new_store("new")
    old.put_bytes("k", b"x")
    quick = MovingObjectStore(new, old).quick()
    assert quick.head("k") is not None
    quick.delete("k")
    assert old.head("k") is None


NOON = datetime(2027, 1, 1, 12, tzinfo=UTC)


def _meta(etag: str, *, copy_of: str | None = None, seconds: int = 0, size: int = 1) -> ObjectMeta:
    return ObjectMeta(size, None, NOON + timedelta(seconds=seconds), etag, copy_of)


@pytest.mark.parametrize(
    ("write", "other", "newer"),
    [
        (_meta("n", copy_of="o"), _meta("o", seconds=60), False),  # a copy of what is there
        (_meta("o"), _meta("n", copy_of="o", seconds=60), False),  # and the other way
        (_meta("n", copy_of="o1", seconds=60), _meta("o2"), True),  # a copy of an earlier version, however late
        (_meta("o2"), _meta("n", copy_of="o1", seconds=60), False),
        (_meta("n", copy_of="o"), _meta("o", size=2), True),  # cut off
        (_meta("n"), _meta("o", seconds=60), True),  # no copies: the later one
        (_meta("n", seconds=60), _meta("o"), False),
        (_meta("n"), _meta("o", seconds=3), False),  # clocks differ: the side in use
    ],
)
def test_which_of_two_versions_is_read(write, other, newer) -> None:
    assert other_is_newer(write, other) is newer
    assert not (newer and same(write, other))
