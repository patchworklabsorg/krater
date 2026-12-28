"""Try everything that Krater needs of an S3 service on a real bucket, and say what doesn't work (docs/dev/r2.md).

    python -m krater.storage.check_service

It is the bucket that `KRATER_COMPUTE_S3_*` name, with the login that they name. Run it before anything is copied there.
It never prints the login. It
writes a few small files under `krater-check-.../`, about 20 MB, and deletes them again. It takes about a minute.

A line begins with `ok`, `FAIL` (Krater doesn't work on this bucket) or `note` (it works, and you should know). The exit
code is 1 if anything failed.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from krater.config import get_settings
from krater.storage import places
from krater.storage.errors import StorageError
from krater.storage.live import COPY_OF, S3ObjectStore

#: The least that a part may have, but for the last (S3's rule and R2's).
PART = 5 * 1024 * 1024
_WRONG_ETAG = '"00000000000000000000000000000000"'

_SIZE_NOT_KEPT = "Krater counts a file's real size only once it is there, so someone can store more than their limit"

_RULE_ENDS_THEM = (
    "What Krater can't find there it can't clean up, so the bucket needs a lifecycle rule that ends unfinished uploads "
    "(R2 has one by default, after 7 days)"
)
#: How long an upload may take to show in the listing.
LISTING_WAIT_SECONDS = 30

Say = Callable[[str], None]


class Note(Exception):
    """Something to know that breaks nothing."""


class Check:
    def __init__(self, store: S3ObjectStore, place: places.Place, origin: str, say: Say) -> None:
        self.store, self.place, self.origin, self.say = store, place, origin, say
        self.folder = f"krater-check-{uuid.uuid4()}/"
        self.http = httpx.Client(timeout=60)
        self.failed = 0

    def run(self) -> int:
        checks = [
            ("the bucket is there, and the login may read and write files", self.reads_and_writes),
            ("names with spaces and signs, and an empty file", self.names),
            ("a listing shows a file at once, and a deleted one no more", self.listing),
            ("a write only where nothing is, or over a known version", self.conditions),
            ("an upload in parts", self.parts),
            ("a write only where nothing is, for an upload in parts", self.conditional_parts),
            ("an upload in parts can be listed and aborted", self.unfinished),
            ("the service knows an upload id that isn't its own from its own", self.foreign_upload),
            ("a signed link reads a file", self.signed_download),
            ("a signed link writes a file", self.signed_upload),
            ("a signed link takes no bigger file", lambda: self.refused_upload(100, b"x" * 200)),
            ("a signed link takes no smaller file", lambda: self.refused_upload(100, b"x" * 50)),
            ("a signed link for a part takes only its size", self.refused_part),
            ("nobody reads a file without a login", self.private),
            (f"a page of {self.origin} may upload and download", self.cors),
            ("the same file can be written twice in a row", self.twice),
            ("the service's clock agrees with this one", self.clock),
        ]
        try:
            for name, check in checks:
                self._one(name, check)
        finally:
            self._tidy()
        self.say(
            f"{self.failed} of {len(checks)} checks failed: don't move a store here."
            if self.failed
            else "Everything that Krater needs works."
        )
        return 1 if self.failed else 0

    def _one(self, name: str, check: Callable[[], None]) -> None:
        try:
            check()
        except Note as note:
            self.say(f"note  {name}: {note}")
        except (AssertionError, StorageError, ClientError, BotoCoreError, httpx.HTTPError) as exc:
            self.failed += 1
            self.say(f"FAIL  {name}: {exc or type(exc).__name__}")
        else:
            self.say(f"ok    {name}")

    def _tidy(self) -> None:
        with contextlib.suppress(StorageError):
            for upload in self.store.list_multipart_uploads(self.folder):
                self.store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
            for item in self.store.list_prefix(self.folder):
                self.store.delete(item.key)

    # -- Files ---------------------------------------------------------------------------------------------------------

    def reads_and_writes(self) -> None:
        key, content = self.folder + "a.txt", b"0123456789"
        self.store.put_bytes(key, content, content_type="text/plain")
        meta = self.store.head(key)
        assert meta is not None, "a file that was just written isn't there"
        assert (meta.size_bytes, meta.content_type) == (10, "text/plain"), f"it came back as {meta}"
        assert meta.etag, "it has no ETag"
        assert self.store.read_prefix(key, 4) == b"0123", "its first bytes came back wrong"
        assert self.store.read_tail(key, 4) == b"6789", "its last bytes came back wrong"
        assert self.store.read_range(key, 3, 4) == b"3456", "a range of it came back wrong"
        assert self.store.read_range(key, 50, 4) == b"", "a range past its end isn't empty"
        assert self.store.head(self.folder + "none") is None, "a file that isn't there has an answer"
        if meta.etag != hashlib.md5(content, usedforsecurity=False).hexdigest():
            raise Note("a small file's ETag isn't its MD5, so the copy tool has to ask for each file")

    def names(self) -> None:
        for name in ("b/epoch=3-step=100 (1).ckpt", "b/a+b@c,d~e é.bin"):
            self.store.put_bytes(self.folder + name, b"")
            meta = self.store.head(self.folder + name)
            assert meta is not None and meta.size_bytes == 0, f"{name!r} didn't come back"

    def listing(self) -> None:
        key = self.folder + "c/1"
        self.store.put_bytes(key, b"1")
        assert [item.key for item in self.store.list_prefix(self.folder + "c/")] == [key], "it isn't in the listing"
        self.store.delete(key)
        self.store.delete(key)  # one that is gone is no error
        assert not self.store.list_prefix(self.folder + "c/"), "it still is in the listing"

    def _put(self, key: str, content: bytes, **condition: str) -> None:
        self.store.client.put_object(
            Bucket=self.store.bucket,
            Key=key,
            Body=content,
            ContentMD5=base64.b64encode(hashlib.md5(content, usedforsecurity=False).digest()).decode(),
            Metadata={COPY_OF: "an-etag-2"},
            **condition,
        )

    def _refused(self, act: Callable[[], object], what: str) -> None:
        try:
            act()
        except ClientError as exc:
            status = exc.response["ResponseMetadata"]["HTTPStatusCode"]
            assert status == 412, f"{what} answered {status}, not 412"
        else:
            raise AssertionError(f"{what} went through: a copy could replace a newer file")

    def conditions(self) -> None:
        key = self.folder + "d"
        self._put(key, b"one", IfNoneMatch="*")
        meta = self.store.head(key)
        assert meta is not None and meta.copy_of == "an-etag-2", "the mark of a copy didn't stay"
        self._refused(lambda: self._put(key, b"two", IfNoneMatch="*"), "a write where a file is")
        self._refused(lambda: self._put(key, b"two", IfMatch=_WRONG_ETAG), "a write over another version")
        self._put(key, b"two", IfMatch=f'"{meta.etag}"')
        read = {"Bucket": self.store.bucket, "Key": key, "Range": "bytes=0-1", "IfMatch": _WRONG_ETAG}
        self._refused(lambda: self.store.client.get_object(**read), "a read of another version")

    # -- Uploads in parts ----------------------------------------------------------------------------------------------

    def _in_parts(self, key: str) -> tuple[str, list[tuple[int, str]]]:
        """Two parts, by signed links, as a machine sends them."""
        upload_id = self.store.create_multipart_upload(key)
        parts = []
        for number, content in ((1, b"1" * PART), (2, b"2" * 1000)):
            url = self.store.presign_upload_part(
                key, upload_id=upload_id, part_number=number, content_length=len(content)
            )
            answer = self.http.put(url, content=content)
            assert answer.status_code == 200, f"part {number} answered {answer.status_code}: {answer.text[:300]}"
            assert answer.headers.get("etag"), f"part {number} has no ETag"
            parts.append((number, answer.headers["etag"]))
        return upload_id, parts

    def parts(self) -> None:
        key = self.folder + "e"
        upload_id, parts = self._in_parts(key)
        assert self.store.last_part_at(key, upload_id=upload_id) is not None, "its parts can't be listed"
        self.store.complete_multipart_upload(key, upload_id=upload_id, parts=parts)
        meta = self.store.head(key)
        assert meta is not None and meta.size_bytes == PART + 1000, f"it came back as {meta}"
        assert self.store.read_range(key, PART - 1, 2) == b"12", "its content came back wrong"
        assert not self.store.has_upload(key, upload_id=upload_id), "it counts as unfinished after its end"

    def conditional_parts(self) -> None:
        key = self.folder + "f"
        self.store.put_bytes(key, b"newer")
        upload_id, parts = self._in_parts(key)
        listed = {"Parts": [{"PartNumber": number, "ETag": etag} for number, etag in parts]}
        self._refused(
            lambda: self.store.client.complete_multipart_upload(
                Bucket=self.store.bucket, Key=key, UploadId=upload_id, MultipartUpload=listed, IfNoneMatch="*"
            ),
            "the end of an upload where a file is",
        )
        assert self.store.read_prefix(key, 5) == b"newer", "the file that was there is gone"

    def unfinished(self) -> None:
        key = self.folder + "g/1"
        upload_id = self.store.create_multipart_upload(key)
        ids, how = self._listed(key, upload_id)
        if ids and upload_id not in ids:
            # Krater's cleanups know an upload only by the id in the listing.
            self.store.abort_multipart_upload(key, upload_id=ids[0])
            works = "works" if not self.store.has_upload(key, upload_id=upload_id) else "does NOT work"
            how = f"{how}, under another id than its own. Ending it by that id {works}"
        self.store.abort_multipart_upload(key, upload_id=upload_id)
        self.store.abort_multipart_upload(key, upload_id=upload_id)  # one that is gone is no error
        assert not self.store.has_upload(key, upload_id=upload_id), "it is still there after it was aborted"
        if how:
            raise Note(f"{how}. {_RULE_ENDS_THEM}")

    def _listed(self, key: str, upload_id: str) -> tuple[list[str], str]:
        """The ids that the listing has for the upload of `key`, and what was odd about it: "" if it was there at once,
        by its folder, under its own id. The cleanups ask by folder."""

        def ids(prefix: str) -> list[str]:
            return [up.upload_id for up in self.store.list_multipart_uploads(prefix) if up.key == key]

        folder = key.rpartition("/")[0] + "/"
        if found := ids(folder):
            return found, "" if upload_id in found else "it is listed"
        url = self.store.presign_upload_part(key, upload_id=upload_id, part_number=1, content_length=1000)
        self.http.put(url, content=b"1" * 1000).raise_for_status()
        if found := ids(folder):
            return found, "it is listed only once it has a part"
        for prefix, name in ((key, "its whole name"), ("", "no prefix")):
            if found := ids(prefix):
                return found, f"it is listed with {name}, and not by its folder"
        began = time.monotonic()
        while time.monotonic() - began < LISTING_WAIT_SECONDS:
            time.sleep(2)
            if found := ids(folder):
                return found, f"it is listed only after {time.monotonic() - began:.0f} s"
        return [], f"it isn't listed, not even after {LISTING_WAIT_SECONDS} s with a part in it"

    def foreign_upload(self) -> None:
        for upload_id in ("0123456789abcdef0123456789abcdef_0123456789", "AbCdEf.not-one-of-ours"):
            assert not self.store.has_upload(self.folder + "h", upload_id=upload_id), "it took another service's"

    # -- Signed links --------------------------------------------------------------------------------------------------

    def signed_download(self) -> None:
        key = self.folder + "i"
        self.store.put_bytes(key, b"0123456789")
        url = self.store.presign_download(key)
        answer = self.http.get(url)
        assert answer.status_code == 200 and answer.content == b"0123456789", self._said(answer)
        part = self.http.get(url, headers={"Range": "bytes=2-4"})
        assert part.status_code == 206 and part.content == b"234", f"a range of it: {self._said(part)}"

    def signed_upload(self) -> None:
        key = self.folder + "j"
        url = self.store.presign_put(key, content_length=100)
        answer = self.http.put(url, content=b"x" * 100)
        assert answer.status_code == 200, self._said(answer)
        meta = self.store.head(key)
        assert meta is not None and meta.size_bytes == 100, f"it came as {meta}"

    def refused_upload(self, length: int, content: bytes) -> None:
        url = self.store.presign_put(self.folder + "k", content_length=length)
        if self.http.put(url, content=content).status_code < 400:
            raise Note(f"it took {len(content)} bytes on a link for {length}. {_SIZE_NOT_KEPT}")
        assert self.store.head(self.folder + "k") is None, "it refused, and kept the file"

    def refused_part(self) -> None:
        key = self.folder + "l"
        upload_id = self.store.create_multipart_upload(key)
        url = self.store.presign_upload_part(key, upload_id=upload_id, part_number=1, content_length=100)
        answer = self.http.put(url, content=b"x" * 200)
        self.store.abort_multipart_upload(key, upload_id=upload_id)
        if answer.status_code < 400:
            raise Note(f"it took 200 bytes on a link for 100. {_SIZE_NOT_KEPT}")

    @staticmethod
    def _said(answer: httpx.Response) -> str:
        return f"it answered {answer.status_code}: {answer.text[:300]}"

    # -- Who may -------------------------------------------------------------------------------------------------------

    def private(self) -> None:
        assert self.store.refuses_anonymous_reads(self.folder + "m"), "anyone can read the bucket"

    def _ask(self, origin: str, method: str) -> httpx.Response:
        return self.http.options(
            f"{self.place.public_endpoint_url.rstrip('/')}/{self.store.bucket}/{self.folder}n",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": method,
                "Access-Control-Request-Headers": "content-type",
            },
        )

    def cors(self) -> None:
        for method in ("PUT", "GET"):
            answer = self._ask(self.origin, method)
            allowed = answer.headers.get("access-control-allow-origin")
            assert answer.status_code < 400 and allowed in (self.origin, "*"), (
                f"{method} is refused ({answer.status_code}): set the bucket's CORS rules"
            )
        key = self.folder + "o"
        url = self.store.presign_put(key, content_length=1)
        answer = self.http.put(url, content=b"x", headers={"Origin": self.origin})
        shown = answer.headers.get("access-control-expose-headers", "")
        assert "etag" in shown.lower() or shown == "*", "a page can't read the ETag: add ETag to ExposeHeaders"

    def twice(self) -> None:
        key, began = self.folder + "p", time.monotonic()
        for n in range(3):
            self.store.put_bytes(key, str(n).encode())
        assert self.store.read_prefix(key, 1) == b"2", "an older version came back"
        if (took := time.monotonic() - began) > 3:
            raise Note(f"three writes took {took:.0f} s: the service slows down writes to one file")

    def clock(self) -> None:
        key = self.folder + "q"
        self.store.put_bytes(key, b"")
        meta = self.store.head(key)
        assert meta is not None and meta.last_modified is not None, "it doesn't say when a file was written"
        off = abs((datetime.now(UTC) - meta.last_modified).total_seconds())
        if off > 5:
            raise Note(f"they differ by {off:.0f} s. During a move the later of two versions counts: set this clock")


def main(argv: list[str] | None = None, *, say: Say = lambda line: print(line, flush=True)) -> int:
    parser = argparse.ArgumentParser(prog="python -m krater.storage.check_service", description=__doc__.split("\n")[0])
    parser.parse_args(argv)
    settings = get_settings()
    if not settings.compute_s3_endpoint_url:
        say("Which bucket? Set KRATER_COMPUTE_S3_ENDPOINT_URL and the settings that go with it (docs/dev/r2.md).")
        return 1
    place = places.home(settings, places.COMPUTE)
    portal = urlsplit(settings.base_url)
    say(f"Checking bucket {place.bucket} at {place.endpoint_url}")
    store = S3ObjectStore(place.settings(settings), bucket=place.bucket)
    return Check(store, place, f"{portal.scheme}://{portal.netloc}", say).run()


if __name__ == "__main__":
    sys.exit(main())
