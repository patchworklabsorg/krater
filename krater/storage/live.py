"""`S3ObjectStore`: boto3-backed `ObjectStore` for `KRATER_S3_MODE=live`, against any S3-compatible
object storage (SeaweedFS today; see `docs/dev/storage.md`).

Two boto3 clients, deliberately kept separate:

- `_internal`, signed against `s3_endpoint_url` (Docker's internal network in production, e.g.
  `http://storage:8333`; `http://localhost:8333` in dev), for server-side calls (`head`, `delete`) that
  never leave the backend.
- `_public`, signed against `s3_public_endpoint_url` (whatever a browser can actually resolve and
  reach), for anything whose URL is handed to a browser: `presign_upload`, `presign_download`. A URL
  presigned against the internal endpoint would embed a host the browser can't reach, and SigV4 signs
  the host into the signature, so it can't just be string-replaced after the fact either -- the request
  has to be signed against the right endpoint from the start.

Path-style addressing throughout (`s3={"addressing_style": "path"}`): SeaweedFS's S3 gateway doesn't
support virtual-hosted-style bucket URLs. SigV4 (`signature_version="s3v4"`) throughout too.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import boto3
from boto3.exceptions import Boto3Error, S3UploadFailedError
from boto3.s3.transfer import TransferConfig
from botocore import UNSIGNED
from botocore.client import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from urllib3.exceptions import HTTPError

from krater.config import Settings
from krater.storage.client import DEFAULT_DOWNLOAD_EXPIRES_SECONDS, DEFAULT_UPLOAD_EXPIRES_SECONDS
from krater.storage.errors import StorageUnavailableError
from krater.storage.types import ByteReader, ListedObject, MultipartUpload, ObjectMeta, PresignedPost

#: boto3 has added a CRC32 checksum of its own to every upload since 1.36, and not every S3 service takes those headers:
#: R2's documentation names some that it refuses. `when_required` is what it did before.
_BOTO_CONFIG = BotoConfig(
    signature_version="s3v4",
    s3={"addressing_style": "path"},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)
#: `quick`: boto3's own limits are a minute for each connect and each read, and several tries.
_QUICK_CONFIG = _BOTO_CONFIG.merge(
    BotoConfig(connect_timeout=3, read_timeout=15, retries={"total_max_attempts": 2, "mode": "standard"})
)

#: `put_stream`'s part size, and the most parts S3 takes: a bigger object gets bigger parts.
_PART_BYTES = 16 * 1024 * 1024
_MAX_PARTS = 10_000

#: What `check_access` writes and deletes.
SETUP_CHECK_KEY = "setup-check"

#: Lets a browser upload straight to the bucket and load thumbnails from it via presigned URLs, once the
#: storage endpoint is on a different origin from the portal. Verified against real SeaweedFS; see
#: docs/dev/storage.md before changing it.
BUCKET_CORS_RULES: list[dict[str, Any]] = [
    {
        "AllowedOrigins": ["*"],
        "AllowedMethods": ["GET", "PUT", "POST"],
        "AllowedHeaders": ["*"],
        "ExposeHeaders": ["ETag"],
        "MaxAgeSeconds": 3000,
    }
]


def upload_cors_rules(origin: str) -> list[dict[str, Any]]:
    """What a bucket for job images needs so that a page of `origin`, and no other, can send the parts of a SIF to it
    (`krater.compute.sif_upload`). The page reads the ETag of each answer."""
    return [
        {
            "AllowedOrigins": [origin],
            "AllowedMethods": ["PUT"],
            "AllowedHeaders": ["*"],
            "ExposeHeaders": ["ETag"],
            "MaxAgeSeconds": 3000,
        }
    ]


_BUCKET_ALREADY_EXISTS_CODES = ("BucketAlreadyOwnedByYou", "BucketAlreadyExists")


#: The metadata of a copy that `krater.storage.move` made: the ETag of what it is a copy of.
COPY_OF = "krater-copy-of"


def bare_etag(answer: dict[str, Any]) -> str | None:
    return (answer.get("ETag") or "").strip('"') or None


def _proxied(settings: Settings, config: BotoConfig) -> BotoConfig:
    """On the import worker, which fetches models too, `config` with its egress proxy: its only way to a hosted service.
    The storage beside it answers on http, past the proxy."""
    if not settings.compute_image_egress_proxy:
        return config
    return config.merge(BotoConfig(proxies={"https": settings.compute_image_egress_proxy}))


def _is_not_found(exc: ClientError) -> bool:
    error = exc.response.get("Error", {})
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return error.get("Code") in ("404", "NoSuchKey", "NotFound") or status == 404


def _is_denied(exc: ClientError) -> bool:
    return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") in (401, 403)


def _is_invalid_range(exc: ClientError) -> bool:
    """A `Range` past the end of a shorter-than-requested (including empty) object: not an error worth
    surfacing to `_read_range`'s caller, just fewer bytes than asked for."""
    error = exc.response.get("Error", {})
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return error.get("Code") == "InvalidRange" or status == 416


class S3ObjectStore:
    """An `ObjectStore` backed by a real S3-compatible bucket. `internal_client`/`public_client` are
    injectable for tests (e.g. botocore's `Stubber`); production code leaves them out and gets real
    boto3 clients built from `settings`."""

    def __init__(
        self,
        settings: Settings,
        *,
        bucket: str | None = None,
        internal_client: Any = None,
        public_client: Any = None,
        anonymous_clients: list[Any] | None = None,
    ) -> None:
        self._bucket = bucket or settings.s3_bucket
        self._quick_from = settings if internal_client is None else None
        self._internal = (
            internal_client if internal_client is not None else self._build_client(settings, settings.s3_endpoint_url)
        )
        self._public = (
            public_client
            if public_client is not None
            else self._build_client(settings, settings.s3_public_endpoint_url)
        )

        self._anonymous = anonymous_clients if anonymous_clients is not None else self._anonymous_clients(settings)

    @staticmethod
    def _anonymous_clients(settings: Settings) -> list[Any]:
        """Clients without a login, for each address the bucket answers on. A proxy at the public one could serve what
        the storage itself refuses. A loopback public address (development) is left out: no one else can reach it, nor
        can a worker in a container. The import worker reaches the public one through its egress proxy: it has no
        other way out."""
        endpoints = {settings.s3_endpoint_url}
        if urlsplit(settings.s3_public_endpoint_url).hostname not in ("localhost", "127.0.0.1", "::1"):
            endpoints.add(settings.s3_public_endpoint_url)
        config = _proxied(settings, BotoConfig(signature_version=UNSIGNED, s3={"addressing_style": "path"}))
        return [
            boto3.client("s3", endpoint_url=url, region_name=settings.s3_region, config=config)
            for url in sorted(endpoints)
        ]

    @staticmethod
    def _build_client(settings: Settings, endpoint_url: str, config: BotoConfig = _BOTO_CONFIG) -> Any:
        return boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key,
            config=_proxied(settings, config),
        )

    @property
    def bucket(self) -> str:
        return self._bucket

    @property
    def client(self) -> Any:
        """For `krater.storage.move` and `krater.storage.check_service`, which need more of S3 than an `ObjectStore`
        has."""
        return self._internal

    @property
    def public_client(self) -> Any:
        return self._public

    def require_bucket(self) -> None:
        """Raise when the bucket isn't there. A login that may not ask for it gets no answer to that."""
        try:
            self._internal.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            if not _is_denied(exc):
                raise StorageUnavailableError(f"no bucket {self._bucket!r}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError(f"no answer about bucket {self._bucket!r}: {exc}") from exc

    # -- Setup (not part of ObjectStore) ---------------------------------------------------------------

    def ensure_bucket(self) -> None:
        """Create the bucket if it's missing and (re)apply `BUCKET_CORS_RULES`. Idempotent, so it's safe
        to run on every deploy; see `krater.storage.ensure_bucket`."""
        try:
            self._ensure_bucket_exists()
            self._internal.put_bucket_cors(Bucket=self._bucket, CORSConfiguration={"CORSRules": BUCKET_CORS_RULES})
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not set up bucket {self._bucket!r}: {exc}") from exc

    def ensure_exists(self) -> None:
        """Create the bucket if it's missing, and change nothing about one that is there."""
        try:
            self._ensure_bucket_exists()
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not set up bucket {self._bucket!r}: {exc}") from exc

    def check_access(self) -> None:
        """Raise unless the login can write to the bucket and delete there. It asks nothing about the bucket itself: a
        login for a hosted one may read and write files and no more."""
        self.put_bytes(SETUP_CHECK_KEY, b"")
        self.delete(SETUP_CHECK_KEY)

    def allow_uploads_from(self, origin: str) -> None:
        """Let pages of `origin` upload to the bucket (`upload_cors_rules`). Replaces the bucket's CORS rules."""
        try:
            self._internal.put_bucket_cors(
                Bucket=self._bucket, CORSConfiguration={"CORSRules": upload_cors_rules(origin)}
            )
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not set the CORS rules of {self._bucket!r}: {exc}") from exc

    def _ensure_bucket_exists(self) -> None:
        try:
            self._internal.head_bucket(Bucket=self._bucket)
            return
        except ClientError as exc:
            if not _is_not_found(exc):
                raise
        try:
            self._internal.create_bucket(Bucket=self._bucket)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in _BUCKET_ALREADY_EXISTS_CODES:
                raise

    # -- ObjectStore protocol ------------------------------------------------------------------------

    def presign_upload(
        self, key: str, *, content_type: str, max_bytes: int, expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS
    ) -> PresignedPost:
        post = self._public.generate_presigned_post(
            Bucket=self._bucket,
            Key=key,
            Fields={"Content-Type": content_type},
            Conditions=[
                {"Content-Type": content_type},
                ["content-length-range", 1, max_bytes],
            ],
            ExpiresIn=expires,
        )
        return PresignedPost(url=post["url"], fields=dict(post["fields"]))

    def presign_download(self, key: str, *, expires: int = DEFAULT_DOWNLOAD_EXPIRES_SECONDS) -> str:
        return self._public.generate_presigned_url(
            "get_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=expires
        )

    def quick(self) -> S3ObjectStore:
        if self._quick_from is None:  # an injected client
            return self
        store = copy.copy(self)
        store._internal = self._build_client(self._quick_from, self._quick_from.s3_endpoint_url, _QUICK_CONFIG)
        return store

    def head(self, key: str) -> ObjectMeta | None:
        try:
            response = self._internal.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_not_found(exc):
                return None
            raise StorageUnavailableError(f"could not head {key!r}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError(f"could not head {key!r}: {exc}") from exc
        return ObjectMeta(
            size_bytes=int(response["ContentLength"]),
            content_type=response.get("ContentType"),
            last_modified=response.get("LastModified"),
            etag=bare_etag(response),
            copy_of=response.get("Metadata", {}).get(COPY_OF),
        )

    def read_prefix(self, key: str, n: int) -> bytes | None:
        return self._read_range(key, f"bytes=0-{n - 1}")

    def read_tail(self, key: str, n: int) -> bytes | None:
        return self._read_range(key, f"bytes=-{n}")

    def read_range(self, key: str, start: int, n: int) -> bytes | None:
        return self._read_range(key, f"bytes={start}-{start + n - 1}")

    def _read_range(self, key: str, asked: str) -> bytes | None:
        try:
            response = self._internal.get_object(Bucket=self._bucket, Key=key, Range=asked)
            return response["Body"].read()  # the connection can fail here too
        except ClientError as exc:
            if _is_not_found(exc):
                return None
            if _is_invalid_range(exc):
                return b""
            raise StorageUnavailableError(f"could not read {key!r}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError(f"could not read {key!r}: {exc}") from exc

    def iter_bytes(self, key: str) -> Iterator[bytes]:
        try:
            yield from self._internal.get_object(Bucket=self._bucket, Key=key)["Body"].iter_chunks(1 << 20)
        except (ClientError, BotoCoreError, HTTPError) as exc:
            raise StorageUnavailableError(f"could not read {key!r}: {exc}") from exc

    def put_bytes(self, key: str, content: bytes, *, content_type: str = "application/octet-stream") -> None:
        try:
            self._internal.put_object(Bucket=self._bucket, Key=key, Body=content, ContentType=content_type)
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not write {key!r}: {exc}") from exc

    @contextmanager
    def open_stream(self, key: str) -> Iterator[ByteReader]:
        try:
            response = self._internal.get_object(Bucket=self._bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not read {key!r}: {exc}") from exc
        try:
            with closing(response["Body"]) as body:
                yield body
        except BotoCoreError as exc:  # the connection failed partway through the body
            raise StorageUnavailableError(f"could not read {key!r}: {exc}") from exc

    def put_stream(self, key: str, body: ByteReader, *, size_bytes: int) -> None:
        # One part at a time: the worker copies big files beside the scheduler, and shouldn't hold many parts of one.
        config = TransferConfig(
            multipart_threshold=_PART_BYTES,
            multipart_chunksize=max(_PART_BYTES, -(-size_bytes // (_MAX_PARTS - 1))),
            max_concurrency=1,
            use_threads=False,
        )
        try:
            self._internal.upload_fileobj(body, self._bucket, key, Config=config)
        except (ClientError, BotoCoreError, Boto3Error) as exc:
            raise StorageUnavailableError(f"could not write {key!r}: {exc}") from exc

    def upload_file(self, key: str, path: str) -> None:
        try:
            self._internal.upload_file(path, self._bucket, key)
        except (ClientError, BotoCoreError, S3UploadFailedError) as exc:
            raise StorageUnavailableError(f"could not write {key!r}: {exc}") from exc

    def refuses_anonymous_reads(self, key: str) -> bool:
        self.put_bytes(key, b"")
        return all(self._refuses(client, key) for client in self._anonymous)

    def _refuses(self, client: Any, key: str) -> bool:
        try:
            client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if _is_denied(exc):
                return True
            if exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 400 and self.head(key) is not None:
                # R2 calls a request without a login a bad one. With a login the same object is there, so it is the
                # login that made the difference.
                return True
            raise StorageUnavailableError(f"could not check that {key!r} is private: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError(f"could not check that {key!r} is private: {exc}") from exc
        return False

    def delete(self, key: str) -> None:
        try:
            self._internal.delete_object(Bucket=self._bucket, Key=key)
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not delete {key!r}: {exc}") from exc

    def presign_put(self, key: str, *, content_length: int, expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS) -> str:
        return self._public.generate_presigned_url(
            "put_object",
            Params={"Bucket": self._bucket, "Key": key, "ContentLength": content_length},
            ExpiresIn=expires,
        )

    def list_prefix(self, prefix: str) -> list[ListedObject]:
        try:
            pages = self._internal.get_paginator("list_objects_v2").paginate(Bucket=self._bucket, Prefix=prefix)
            return [
                ListedObject(
                    key=item["Key"],
                    size_bytes=int(item["Size"]),
                    last_modified=item.get("LastModified"),
                    etag=bare_etag(item),
                )
                for page in pages
                for item in page.get("Contents", [])
            ]
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not list {prefix!r}: {exc}") from exc

    def create_multipart_upload(self, key: str) -> str:
        try:
            return self._internal.create_multipart_upload(Bucket=self._bucket, Key=key)["UploadId"]
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not start an upload of {key!r}: {exc}") from exc

    def presign_upload_part(
        self,
        key: str,
        *,
        upload_id: str,
        part_number: int,
        content_length: int,
        expires: int = DEFAULT_UPLOAD_EXPIRES_SECONDS,
    ) -> str:
        return self._public.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": self._bucket,
                "Key": key,
                "UploadId": upload_id,
                "PartNumber": part_number,
                "ContentLength": content_length,
            },
            ExpiresIn=expires,
        )

    def complete_multipart_upload(self, key: str, *, upload_id: str, parts: list[tuple[int, str]]) -> None:
        try:
            self._internal.complete_multipart_upload(
                Bucket=self._bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": [{"PartNumber": n, "ETag": etag} for n, etag in sorted(parts)]},
            )
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not finish the upload of {key!r}: {exc}") from exc

    def list_multipart_uploads(self, prefix: str) -> list[MultipartUpload]:
        try:
            pages = self._internal.get_paginator("list_multipart_uploads").paginate(Bucket=self._bucket, Prefix=prefix)
            return [
                MultipartUpload(key=item["Key"], upload_id=item["UploadId"], initiated=item.get("Initiated"))
                for page in pages
                for item in page.get("Uploads", [])
            ]
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not list uploads under {prefix!r}: {exc}") from exc

    def has_upload(self, key: str, *, upload_id: str) -> bool:
        """Whether the multipart upload is one of this store's and unfinished. A service may call another one's upload
        id malformed instead of unknown, so any answer that blames the request means no."""
        try:
            self._internal.list_parts(Bucket=self._bucket, Key=key, UploadId=upload_id, MaxParts=1)
        except ClientError as exc:
            status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)
            if 400 <= status < 500 and status not in (401, 403, 408, 429):
                return False
            raise StorageUnavailableError(f"could not look for an upload of {key!r}: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageUnavailableError(f"could not look for an upload of {key!r}: {exc}") from exc
        return True

    def last_part_at(self, key: str, *, upload_id: str) -> datetime | None:
        try:
            pages = self._internal.get_paginator("list_parts").paginate(
                Bucket=self._bucket, Key=key, UploadId=upload_id
            )
            return max((part["LastModified"] for page in pages for part in page.get("Parts", [])), default=None)
        except self._internal.exceptions.NoSuchUpload:
            return None  # finished or aborted since it was listed
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not list the parts of {key!r}: {exc}") from exc

    def abort_multipart_upload(self, key: str, *, upload_id: str) -> None:
        try:
            self._internal.abort_multipart_upload(Bucket=self._bucket, Key=key, UploadId=upload_id)
        except self._internal.exceptions.NoSuchUpload:
            return  # finished or aborted since it was listed
        except (ClientError, BotoCoreError) as exc:
            raise StorageUnavailableError(f"could not abort the upload of {key!r}: {exc}") from exc


__all__ = ["BUCKET_CORS_RULES", "COPY_OF", "S3ObjectStore", "bare_etag", "upload_cors_rules"]
