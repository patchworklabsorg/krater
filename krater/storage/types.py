"""Data carried out of `krater.storage`. See `krater/storage/client.py` for how each is produced."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class ByteReader(Protocol):
    """Anything with `read(n)`: an object's body, or a wrapper that hashes what passes through."""

    def read(self, n: int | None = -1, /) -> bytes: ...


@dataclass(frozen=True)
class PresignedPost:
    """A presigned S3 `POST` policy: the browser posts the file straight to `url`, with `fields` sent
    as form fields alongside it (in any order, before the file field itself).

    Carries a `content-length-range` condition and an exact `Content-Type` match baked into the signed
    policy, so storage itself enforces the size limit -- the server never has to stream the upload
    through itself just to reject an oversized file.
    """

    url: str
    fields: dict[str, str]


@dataclass(frozen=True)
class ObjectMeta:
    """What `ObjectStore.head` reports about an object that exists."""

    size_bytes: int
    content_type: str | None
    last_modified: datetime | None = None
    #: Without its quotes. It changes with the content, and isn't the same in two stores: a file in parts has another.
    etag: str | None = None
    #: In a copy that `krater.storage.move` made: the ETag of what it is a copy of.
    copy_of: str | None = None


@dataclass(frozen=True)
class ListedObject:
    """One object under a prefix, from `ObjectStore.list_prefix`."""

    key: str
    size_bytes: int
    # When it was last written (S3's LastModified), if the store says.
    last_modified: datetime | None = None
    #: As in `ObjectMeta`.
    etag: str | None = None


@dataclass(frozen=True)
class MultipartUpload:
    """A multipart upload started and not finished. `initiated` is `None` when the backend doesn't say (SeaweedFS
    4.47 lists only the key and the upload id)."""

    key: str
    upload_id: str
    initiated: datetime | None


__all__ = ["ByteReader", "ListedObject", "MultipartUpload", "ObjectMeta", "PresignedPost"]
