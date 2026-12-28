"""Two S3 services for the tests of a move (`krater.storage.moving`, `krater.storage.move`): in memory, or real ones.

`MemoryClient` is the part of boto3's S3 client that Krater uses, with S3's rules for conditions and parts. What
SeaweedFS itself does is tested by running the same tests on two real servers (`-m live`, `STORAGE_LIVE_ENDPOINTS`).
"""

from __future__ import annotations

import base64
import hashlib
import io
import itertools
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import boto3
import httpx
from botocore.exceptions import ClientError
from botocore.response import StreamingBody

from krater.config import Settings
from krater.storage.live import S3ObjectStore


def error(code: str, status: int) -> ClientError:
    return ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Test")


@dataclass
class _Stored:
    body: bytes
    etag: str
    at: datetime
    about: dict[str, Any]


@dataclass
class _Upload:
    key: str
    about: dict[str, Any]
    parts: dict[int, tuple[bytes, str]] = field(default_factory=dict)


class MemoryClient:
    _names = itertools.count(1)

    def __init__(self) -> None:
        self.name = f"service-{next(self._names)}"
        self.buckets: dict[str, dict[str, _Stored]] = {}
        self.uploads: dict[str, _Upload] = {}
        self.down = False
        #: How far its clock is from this computer's.
        self.ahead = timedelta()

    class exceptions:  # noqa: N801 (boto3's name)
        class NoSuchUpload(ClientError):
            pass

    def _bucket(self, name: str) -> dict[str, _Stored]:
        if self.down:
            raise error("ServiceUnavailable", 503)
        if name not in self.buckets:
            raise error("NoSuchBucket", 404)
        return self.buckets[name]

    def _object(self, bucket: str, key: str) -> _Stored:
        found = self._bucket(bucket).get(key)
        if found is None:
            raise error("NoSuchKey", 404)
        return found

    def _upload(self, upload_id: str, key: str) -> _Upload:
        if self.down:
            raise error("ServiceUnavailable", 503)
        found = self.uploads.get(upload_id)
        if found is None or found.key != key:
            raise self.exceptions.NoSuchUpload(error("NoSuchUpload", 404).response, "Test")
        return found

    def _expect(self, bucket: str, key: str, if_match: str | None, if_none_match: str | None) -> None:
        there = self._bucket(bucket).get(key)
        if if_none_match == "*" and there is not None:
            raise error("PreconditionFailed", 412)
        if if_match is not None and (there is None or f'"{there.etag}"' != if_match):
            raise error("PreconditionFailed", 412)

    def _store(self, bucket: str, key: str, body: bytes, etag: str, about: dict[str, Any]) -> dict[str, str]:
        self._bucket(bucket)[key] = _Stored(body, etag, datetime.now(UTC) + self.ahead, about)
        return {"ETag": f'"{etag}"'}

    def create_bucket(self, *, Bucket: str) -> None:
        self.buckets.setdefault(Bucket, {})

    def head_bucket(self, *, Bucket: str) -> None:
        self._bucket(Bucket)

    def put_object(
        self,
        *,
        Bucket: str,
        Key: str,
        Body: bytes = b"",
        ContentMD5: str | None = None,
        IfMatch: str | None = None,
        IfNoneMatch: str | None = None,
        **about: Any,
    ) -> dict[str, str]:
        self._expect(Bucket, Key, IfMatch, IfNoneMatch)
        self._check(Body, ContentMD5)
        return self._store(Bucket, Key, bytes(Body), hashlib.md5(Body).hexdigest(), about)

    @staticmethod
    def _check(body: bytes, said: str | None) -> None:
        if said is not None and base64.b64encode(hashlib.md5(body).digest()).decode() != said:
            raise error("BadDigest", 400)

    def _answer(self, found: _Stored) -> dict[str, Any]:
        kept = {"ContentType": "binary/octet-stream", "Metadata": {}, **found.about}
        return {**kept, "ETag": f'"{found.etag}"', "LastModified": found.at, "ContentLength": len(found.body)}

    def head_object(self, *, Bucket: str, Key: str, IfMatch: str | None = None) -> dict[str, Any]:
        found = self._object(Bucket, Key)
        self._expect(Bucket, Key, IfMatch, None)
        return self._answer(found)

    def get_object(
        self, *, Bucket: str, Key: str, Range: str | None = None, IfMatch: str | None = None
    ) -> dict[str, Any]:
        found = self._object(Bucket, Key)
        self._expect(Bucket, Key, IfMatch, None)
        body = found.body
        if Range is not None:
            start, _, end = Range.removeprefix("bytes=").partition("-")
            if start and int(start) >= len(body):
                raise error("InvalidRange", 416)
            body = body[int(start) : int(end) + 1] if start else body[-int(end) :]
        return {**self._answer(found), "Body": StreamingBody(io.BytesIO(body), len(body))}

    def delete_object(self, *, Bucket: str, Key: str) -> None:
        self._bucket(Bucket).pop(Key, None)

    def create_multipart_upload(self, *, Bucket: str, Key: str, **about: Any) -> dict[str, str]:
        self._bucket(Bucket)
        upload_id = f"{self.name}-{uuid.uuid4().hex}"
        self.uploads[upload_id] = _Upload(Key, about)
        return {"UploadId": upload_id}

    def upload_part(
        self, *, Bucket: str, Key: str, UploadId: str, PartNumber: int, Body: bytes, ContentMD5: str | None = None
    ) -> dict[str, str]:
        del Bucket
        self._check(Body, ContentMD5)
        # Like R2's, a part's ETag isn't the MD5 of its content.
        etag = f'"{self.name}-{hashlib.sha1(Body).hexdigest()}"'
        self._upload(UploadId, Key).parts[PartNumber] = (bytes(Body), etag)
        return {"ETag": etag}

    def list_parts(self, *, Bucket: str, Key: str, UploadId: str, MaxParts: int = 1000) -> dict[str, Any]:
        del Bucket, MaxParts
        parts = self._upload(UploadId, Key).parts
        now = datetime.now(UTC)
        return {
            "Parts": [
                {"PartNumber": number, "Size": len(body), "ETag": etag, "LastModified": now}
                for number, (body, etag) in sorted(parts.items())
            ]
        }

    def complete_multipart_upload(
        self,
        *,
        Bucket: str,
        Key: str,
        UploadId: str,
        MultipartUpload: dict[str, Any],
        IfMatch: str | None = None,
        IfNoneMatch: str | None = None,
    ) -> None:
        upload = self._upload(UploadId, Key)
        self._expect(Bucket, Key, IfMatch, IfNoneMatch)
        bodies = []
        for part in MultipartUpload["Parts"]:
            body, etag = upload.parts[part["PartNumber"]]
            assert part["ETag"] == etag
            bodies.append(body)
        assert len({len(body) for body in bodies[:-1]}) <= 1, "R2 takes only parts of one size"
        whole = b"".join(bodies)
        self._store(
            Bucket, Key, whole, f"{hashlib.md5((self.name).encode() + whole).hexdigest()}-{len(bodies)}", upload.about
        )
        del self.uploads[UploadId]

    def abort_multipart_upload(self, *, Bucket: str, Key: str, UploadId: str) -> None:
        del Bucket
        self._upload(UploadId, Key)
        del self.uploads[UploadId]

    def get_paginator(self, name: str) -> Any:
        client = self

        class Pages:
            def paginate(self, *, Bucket: str, Prefix: str = "", **more: Any) -> list[dict[str, Any]]:
                if name == "list_parts":
                    return [client.list_parts(Bucket=Bucket, **more)]
                there = client._bucket(Bucket)
                if name == "list_multipart_uploads":
                    found = [
                        {"Key": u.key, "UploadId": i} for i, u in client.uploads.items() if u.key.startswith(Prefix)
                    ]
                    return [{"Uploads": found}]
                return [
                    {
                        "Contents": [
                            {"Key": key, "Size": len(o.body), "LastModified": o.at, "ETag": f'"{o.etag}"'}
                            for key, o in sorted(there.items())
                            if key.startswith(Prefix)
                        ]
                    }
                ]

        return Pages()

    def generate_presigned_url(self, name: str, *, Params: dict[str, Any], ExpiresIn: int) -> str:
        del ExpiresIn
        url = f"memory://{self.name}/{uuid.uuid4()}"
        _signed[url] = (self, name, Params)
        return url


_signed: dict[str, tuple[MemoryClient, str, dict[str, Any]]] = {}


def send(url: str, body: bytes) -> str:
    """What a machine or a browser does with a signed link: PUT. Returns the ETag."""
    if url.startswith("http"):
        answer = httpx.put(url, content=body)
        answer.raise_for_status()
        return answer.headers["ETag"]
    client, name, params = _signed[url]
    assert params["ContentLength"] == len(body)
    given = {key: value for key, value in params.items() if key != "ContentLength"}
    return getattr(client, name)(**given, Body=body)["ETag"]


def fetch(url: str) -> bytes:
    if url.startswith("http"):
        return httpx.get(url).raise_for_status().content
    client, _, params = _signed[url]
    return client.get_object(**params)["Body"].read()


class Hooked:
    """A client that calls back just before one of its operations, and counts them."""

    def __init__(self, client: Any) -> None:
        self._client, self._before, self.calls = client, {}, []

    def before(self, name: str, act: Callable[[], None], *, times: int = 1, skip: int = 0) -> None:
        self._before[name] = [act, times, skip]

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._client, name)
        if name in ("get_paginator", "exceptions", "generate_presigned_url", "meta"):
            return found

        def call(**given: Any) -> Any:
            hook = self._before.get(name)
            if hook is not None and hook[2] > 0:
                hook[2] -= 1
            elif hook is not None and hook[1] > 0:
                hook[1] -= 1
                hook[0]()
            self.calls.append(name)
            return found(**given)

        return call


def settings(endpoint: str = "") -> Settings:
    return Settings(
        s3_mode="live",
        s3_endpoint_url=endpoint or "http://storage:8333",
        s3_public_endpoint_url=endpoint or "http://storage:8333",
        s3_access_key_id="krater",
        s3_secret_access_key="krater-dev-secret",
    )


def store(bucket: str, endpoint: str = "") -> S3ObjectStore:
    """A store on a service in memory, or on the one at `endpoint`. `store.client` is `Hooked`."""
    if endpoint:
        made = S3ObjectStore(settings(endpoint), bucket=bucket)
        made._internal = Hooked(made._internal)
    else:
        client = MemoryClient()
        made = S3ObjectStore(
            settings(), bucket=bucket, internal_client=Hooked(client), public_client=client, anonymous_clients=[]
        )
    made.client.create_bucket(Bucket=bucket)
    return made


def remove(made: S3ObjectStore) -> None:
    """Delete a test's bucket on a real server: each takes volumes of its own there, and those run out."""
    for item in made.list_prefix(""):
        made.delete(item.key)
    boto3.client(
        "s3",
        endpoint_url=made.client.meta.endpoint_url,
        region_name="us-east-1",
        aws_access_key_id="krater",
        aws_secret_access_key="krater-dev-secret",
    ).delete_bucket(Bucket=made.bucket)
