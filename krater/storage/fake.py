"""`FakeObjectStore`: an in-memory `ObjectStore` for `KRATER_S3_MODE=fake` (development and tests).

Makes no network calls. Keeps just enough bookkeeping (size + content type + a byte prefix per key) for
`krater.services.screenshots` to exercise the real confirm/head/read_prefix/delete flow, including its
magic-byte signature check. A test that wants to simulate "the browser successfully uploaded through the
presigned POST" calls `put` directly, mirroring how `FakeVast.set_status` simulates a fact a
real server would otherwise report.
"""

from __future__ import annotations

import io
import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from krater.storage.errors import StorageUnavailableError
from krater.storage.types import ByteReader, ListedObject, MultipartUpload, ObjectMeta, PresignedPost


class FakeObjectStore:
    def __init__(self) -> None:
        self._objects: dict[str, ObjectMeta] = {}
        self._content: dict[str, bytes] = {}
        #: When a test says an object was written (`put(modified=...)`), for `list_prefix`.
        self.modified: dict[str, datetime] = {}
        #: upload id -> key, for multipart uploads started and not yet completed.
        self.multipart_uploads: dict[str, str] = {}
        #: When a test says the newest part of an upload arrived, by upload id.
        self.last_parts: dict[str, datetime] = {}
        self._upload_ids = itertools.count(1)
        #: A test sets it for a bucket that anyone can read.
        self.public = False

    # -- ObjectStore protocol ------------------------------------------------------------------------

    def presign_upload(self, key: str, *, content_type: str, max_bytes: int, expires: int = 300) -> PresignedPost:
        del expires
        # A fake URL, never actually POSTed to in tests -- callers that need to simulate a completed
        # upload use `put` below instead. The fields still carry the real policy inputs so a test can
        # assert on them if it wants to.
        return PresignedPost(
            url=f"fake://krater-storage/{key}",
            fields={"key": key, "Content-Type": content_type, "x-fake-max-bytes": str(max_bytes)},
        )

    def presign_download(self, key: str, *, expires: int = 3600) -> str:
        return f"fake://krater-storage/{key}?expires={expires}"

    def quick(self) -> FakeObjectStore:
        return self

    def head(self, key: str) -> ObjectMeta | None:
        return self._objects.get(key)

    def read_prefix(self, key: str, n: int) -> bytes | None:
        content = self._content.get(key)
        if content is None:
            return None
        return content[:n]

    def read_tail(self, key: str, n: int) -> bytes | None:
        content = self._content.get(key)
        if content is None:
            return None
        return content[-n:] if n else b""

    def read_range(self, key: str, start: int, n: int) -> bytes | None:
        content = self._content.get(key)
        return None if content is None else content[start : start + n]

    def iter_bytes(self, key: str) -> Iterator[bytes]:
        if key not in self._content:
            raise StorageUnavailableError(f"no object {key!r}")
        content = self._content[key]
        for start in range(0, len(content), 1 << 20):
            yield content[start : start + (1 << 20)]

    def put_bytes(self, key: str, content: bytes, *, content_type: str = "application/octet-stream") -> None:
        self._objects[key] = ObjectMeta(size_bytes=len(content), content_type=content_type)
        self._content[key] = content

    @contextmanager
    def open_stream(self, key: str) -> Iterator[ByteReader]:
        if key not in self._objects:
            raise StorageUnavailableError(f"no object {key!r}")
        yield io.BytesIO(self._content.get(key, b""))

    def put_stream(self, key: str, body: ByteReader, *, size_bytes: int) -> None:
        del size_bytes
        self.put_bytes(key, body.read())

    def upload_file(self, key: str, path: str) -> None:
        with open(path, "rb") as file:
            self.put_bytes(key, file.read())

    def refuses_anonymous_reads(self, key: str) -> bool:
        return not self.public

    def delete(self, key: str) -> None:
        self._objects.pop(key, None)
        self._content.pop(key, None)

    def presign_put(self, key: str, *, content_length: int, expires: int = 300) -> str:
        return f"fake://krater-storage/{key}?put&length={content_length}&expires={expires}"

    def list_prefix(self, prefix: str) -> list[ListedObject]:
        return [
            ListedObject(key=k, size_bytes=m.size_bytes, last_modified=self.modified.get(k))
            for k, m in sorted(self._objects.items())
            if k.startswith(prefix)
        ]

    def create_multipart_upload(self, key: str) -> str:
        upload_id = f"upload-{next(self._upload_ids)}"
        self.multipart_uploads[upload_id] = key
        return upload_id

    def list_multipart_uploads(self, prefix: str) -> list[MultipartUpload]:
        return [
            MultipartUpload(key=key, upload_id=upload_id, initiated=None)
            for upload_id, key in sorted(self.multipart_uploads.items())
            if key.startswith(prefix)
        ]

    def last_part_at(self, key: str, *, upload_id: str) -> datetime | None:
        return self.last_parts.get(upload_id) if self.multipart_uploads.get(upload_id) == key else None

    def abort_multipart_upload(self, key: str, *, upload_id: str) -> None:
        if self.multipart_uploads.get(upload_id) == key:
            del self.multipart_uploads[upload_id]

    def presign_upload_part(
        self, key: str, *, upload_id: str, part_number: int, content_length: int, expires: int = 300
    ) -> str:
        return (
            f"fake://krater-storage/{key}?uploadId={upload_id}&partNumber={part_number}"
            f"&length={content_length}&expires={expires}"
        )

    def complete_multipart_upload(self, key: str, *, upload_id: str, parts: list[tuple[int, str]]) -> None:
        if self.multipart_uploads.pop(upload_id, None) != key:
            raise ValueError(f"no multipart upload {upload_id!r} for {key!r}")
        self._objects[key] = ObjectMeta(size_bytes=len(parts), content_type=None)

    # -- Test helpers ----------------------------------------------------------------------------------

    def put(
        self,
        key: str,
        *,
        content_type: str,
        size_bytes: int,
        content: bytes = b"",
        modified: datetime | None = None,
    ) -> None:
        """Simulate a browser having uploaded `key` through the presigned POST above. `content` is the
        object's actual bytes (or just enough of a prefix for a signature check) -- tests that need
        `confirm_screenshot` to accept the upload must pass real magic bytes here; the default (empty)
        deliberately fails any signature check, the same way an empty/garbage upload would for real."""
        self._objects[key] = ObjectMeta(size_bytes=size_bytes, content_type=content_type)
        self._content[key] = content
        if modified is not None:
            self.modified[key] = modified


__all__ = ["FakeObjectStore"]
