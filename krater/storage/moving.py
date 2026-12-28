"""`MovingObjectStore`: the compute store while it moves from one S3 service to another (docs/dev/r2.md).

It knows both services, the one that Krater writes to (`write`) and the `other`, and is the same in both directions and
before, during and after the switch:

- **New files** go to `write`.
- **A read** gets the newer of the two versions. Not simply `write`'s: a machine can still hold a link to the other
  service from before the switch, and then the last version of its log lands there, after an older one was copied.
- **A delete** goes to both, else the other one's version would show again.
- **An upload in parts** ends, or is aborted, on the service where it began.

When one of the two doesn't answer, a read fails. It never says that a file is missing because it could look in one
place only.

Which version is newer: a copy made by `krater.storage.move` carries the ETag of what it is a copy of
(`live.COPY_OF`). A copy of what is there now is the same version; a copy of something else is an old one. Between two
files that aren't copies the later one counts.
"""

from __future__ import annotations

import copy
import hashlib
import threading
import time
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta

from krater.storage.client import DEFAULT_DOWNLOAD_EXPIRES_SECONDS, DEFAULT_UPLOAD_EXPIRES_SECONDS
from krater.storage.live import S3ObjectStore
from krater.storage.types import ByteReader, ListedObject, MultipartUpload, ObjectMeta, PresignedPost

#: What the copy tool keeps for itself, in the bucket that it copies to. No file of Krater's.
TOOL_PREFIX = "_krater-move/"
UPLOADS_PREFIX = TOOL_PREFIX + "uploads/"
#: The two services' clocks may differ by this much before the other one's file counts as the later one.
CLOCKS_DIFFER = timedelta(seconds=5)
#: For how long a listing says where a key is: a request lists a folder and then signs a link to each file in it. Short,
#: since a file that lands over an old link meanwhile isn't noticed.
REMEMBERED_SECONDS = 10
_REMEMBERED_KEYS = 200_000

_LONG_AGO = datetime.min.replace(tzinfo=UTC)
_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="moving-store")


def same(a: ObjectMeta, b: ObjectMeta) -> bool:
    """Whether one is a copy of the other as that is now."""
    if a.size_bytes != b.size_bytes or not a.etag or not b.etag:
        return False
    return a.copy_of == b.etag or b.copy_of == a.etag or a.etag == b.etag


def other_is_newer(write: ObjectMeta, other: ObjectMeta) -> bool:
    """Of two versions of a file, whether `other` is the one to read. In doubt it isn't."""
    if same(write, other):
        return False
    if bool(write.copy_of) != bool(other.copy_of):
        # The copy is of an earlier version: the original has changed since.
        return bool(write.copy_of)
    return (other.last_modified or _LONG_AGO) - (write.last_modified or _LONG_AGO) > CLOCKS_DIFFER


class Scope:
    """The part of a bucket that belongs to the store: all but what begins with one of `without`. The old bucket may
    have job images in it too."""

    def __init__(self, without: Iterable[str] = ()) -> None:
        self.without = (TOOL_PREFIX, *without)

    def has(self, key: str) -> bool:
        return not key.startswith(self.without)

    def list(self, store: S3ObjectStore, prefix: str = "") -> list[ListedObject]:
        return [item for item in store.list_prefix(prefix) if self.has(item.key)]

    def uploads(self, store: S3ObjectStore, prefix: str = "") -> list[MultipartUpload]:
        """Unfinished uploads, without those of a copy that goes on: the hourly cleanups would abort them. By the file's
        name, not the upload's id: a service may list an upload under another id than it gave."""
        found = [up for up in store.list_multipart_uploads(prefix) if self.has(up.key)]
        copies = {item.key for item in store.list_prefix(UPLOADS_PREFIX)} if found else set()
        return [up for up in found if not any(note.startswith(notes_of(up.key)) for note in copies)]


def upload_note(key: str, upload_id: str) -> str:
    """Where the copy tool notes that an upload is its own."""
    return f"{notes_of(key)}{_digest(upload_id)}"


def notes_of(key: str) -> str:
    return f"{UPLOADS_PREFIX}{_digest(key)}/"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:40]


class _Remembered:
    """Which of the two has a key, by the last listing."""

    def __init__(self) -> None:
        self._found: dict[str, tuple[float, S3ObjectStore]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> S3ObjectStore | None:
        with self._lock:
            until, store = self._found.get(key, (0.0, None))
        return store if time.monotonic() < until else None

    def keep(self, found: dict[str, S3ObjectStore]) -> None:
        until = time.monotonic() + REMEMBERED_SECONDS
        with self._lock:
            if len(self._found) + len(found) > _REMEMBERED_KEYS:
                self._found.clear()
            self._found.update({key: (until, store) for key, store in found.items()})

    def forget(self, key: str) -> None:
        with self._lock:
            self._found.pop(key, None)


class MovingObjectStore:
    """An `ObjectStore` over two services (module docstring)."""

    def __init__(self, write: S3ObjectStore, other: S3ObjectStore, scope: Scope | None = None) -> None:
        self.write, self.other, self.scope = write, other, scope or Scope()
        self._where = _Remembered()
        self._buckets_seen = False

    def quick(self) -> MovingObjectStore:
        store = copy.copy(self)
        store.write, store.other = self.write.quick(), self.other.quick()
        store._where = _Remembered()  # it names the stores with the usual limits
        return store

    # -- Where a file is -----------------------------------------------------------------------------------------------

    def _find(self, key: str) -> tuple[S3ObjectStore, ObjectMeta | None]:
        """The service with the newer version, and that version. `write` for a file that is in neither."""
        asked = _pool.submit(self.other.head, key)
        mine, others = self.write.head(key), asked.result()
        if mine is None and others is None:
            self._see_buckets()
        if others is not None and (mine is None or other_is_newer(mine, others)):
            return self.other, others
        return self.write, mine

    def _see_buckets(self) -> None:
        """A bucket that isn't there answers like a file that isn't: raise instead. Once is enough."""
        if not self._buckets_seen:
            for store in (self.write, self.other):
                store.require_bucket()
            self._buckets_seen = True

    def _reader(self, key: str) -> S3ObjectStore:
        return self._find(key)[0]

    def head(self, key: str) -> ObjectMeta | None:
        return self._find(key)[1]

    def list_prefix(self, prefix: str) -> list[ListedObject]:
        asked = _pool.submit(self.scope.list, self.other, prefix)
        mine = {item.key: item for item in self.scope.list(self.write, prefix)}
        others = {item.key: item for item in asked.result()}
        found: dict[str, ListedObject] = {}
        where: dict[str, S3ObjectStore] = {}
        for key in sorted(mine.keys() | others.keys()):
            here, there = mine.get(key), others.get(key)
            if here is None or there is None:
                found[key], where[key] = here or there, self.write if here else self.other
            elif here.size_bytes != there.size_bytes:
                # Two versions. There are few of them, so ask.
                where[key], meta = self._find(key)
                if meta is not None:  # else deleted since
                    found[key] = ListedObject(key, meta.size_bytes, meta.last_modified, meta.etag)
            elif here.etag and here.etag == there.etag:
                found[key], where[key] = here, self.write
            else:
                # Most likely a copy: a big file's has another ETag. Whoever signs a link to it asks which to take.
                found[key] = max(here, there, key=lambda item: item.last_modified or _LONG_AGO)
        self._where.keep(where)
        return list(found.values())

    # -- Reading -------------------------------------------------------------------------------------------------------

    def presign_download(self, key: str, *, expires: int = DEFAULT_DOWNLOAD_EXPIRES_SECONDS) -> str:
        store = self._where.get(key) or self._reader(key)
        return store.presign_download(key, expires=expires)

    def read_prefix(self, key: str, n: int) -> bytes | None:
        return self._reader(key).read_prefix(key, n)

    def read_tail(self, key: str, n: int) -> bytes | None:
        return self._reader(key).read_tail(key, n)

    def read_range(self, key: str, start: int, n: int) -> bytes | None:
        return self._reader(key).read_range(key, start, n)

    def iter_bytes(self, key: str) -> Iterator[bytes]:
        yield from self._reader(key).iter_bytes(key)

    def open_stream(self, key: str) -> AbstractContextManager[ByteReader]:
        return self._reader(key).open_stream(key)

    # -- Writing -------------------------------------------------------------------------------------------------------

    def put_bytes(self, key: str, content: bytes, *, content_type: str = "application/octet-stream") -> None:
        self._where.forget(key)
        self.write.put_bytes(key, content, content_type=content_type)

    def put_stream(self, key: str, body: ByteReader, *, size_bytes: int) -> None:
        self._where.forget(key)
        self.write.put_stream(key, body, size_bytes=size_bytes)

    def upload_file(self, key: str, path: str) -> None:
        self._where.forget(key)
        self.write.upload_file(key, path)

    def presign_upload(
        self, key: str, *, content_type: str, max_bytes: int, expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS
    ) -> PresignedPost:
        """Only pictures go up like this, and their store doesn't move: R2 has no signed `POST`."""
        raise NotImplementedError("the compute store signs no POST")

    def presign_put(self, key: str, *, content_length: int, expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS) -> str:
        self._where.forget(key)
        return self.write.presign_put(key, content_length=content_length, expires=expires)

    def refuses_anonymous_reads(self, key: str) -> bool:
        return self.write.refuses_anonymous_reads(key)

    def delete(self, key: str) -> None:
        """From both. The first one again at the end: the copy tool may have copied the file there in between, from the
        second, and it looks once more whether the file is still there after each copy (`move.Copier`)."""
        self._where.forget(key)
        for store in (self.other, self.write, self.other):
            store.delete(key)

    # -- Uploads in parts ----------------------------------------------------------------------------------------------

    def create_multipart_upload(self, key: str) -> str:
        return self.write.create_multipart_upload(key)

    def presign_upload_part(
        self,
        key: str,
        *,
        upload_id: str,
        part_number: int,
        content_length: int,
        expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS,
    ) -> str:
        """For an upload that `create_multipart_upload` just began: nothing in Krater signs parts of an older one."""
        return self.write.presign_upload_part(
            key, upload_id=upload_id, part_number=part_number, content_length=content_length, expires=expires
        )

    def _began_on(self, key: str, upload_id: str) -> S3ObjectStore | None:
        """The service that has the unfinished upload. `None` when neither has: it ended."""
        return next((store for store in (self.write, self.other) if store.has_upload(key, upload_id=upload_id)), None)

    def complete_multipart_upload(self, key: str, *, upload_id: str, parts: list[tuple[int, str]]) -> None:
        self._where.forget(key)
        # Without one, `write` says what is wrong, or that it was finished before.
        store = self._began_on(key, upload_id) or self.write
        store.complete_multipart_upload(key, upload_id=upload_id, parts=parts)

    def list_multipart_uploads(self, prefix: str) -> list[MultipartUpload]:
        return [up for store in (self.write, self.other) for up in self.scope.uploads(store, prefix)]

    def last_part_at(self, key: str, *, upload_id: str) -> datetime | None:
        store = self._began_on(key, upload_id)
        return None if store is None else store.last_part_at(key, upload_id=upload_id)

    def abort_multipart_upload(self, key: str, *, upload_id: str) -> None:
        store = self._began_on(key, upload_id)
        if store is not None:
            store.abort_multipart_upload(key, upload_id=upload_id)


__all__ = ["TOOL_PREFIX", "MovingObjectStore", "Scope", "notes_of", "other_is_newer", "same", "upload_note"]
