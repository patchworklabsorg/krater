"""Copy the compute store to its own S3 service, and prove that the copy is complete (docs/dev/r2.md).

    python -m krater.storage.move status              # where the move stands
    python -m krater.storage.move plan                # what a copy would do, and how long it takes
    python -m krater.storage.move copy                # copy; stop it whenever you like and run it again
    python -m krater.storage.move verify [--content]  # is the copy complete?

From the main storage's bucket `KRATER_COMPUTE_S3_OLD_BUCKET` to the service that `KRATER_COMPUTE_S3_*` name, and with
`--back` the other way. Job images that are in the old bucket stay there.

It keeps no list of its own: what is done is what the two buckets show. A copy carries the ETag of what it is a copy of,
because the two services give a big file different ETags. So it can stop at any moment, also by a crash. The parts of a
big file that are there stay there, and the next run goes on with them.

It never replaces a newer file: Krater writes while this runs. Each write says what it expects to find there
(`If-None-Match`, `If-Match`), and the service refuses it if that has changed. After each copy it looks at the source
again: a file that changed is copied again, and one that was deleted goes from the copy too. It deletes nothing at the
source, ever.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError
from urllib3.exceptions import HTTPError

from krater.config import Settings, get_settings
from krater.storage import places
from krater.storage.errors import StorageError
from krater.storage.live import COPY_OF, S3ObjectStore
from krater.storage.moving import Scope, notes_of, other_is_newer, same, upload_note
from krater.storage.types import ListedObject, ObjectMeta

MIB = 1024 * 1024
#: Files up to this size go in one request. It is the most that Krater's own machines send in one, so those files get
#: the same ETag in both places, and a listing is enough to compare them.
WHOLE_BYTES = 64 * MIB
#: Bigger ones go in parts of this size, or more if they were over `MOST_PARTS`. All but the last must be the same (R2).
PART_BYTES = 16 * MIB
MOST_PARTS = 9_999
CHUNK_BYTES = MIB
DEFAULT_MB_PER_SECOND = 10.0
DEFAULT_WORKERS = 4
#: How often a file that changes while it is copied is begun again, and one that an error stopped.
TRIES = 5
#: How long a link that Krater signed can still be used to write to the store (`runner_api.URL_EXPIRES_SECONDS`), and an
#: hour more for a clock that is off and a process that ended late.
WAIT = timedelta(hours=2)
#: What the worker's checks write and delete every few minutes.
_NOISE = ("write-check", "setup-check", "images/privacy-check")
_SHOWN = 20

Say = Callable[[str], None]


class Stopped(Exception):
    """Someone stopped the run."""


class Changed(Exception):
    """The file isn't what it was when its copy began, here or there. Look again."""


class Damaged(Exception):
    """The file's content isn't what its ETag says."""


# What a file is, compared with its copy.
MISSING, OLD, SAME, NEWER_THERE, DELETED = "missing", "old", "same", "newer there", "deleted"


def compare(source: ObjectMeta | None, target: ObjectMeta | None, *, target_is_written: bool) -> str:
    """`target_is_written`: Krater writes to the target now. In doubt its file is the newer one, as for
    `MovingObjectStore`."""
    if source is None:
        return DELETED
    if target is None:
        return MISSING
    if same(source, target):
        return SAME
    old = other_is_newer(target, source) if target_is_written else not other_is_newer(source, target)
    return OLD if old else NEWER_THERE


class Limit:
    """At most `rate` bytes a second for all threads together. 0: no limit."""

    def __init__(self, rate: float, stop: threading.Event) -> None:
        self._rate, self._stop = rate, stop
        self._free_at = 0.0
        self._lock = threading.Lock()

    def take(self, size: int) -> None:
        if self._stop.is_set():
            raise Stopped
        if self._rate <= 0:
            return
        with self._lock:
            begin = max(self._free_at, time.monotonic())
            self._free_at = begin + size / self._rate
        while (left := begin - time.monotonic()) > 0:
            if self._stop.wait(min(left, 0.5)):
                raise Stopped


@dataclass
class Totals:
    files: Counter = field(default_factory=Counter)
    bytes: Counter = field(default_factory=Counter)
    names: dict[str, list[str]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, what: str, key: str, size: int) -> None:
        with self.lock:
            self.files[what] += 1
            self.bytes[what] += size
            self.names.setdefault(what, []).append(key)

    def show(self, what: str) -> str:
        return f"{self.files[what]:,} files, {self.bytes[what] / 1e9:,.2f} GB"


@dataclass
class Copier:
    """Copies from `source` to `target` what is in `scope`."""

    source: S3ObjectStore
    target: S3ObjectStore
    scope: Scope
    #: Whether Krater writes to the target now, else to the source.
    target_is_written: bool = False
    rate: float = DEFAULT_MB_PER_SECOND * 1e6
    workers: int = DEFAULT_WORKERS
    say: Say = print
    stop: threading.Event = field(default_factory=threading.Event)
    #: Between tries after an error, times the number of the try.
    patience: float = 2.0

    def __post_init__(self) -> None:
        self.limit = Limit(self.rate, self.stop)
        self.copied_bytes = 0
        self._lock = threading.Lock()

    def _compare(self, source: ObjectMeta | None, target: ObjectMeta | None) -> str:
        return compare(source, target, target_is_written=self.target_is_written)

    # -- Looking -------------------------------------------------------------------------------------------------------

    def listed(self) -> tuple[dict[str, ListedObject], dict[str, ListedObject]]:
        for store in (self.source, self.target):
            store.require_bucket()
        with ThreadPoolExecutor(2) as pool:
            found = pool.map(lambda store: self.scope.list(store), (self.source, self.target))
            source, target = ({i.key: i for i in items if not i.key.startswith(_NOISE)} for items in found)
        return source, target

    def look(self) -> Totals:
        """Every file on either side, by what it is (`compare`). Changes nothing."""
        source, target = self.listed()
        totals = Totals()

        def one(key: str) -> None:
            if self.stop.is_set():
                raise Stopped
            here, there = source.get(key), target.get(key)
            if here is not None and there is None:
                totals.add(MISSING, key, here.size_bytes)
            elif here is not None and _same_listed(here, there):
                totals.add(SAME, key, here.size_bytes)
            else:
                mine, theirs = self.source.head(key), self.target.head(key)
                what = self._compare(mine, theirs)
                if what == DELETED and (theirs is None or not theirs.copy_of):
                    if theirs is not None:  # Krater wrote it there
                        totals.add(NEWER_THERE, key, theirs.size_bytes)
                    return
                totals.add(what, key, (theirs if what in (DELETED, NEWER_THERE) else mine).size_bytes)

        self._each(one, sorted(source.keys() | target.keys()))
        return totals

    def _each(self, act: Callable[[str], None], keys: Iterable[str]) -> None:
        with ThreadPoolExecutor(self.workers) as pool:
            for _ in pool.map(act, keys):
                pass

    # -- Copying -------------------------------------------------------------------------------------------------------

    def run(self, again: Iterable[str] = ()) -> Totals:
        """Copy what isn't there. `again`: these keys too, whatever is there. `failed` and `changing` are what is left
        to a next run."""
        source, target = self.listed()
        again = set(again)
        todo = [key for key, item in source.items() if key in again or not _same_listed(item, target.get(key))]
        totals, began, said = Totals(), time.monotonic(), [time.monotonic()]
        self.say(f"{len(source):,} files in the store, {len(todo):,} to look at.")

        def one(key: str) -> None:
            size = source[key].size_bytes
            try:
                what = self.copy(key, again=key in again)
            except Stopped:
                what = "stopped"
            except Exception as exc:  # one file must not end the run
                self.say(f"FAILED {key}: {exc}")
                what = "failed"
            totals.add(what, key, size)
            with self._lock:
                if time.monotonic() - said[0] < 30:
                    return
                said[0] = time.monotonic()
                done, speed = sum(totals.files.values()), self.copied_bytes / 1e6 / (time.monotonic() - began)
            self.say(f"{done:,} of {len(todo):,} files, {self.copied_bytes / 1e9:,.2f} GB copied, {speed:.1f} MB/s")

        self._each(one, sorted(todo))
        return totals

    def copy(self, key: str, *, again: bool = False) -> str:
        """Make the target's `key` what the source's is. Returns what became of it."""
        made: str | None = None  # the ETag that the last copy here is a copy of
        errors = 0
        for _ in range(TRIES + 1):
            if self.stop.is_set():
                raise Stopped
            mine, theirs = self.source.head(key), self.target.head(key)
            what = self._compare(mine, theirs)
            if what == DELETED:
                if made is not None and theirs is not None and theirs.copy_of == made:
                    self.target.delete(key)  # it was deleted while this copied it
                return DELETED
            if made is not None and what == SAME:
                return "copied"
            if what == NEWER_THERE or (what == SAME and not again):
                return what
            try:
                self._transfer(key, mine, theirs)
                made, again = mine.etag, False
            except Changed:
                continue
            except (BotoCoreError, ClientError, HTTPError) as exc:
                errors += 1
                if errors >= TRIES or (isinstance(exc, ClientError) and _status(exc) in (400, 401, 403)):
                    raise
                if self.stop.wait(self.patience * errors):
                    raise Stopped from None
        return "changing"

    def _transfer(self, key: str, mine: ObjectMeta, theirs: ObjectMeta | None) -> None:
        if mine.etag is None:
            raise Damaged("the storage gives no ETag for it")
        # What must still be there when the copy lands.
        expected = {"IfNoneMatch": "*"} if theirs is None else {"IfMatch": f'"{theirs.etag}"'}
        about = self._about(key, mine.etag)
        if mine.size_bytes <= WHOLE_BYTES:
            content = self._read(key, mine, 0, mine.size_bytes)
            if _is_md5(mine.etag) and hashlib.md5(content, usedforsecurity=False).hexdigest() != mine.etag:
                raise Damaged("its content isn't what its ETag says: it is damaged in the store, or on the way")
            with _refusals():
                self.target.client.put_object(
                    Bucket=self.target.bucket, Key=key, Body=content, ContentMD5=_md5(content), **about, **expected
                )
            return
        self._in_parts(key, mine, about, expected)

    def _about(self, key: str, etag: str) -> dict[str, Any]:
        with _refusals():
            head = self.source.client.head_object(Bucket=self.source.bucket, Key=key, IfMatch=f'"{etag}"')
        kept = ("ContentType", "ContentEncoding", "ContentDisposition", "ContentLanguage", "CacheControl")
        about = {name: head[name] for name in kept if head.get(name)}
        return {**about, "Metadata": {**head.get("Metadata", {}), COPY_OF: etag}}

    def _read(self, key: str, mine: ObjectMeta, start: int, size: int) -> bytes:
        if size == 0:
            return b""
        with _refusals():
            answer = self.source.client.get_object(
                Bucket=self.source.bucket,
                Key=key,
                Range=f"bytes={start}-{start + size - 1}",
                IfMatch=f'"{mine.etag}"',
            )
        content = bytearray()
        with answer["Body"] as body:
            while len(content) < size:
                self.limit.take(min(CHUNK_BYTES, size - len(content)))
                chunk = body.read(CHUNK_BYTES)
                if not chunk:
                    raise Damaged(f"it ended after {start + len(content):,} of {mine.size_bytes:,} bytes")
                content += chunk
        with self._lock:
            self.copied_bytes += size
        return bytes(content)

    def _in_parts(self, key: str, mine: ObjectMeta, about: dict[str, Any], expected: dict[str, str]) -> None:
        client, here = self.target.client, {"Bucket": self.target.bucket, "Key": key}
        part_bytes = max(PART_BYTES, -(-mine.size_bytes // MOST_PARTS // MIB) * MIB)
        upload_id, done = self._begun(key, mine, part_bytes)
        if upload_id is None:
            upload_id = client.create_multipart_upload(**here, **about)["UploadId"]
            note = {"upload_id": upload_id, "source_etag": mine.etag, "part_bytes": part_bytes}
            self.target.put_bytes(upload_note(key, upload_id), json.dumps(note).encode(), content_type="text/plain")
        parts = []
        try:
            for number, start in enumerate(range(0, mine.size_bytes, part_bytes), start=1):
                size = min(part_bytes, mine.size_bytes - start)
                if done.get(number, (0, ""))[0] == size:
                    parts.append({"PartNumber": number, "ETag": done[number][1]})
                    continue
                content = self._read(key, mine, start, size)
                with _refusals():
                    answer = client.upload_part(
                        **here, UploadId=upload_id, PartNumber=number, Body=content, ContentMD5=_md5(content)
                    )
                parts.append({"PartNumber": number, "ETag": answer["ETag"]})
            now = self.source.head(key)
            if now is None or now.etag != mine.etag:
                raise Changed
            with _refusals():
                client.complete_multipart_upload(
                    **here, UploadId=upload_id, MultipartUpload={"Parts": parts}, **expected
                )
        except Changed:
            self._give_up(key, upload_id)
            raise
        self.target.delete(upload_note(key, upload_id))

    def _begun(self, key: str, mine: ObjectMeta, part_bytes: int) -> tuple[str | None, dict[int, tuple[int, str]]]:
        """The upload of this very version that an earlier run began, and its parts (number -> size and ETag). An upload
        of another version is ended."""
        for item in self.target.list_prefix(notes_of(key)):
            note = json.loads(self.target.read_prefix(item.key, 1 << 16) or b"{}")
            upload_id = note.get("upload_id", "")
            fits = (note.get("source_etag"), note.get("part_bytes")) == (mine.etag, part_bytes)
            if not fits or not self.target.has_upload(key, upload_id=upload_id):
                self._give_up(key, upload_id)
                continue
            pages = self.target.client.get_paginator("list_parts").paginate(
                Bucket=self.target.bucket, Key=key, UploadId=upload_id
            )
            return upload_id, {p["PartNumber"]: (p["Size"], p["ETag"]) for page in pages for p in page.get("Parts", [])}
        return None, {}

    def _give_up(self, key: str, upload_id: str) -> None:
        if upload_id and self.target.has_upload(key, upload_id=upload_id):
            self.target.abort_multipart_upload(key, upload_id=upload_id)
        self.target.delete(upload_note(key, upload_id))

    def remove_deleted(self, keys: Iterable[str]) -> int:
        """Delete from the target the copies of `keys`, after another look that each is gone at the source."""
        gone = 0
        for key in keys:
            theirs = self.target.head(key)
            if self.source.head(key) is None and theirs is not None and theirs.copy_of:
                self.target.delete(key)
                gone += 1
        return gone

    # -- Checking the content ------------------------------------------------------------------------------------------

    def content(self, keys: Iterable[str], *, after: str = "") -> Totals:
        """Read each file on both sides and compare."""
        totals, said = Totals(), [time.monotonic()]

        def one(key: str) -> None:
            mine = self.source.head(key)
            if mine is None:
                return
            here, there = self._sums(self.source, key), self._sums(self.target, key)
            if here is not None and _is_md5(mine.etag or "") and here[1] != mine.etag:
                totals.add("damaged at the source", key, mine.size_bytes)
            elif here == there:
                totals.add(SAME, key, mine.size_bytes)
            elif self._compare(self.source.head(key), self.target.head(key)) == SAME:  # else it changed meanwhile
                totals.add("different", key, mine.size_bytes)
            else:
                totals.add("changing", key, mine.size_bytes)
            with self._lock:
                if time.monotonic() - said[0] < 30:
                    return
                said[0] = time.monotonic()
            self.say(f"{sum(totals.files.values()):,} files read. To go on from here later: --after {key!r}")

        self._each(one, [key for key in sorted(keys) if key > after])
        return totals

    def _sums(self, store: S3ObjectStore, key: str) -> tuple[str, str, int] | None:
        strong, md5, size = hashlib.sha256(), hashlib.md5(usedforsecurity=False), 0
        if store.head(key) is None:
            return None
        for chunk in store.iter_bytes(key):
            self.limit.take(len(chunk))
            strong.update(chunk)
            md5.update(chunk)
            size += len(chunk)
        return strong.hexdigest(), md5.hexdigest(), size


def _same_listed(here: ListedObject, there: ListedObject | None) -> bool:
    return there is not None and here.etag == there.etag is not None and here.size_bytes == there.size_bytes


def _is_md5(etag: str) -> bool:
    """A file that went up in one request has the MD5 of its content for an ETag."""
    return len(etag) == 32 and "-" not in etag


def _md5(content: bytes) -> str:
    return base64.b64encode(hashlib.md5(content, usedforsecurity=False).digest()).decode()


def _status(exc: ClientError) -> int:
    return exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0)


class _refusals:
    """Turns "it isn't what you expected" into `Changed`: a condition that failed, a file or an upload that is gone, and
    a write that lost against another one."""

    def __enter__(self) -> None: ...

    def __exit__(self, kind: object, exc: BaseException | None, trace: object) -> None:
        if isinstance(exc, ClientError) and _status(exc) in (404, 409, 412, 416):
            raise Changed from exc


# -- The commands ------------------------------------------------------------------------------------------------------


def _copier(settings: Settings, args: argparse.Namespace, stop: threading.Event, say: Say) -> Copier:
    move = places.move(settings)
    old, new = (S3ObjectStore(side.settings(settings), bucket=side.bucket) for side in (move.old, move.new))
    source, target = (new, old) if args.back else (old, new)
    rate, workers = getattr(args, "mb_per_second", DEFAULT_MB_PER_SECOND), getattr(args, "workers", DEFAULT_WORKERS)
    written = move.uses_new != args.back
    return Copier(source, target, Scope(without=(places.IMAGES_PREFIX,)), written, rate * 1e6, workers, say, stop)


def _names(totals: Totals, what: str, say: Say) -> None:
    for key in sorted(totals.names.get(what, []))[:_SHOWN]:
        say(f"    {key}")
    if totals.files[what] > _SHOWN:
        say(f"    and {totals.files[what] - _SHOWN:,} more")


def plan(copier: Copier, say: Say) -> int:
    found = copier.look()
    size = found.bytes[MISSING] + found.bytes[OLD]
    say(f"To copy, not there yet:            {found.show(MISSING)}")
    say(f"To copy, an older version is there: {found.show(OLD)}")
    say(f"There already:                     {found.show(SAME)}")
    say(f"Newer there, stays as it is:       {found.show(NEWER_THERE)}")
    say(f"Deleted here, still there:         {found.show(DELETED)}")
    if copier.rate > 0:
        say(f"At {copier.rate / 1e6:g} MB/s the copy takes at least {timedelta(seconds=int(size / copier.rate))}.")
    say("Nothing was changed.")
    return 0


def run_copy(copier: Copier, args: argparse.Namespace, say: Say) -> int:
    done = copier.run(again=args.again)
    for what in ("copied", SAME, NEWER_THERE, DELETED, "changing", "failed", "stopped"):
        if done.files[what]:
            say(f"{what}: {done.show(what)}")
    if done.files["stopped"]:
        say("Stopped. Run it again to go on.")
        return 3
    if args.remove_deleted is not None:
        gone = copier.look().names.get(DELETED, [])
        if len(gone) > args.remove_deleted:
            say(f"{len(gone):,} copies are of deleted files, more than {args.remove_deleted:,}: none removed.")
            return 1
        say(f"Removed the copies of {copier.remove_deleted(gone):,} files that were deleted.")
    left = done.files["failed"] + done.files["changing"]
    say("Done. Check it with `verify`." if not left else f"{left:,} files are left. Run it again.")
    return 1 if left else 0


def verify(copier: Copier, args: argparse.Namespace, say: Say) -> int:
    found = copier.look()
    problems = []
    for what, words in (
        (MISSING, "not copied"),
        (OLD, "copied, but changed since"),
        (DELETED, "deleted, but the copy is still there"),
    ):
        if found.files[what]:
            problems.append(f"{found.show(what)} {words}")
            say(f"{found.show(what)}: {words}")
            _names(found, what, say)
    say(f"{found.show(SAME)}: the same on both sides")
    writes_to_source = not copier.target_is_written
    if found.files[NEWER_THERE]:
        say(f"{found.show(NEWER_THERE)}: newer in the copy")
        if writes_to_source:
            # Krater writes to the source now, so nobody should have.
            problems.append("files are newer where Krater doesn't write yet")
            _names(found, NEWER_THERE, say)
    if args.content:
        read = copier.content(found.names.get(SAME, []), after=args.after)
        say(f"{read.show(SAME)}: read on both sides, and equal")
        for what in ("different", "damaged at the source"):
            if read.files[what]:
                problems.append(f"{read.show(what)} {what}")
                say(f"{read.show(what)}: {what}. To copy one again: copy --again KEY")
                _names(read, what, say)
    uploads = copier.scope.uploads(copier.source)
    if uploads:
        say(f"{len(uploads):,} uploads that began on the source aren't finished")
    if problems:
        say("NOT complete: " + "; ".join(problems) + ".")
        return 1
    say("Complete: every file is there.")
    if writes_to_source:
        say("Krater still writes to the source, so more files will come. Switch, then copy and verify again.")
        return 0
    say(
        f"The move can be finished once every process of Krater has written to this side for {WAIT}"
        + (", and those uploads have ended." if uploads else ".")
    )
    return 2 if uploads else 0


def status(copier: Copier, settings: Settings, say: Say) -> int:
    move = places.move(settings)
    say(f"Krater writes to the {'new' if move.uses_new else 'old'} service.")
    source, target = copier.listed()
    for name, side, store, items in (
        ("old", move.old, copier.source, source),
        ("new", move.new, copier.target, target),
    ):
        newest = max((i.last_modified for i in items.values() if i.last_modified), default=None)
        size = sum(i.size_bytes for i in items.values())
        say(f"{name}: bucket {side.bucket} at {side.endpoint_url}")
        say(f"     {len(items):,} files, {size / 1e9:,.2f} GB, {len(copier.scope.uploads(store)):,} unfinished uploads")
        if newest is not None:
            say(f"     newest file: {newest.astimezone(UTC):%Y-%m-%d %H:%M} UTC, it is {datetime.now(UTC):%H:%M} now")
    say(f"In the old one only: {len(source.keys() - target.keys()):,} files. `verify` looks closer.")
    return 0


def main(argv: list[str] | None = None, *, say: Say = lambda line: print(line, flush=True)) -> int:
    parser = argparse.ArgumentParser(prog="python -m krater.storage.move", description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="where the move stands").set_defaults(back=False)
    for name, text in (
        ("plan", "what a copy would do; changes nothing"),
        ("copy", "copy what is missing or changed; safe to stop and run again"),
        ("verify", "whether the copy is complete; changes nothing"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--back", action="store_true", help="from the new service to the old one")
        command.add_argument(
            "--mb-per-second",
            type=float,
            default=DEFAULT_MB_PER_SECOND,
            help=f"how fast it reads, for all files together; 0: no limit (default {DEFAULT_MB_PER_SECOND:g})",
        )
        command.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="files at once")
        if name == "copy":
            command.add_argument("--again", action="append", default=[], metavar="KEY", help="copy this file anew")
            command.add_argument(
                "--remove-deleted",
                type=int,
                metavar="MOST",
                help="then remove copies whose file was deleted at the source, if there are at most this many",
            )
        if name == "verify":
            command.add_argument("--content", action="store_true", help="read every file on both sides (slow)")
            command.add_argument("--after", default="", metavar="KEY", help="with --content: go on after this file")
    args = parser.parse_args(argv)
    settings = get_settings()
    if places.move(settings) is None:
        say("No move is set up: KRATER_COMPUTE_S3_MOVE is blank, or KRATER_S3_MODE isn't live (docs/dev/r2.md).")
        return 1
    stop = threading.Event()
    if threading.current_thread() is threading.main_thread():
        for each in (signal.SIGINT, signal.SIGTERM):
            signal.signal(each, lambda *_: stop.set())
    copier = _copier(settings, args, stop, say)
    try:
        if args.command == "status":
            return status(copier, settings, say)
        if args.command == "plan":
            return plan(copier, say)
        if args.command == "copy":
            return run_copy(copier, args, say)
        return verify(copier, args, say)
    except Stopped:
        say("Stopped.")
        return 3
    except (StorageError, BotoCoreError, ClientError) as exc:
        say(f"The storage didn't answer as it should: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
