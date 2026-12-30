"""Fetches the models that jobs name from Hugging Face (docs/compute/models.md): the worker's `model_fetch` task.

A model comes file by file, straight from the download into the storage, so the worker's disk holds none of it. A large
file is stored in parts (`model_parts`), and a download that ended goes on after the last one. On its way each file is
checked against the sum that Hugging Face publishes, and each piece of it (`model_layout`) gets a sum of its own, which
the machines check. Krater never loads a model.

One model at a time. A run ends after `SLICE`, between two files, so that other work on the queue gets its turn. It
also ends when Hugging Face sends next to nothing (`STALL_SECONDS`), and when nobody waits for the model any more:
neither a job that names it, nor a team that asked for it ahead of time (`krater.services.model_requests`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from itertools import islice
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from krater.compute import image_room, model_layout, model_parts
from krater.compute.image_room import GB, NoRoom
from krater.config import Settings
from krater.hub import Hub, HubError, NeedsLicense, NoSuchModel
from krater.models import ComputeJob, ComputeJobState, ModelRequest, StoredModel, StoredModelPart
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.stored_model import MODEL_FAILED, MODEL_PENDING, MODEL_READY, MODEL_REMOVED
from krater.storage import ObjectStore, StorageError, places

logger = logging.getLogger(__name__)

RETRY_AFTER = (timedelta(minutes=1), timedelta(minutes=5), timedelta(minutes=20), timedelta(hours=1))
NO_ROOM_RETRY = timedelta(minutes=10)
SLICE = timedelta(minutes=8)
#: How often a download that broke off goes on where it was, with next to nothing in between.
RESUMES = 5
#: What a connection must bring for its break not to count toward `RESUMES`. With any byte counting, a download that got
#: a few on each try went on for hours, with no error for anyone to see.
WORTH_RESUMING = 1024 * 1024
#: A download that brings less than `STALL_BYTES` in this time, while Krater waits for it, has failed: a few bytes now
#: and then keep a connection from timing out.
STALL_SECONDS = 300.0
STALL_BYTES = 16 * 1024 * 1024
#: How many blocks of a file come at once, and their size. The worker holds one more than that in memory, and the
#: part that it stores.
STREAMS = 4
BLOCK = 32 * 1024 * 1024
#: What a whole block is passed on in.
CHUNK = 1024 * 1024
#: How often the job's page learns how far it is, and the download whether a job still waits for it.
PROGRESS_SECONDS = 3.0
#: A job's machines start when the rest of its model should come within this time. They cost budget meanwhile.
START_AHEAD = timedelta(minutes=15)
#: What has moved so lately is still coming.
MOVES = timedelta(minutes=2)
#: The speed is measured over the last `PACE_SECONDS`, and isn't known before `PACE_FROM`.
PACE_SECONDS, PACE_FROM = 300.0, 60.0
#: How long a team's wish for a model counts, when no job names it.
ASKED_FOR = timedelta(days=3)
#: How often the worker's log does.
LOG_SECONDS = 60.0


#: Whether a download that was cut off may have left an unfinished upload: one of a worker before this one, or one that
#: the storage was too broken to end. Listing them can take minutes, so it isn't done for each run.
_leftovers = {"possible": True}


class Stopped(Exception):
    """The worker is stopping."""


class Unneeded(Exception):
    """Nobody waits for the model any more."""


class Damaged(Exception):
    """What came isn't what Hugging Face says the file is."""


def limit_bytes(settings: Settings) -> int:
    """What all fetched models together may take of the storage. 0: Krater fetches none."""
    capacity = places.written(settings, places.COMPUTE).capacity_gb
    return capacity * GB * settings.compute_model_store_percent // 100


class _Sums:
    """The sums of a file, from its bytes in order. Afterwards `pieces` are its pieces with theirs."""

    def __init__(self, model: StoredModel, file: dict[str, Any]):
        self.file, self.source = file, model.source
        self.at = 0
        self.whole = hashlib.sha256()
        self.pieces: list[dict[str, Any]] = []
        self._cut = [model_layout.Piece(file["name"], file["name"], 0, file["size"])]
        self._first: bytearray | None = (
            bytearray() if file["name"].endswith(".safetensors") else None
        )  # with its header
        self._now, self._sum, self._summed = 0, hashlib.sha256(), 0

    def update(self, data: bytes) -> None:
        self.at += len(data)
        self.whole.update(data)
        if self._first is None:
            self._note(data)
            return
        self._first += data
        if len(self._first) < 8:
            return
        length = model_layout.header_length(bytes(self._first[:8]))
        if len(self._first) >= 8 + length:
            self._cut = model_layout.cut(self.file["name"], bytes(self._first[8 : 8 + length]), self.file["size"])
            first, self._first = bytes(self._first), None
            self._note(first)

    def _note(self, data: bytes) -> None:
        """Count `data`, the file's next bytes, toward the sums of its pieces."""
        view = memoryview(data)
        while view and self._now < len(self._cut):
            piece = self._cut[self._now]
            if self._summed < piece.start:  # the file's own header
                skipped = min(len(view), piece.start - self._summed)
                self._summed, view = self._summed + skipped, view[skipped:]
                continue
            part = view[: piece.end - self._summed]
            self._sum.update(part)
            self._summed, view = self._summed + len(part), view[len(part) :]
            if self._summed == piece.end:
                self._end_piece(piece)

    def _end_piece(self, piece: model_layout.Piece) -> None:
        self.pieces.append(model_layout.as_done(piece, sha256=self._sum.hexdigest(), source=self.source))
        self._now, self._sum = self._now + 1, hashlib.sha256()

    def check(self) -> None:
        """Once all of it came."""
        if self._first is not None:
            raise model_layout.Unusable("One of its .safetensors files is cut off.")
        while self._now < len(self._cut) and self._cut[self._now].start == self._cut[self._now].end == self._summed:
            self._end_piece(self._cut[self._now])  # an empty file
        said = self.file.get("sha256")
        if self.at != self.file["size"] or (said and self.whole.hexdigest() != said) or self._now < len(self._cut):
            raise Damaged(f"{self.file['name']} isn't what Hugging Face says it is.")


class _Download:
    """One file on its way from the byte `start` on, to read in order (`ObjectStore.put_stream`). `sums` hear of what
    is read."""

    def __init__(
        self,
        hub: Hub,
        model: StoredModel,
        file: dict[str, Any],
        *,
        rate: int,
        should_stop: Callable[[], bool],
        came: Callable[[int], None],
        sleep: Callable[[float], None] = time.sleep,
        start: int = 0,
        sums: _Sums | None = None,
    ):
        self.hub, self.model, self.file, self.rate = hub, model, file, rate
        self.should_stop, self.came, self.sleep = should_stop, came, sleep
        self.start, self.sums = start, sums
        self.arrived = 0  # bytes that came from Hugging Face, also those of blocks that aren't whole yet
        self._arriving = threading.Lock()
        self._pending = bytearray()
        self.chunks = self._chunks()

    def _block(self, start: int, end: int, over: threading.Event) -> bytearray:
        """These bytes of the file. A download that breaks off goes on where it was. In a thread of its own."""
        at, broken, got = start, 0, bytearray()
        while at < end:
            before = at
            try:
                # Asked for in parts only when there are several: a file that is longer than it should be must show.
                until = end if end < self.file["size"] else None
                with self.hub.read(self.model.repo, self.model.revision, self.file["name"], at, until) as chunks:
                    for chunk in chunks:
                        if over.is_set():
                            raise Stopped
                        at += len(chunk)
                        if at > end:
                            raise Damaged("It is longer than Hugging Face says.")
                        got += chunk
                        with self._arriving:
                            self.arrived += len(chunk)
                if at < end:
                    raise HubError("The download from Hugging Face ended early.")
            except HubError as exc:
                logger.info(
                    "krater.model_fetch: %s, a connection ended after %.1f MB (%s)",
                    self.model.id,
                    (at - before) / 1e6,
                    exc,
                )
                broken = 0 if at - before >= WORTH_RESUMING else broken + 1
                if broken >= RESUMES:
                    raise
                self.sleep(1.0 + broken)
        return got

    def _chunks(self) -> Iterator[bytes]:
        """The file in order. `STREAMS` blocks come at once, also while the storage takes what is there."""
        size = self.file["size"]
        blocks = iter([(at, min(at + BLOCK, size)) for at in range(self.start, size, BLOCK)])
        began, paced, over = time.monotonic(), 0, threading.Event()
        pool = ThreadPoolExecutor(STREAMS, thread_name_prefix="model-fetch")
        try:
            coming = deque(pool.submit(self._block, *block, over) for block in islice(blocks, STREAMS))
            while coming:
                since, had = time.monotonic(), self.arrived
                while not wait([coming[0]], timeout=1.0).done:
                    if self.should_stop():
                        raise Stopped
                    self.came(self.arrived)
                    if time.monotonic() - since >= STALL_SECONDS:
                        if self.arrived - had < STALL_BYTES:
                            raise HubError("The download from Hugging Face stalled.")
                        since, had = time.monotonic(), self.arrived
                block = memoryview(coming.popleft().result())
                coming.extend(pool.submit(self._block, *block, over) for block in islice(blocks, 1))
                for at in range(0, len(block), CHUNK):
                    chunk = bytes(block[at : at + CHUNK])
                    if self.should_stop():
                        raise Stopped
                    self.came(self.arrived)
                    yield chunk
                    paced += len(chunk)
                    ahead = paced / self.rate - (time.monotonic() - began)
                    if ahead > 0:
                        self.sleep(min(ahead, 5.0))
        finally:
            over.set()
            pool.shutdown(wait=False, cancel_futures=True)

    def close(self) -> None:
        """Ends what is still coming, when the storage didn't take all of it."""
        self.chunks.close()

    def read(self, n: int | None = -1, /) -> bytes:
        while n is None or n < 0 or len(self._pending) < n:
            chunk = next(self.chunks, None)
            if chunk is None:
                break
            if self.sums is not None:
                self.sums.update(chunk)
            self._pending += chunk
        size = len(self._pending) if n is None or n < 0 else n
        out = bytes(self._pending[:size])
        del self._pending[:size]
        return out


class _Pace:
    """How fast a model comes."""

    def __init__(self, stored: int) -> None:
        self._seen = deque([(time.monotonic(), stored)])

    def left(self, stored: int, total: int) -> timedelta | None:
        """How long the rest takes. `None`: can't tell."""
        now = time.monotonic()
        self._seen.append((now, stored))
        while len(self._seen) > 2 and now - self._seen[1][0] >= PACE_SECONDS:
            self._seen.popleft()
        since, had = self._seen[0]
        if now - since < PACE_FROM or stored <= had:
            return None
        return timedelta(seconds=(total - stored) * (now - since) / (stored - had))


def comes_soon(model: StoredModel, now: datetime) -> bool:
    """Whether machines may start now: what they need first is stored, and the rest is on its way and nearly there."""
    return (
        model.arriving
        and model.error is None
        and model.expected_at is not None
        and model.expected_at - now <= START_AHEAD
        and model.progress_at is not None
        and now - model.progress_at <= MOVES
    )


def all_came(session: Session, model: StoredModel) -> bool:
    """Every byte of it is stored: machines can get all of it, whether or not Krater has read it again."""
    return model.ready or (model.arriving and _stored_bytes(session, model) >= model.total_bytes)


def is_asked(now: datetime) -> sa.ColumnElement[bool]:
    """Of a `ModelRequest`: it still counts."""
    return sa.and_(ModelRequest.cancelled_at.is_(None), ModelRequest.requested_at >= now - ASKED_FOR)


def _asked(session: Session, model_id, now: datetime) -> bool:
    wishes = sa.select(ModelRequest.id).where(ModelRequest.model_id == model_id, is_asked(now))
    return session.scalar(wishes.limit(1)) is not None


def _needed(session: Session, model_id) -> bool:
    """By a job. A wish alone keeps no stored model from making room for another."""
    jobs = sa.select(ComputeJob.id).where(ComputeJob.model_id == model_id, ComputeJob.state.not_in(FINISHED_JOB_STATES))
    return session.scalar(jobs.limit(1)) is not None


def _reason(exc: Exception) -> str:
    """For the worker's log. A storage error or a damaged file names the model's files, so of those only the types."""
    if isinstance(exc, HubError):
        return str(exc)
    return type(exc).__name__ + (f" from {type(exc.__cause__).__name__}" if exc.__cause__ else "")


def _stored_bytes(session: Session, model: StoredModel) -> int:
    """What the storage has of it: its whole files, and the parts of the others."""
    total = 0
    for file in model.files:
        if file["name"] in model.done:
            total += file["size"]
        elif size := file.get("part_bytes"):
            parts = model_parts.stored(session, model, model_layout.file_id(model.source, file))
            total += min(parts * size, file["size"])
    return total


def remove(session: Session, store: ObjectStore, model: StoredModel) -> None:
    """Delete its files. The row stays: jobs that ran with it name it. Commits first, so nobody starts with it."""
    model.state, model.done, model.fetched_bytes, model.finished_at = MODEL_REMOVED, {}, 0, None
    model.block_sums, model.expected_at = False, None
    model.files = [{key: value for key, value in file.items() if key != "part_bytes"} for file in model.files]
    session.execute(sa.delete(StoredModelPart).where(StoredModelPart.model_id == model.id))
    session.commit()
    for item in store.list_prefix(model.prefix):
        store.delete(item.key)


def _require_room(session: Session, settings: Settings, model: StoredModel, now: datetime) -> None:
    """Raises `NoRoom`. Listing the whole storage takes long when its disk is slow (up to 18 minutes before each run, in
    production), so the hourly count is asked first. Checkpoints that came since aren't in it: the reserve for them
    (`compute_image_reserve_percent`) is much more than an hour brings."""
    room, more = image_room.compute_room(settings), model.total_bytes - model.fetched_bytes
    if (count := image_room.last_count(session, settings, now=now)) is not None:
        size, at = count
        since = sa.select(sa.func.sum(StoredModel.fetched_bytes)).where(StoredModel.progress_at >= at)
        try:
            image_room.require(session, room, more, lock=False, used=size + int(session.scalar(since) or 0))
            return
        except NoRoom:
            pass  # what was deleted since is still in the count
    began = time.monotonic()
    image_room.require(session, room, more, lock=False)
    logger.info("krater.model_fetch: %s, listing the storage took %.0f s", model.id, time.monotonic() - began)


def make_room(session: Session, store: ObjectStore, settings: Settings, model: StoredModel, now: datetime) -> None:
    """Remove the models that no job used for longest until this one fits. Raises `NoRoom`."""
    limit = limit_bytes(settings)
    others = list(
        session.scalars(
            sa.select(StoredModel)
            .where(StoredModel.repo.is_not(None), StoredModel.id != model.id, StoredModel.fetched_bytes > 0)
            .order_by(StoredModel.used_at)
        )
    )
    used = sum(each.fetched_bytes for each in others)
    for each in others:
        if used + model.total_bytes <= limit:
            break
        if not _needed(session, each.id):
            used -= each.fetched_bytes
            logger.info("krater.model_fetch: %s makes room", each.id)
            remove(session, store, each)
    if used + model.total_bytes > limit:
        raise NoRoom(
            f"it needs {model.total_bytes / 1e9:.1f} GB, and waiting and running jobs use the models that are stored"
        )
    _require_room(session, settings, model, now)
    session.commit()


def _next(session: Session, now: datetime) -> StoredModel | None:
    needed = sa.exists().where(ComputeJob.model_id == StoredModel.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))
    asked = sa.exists().where(ModelRequest.model_id == StoredModel.id, is_asked(now))
    return session.scalars(
        sa.select(StoredModel)
        .where(
            StoredModel.state == MODEL_PENDING,
            StoredModel.repo.is_not(None),
            sa.or_(needed, asked),
            sa.or_(StoredModel.next_try_at.is_(None), StoredModel.next_try_at <= now),
        )
        .order_by(needed.desc(), StoredModel.created_at)
        .limit(1)
    ).first()


def run_next(
    session: Session,
    store: ObjectStore,
    hub: Hub,
    settings: Settings,
    *,
    clock: Callable[[], datetime],
    should_stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
) -> StoredModel | None:
    """Go on with the oldest model that a job waits for, else with one that a team asked for. Commits.
    Runs one at a time (the task's lock)."""
    model = _next(session, clock())
    if model is None:
        return None
    try:
        if _leftovers["possible"]:
            for upload in store.list_multipart_uploads("models/"):
                store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)
            _leftovers["possible"] = False
        if not _fetch(session, store, hub, settings, model, clock, should_stop, sleep):
            return model  # it goes on in the next run
    except Stopped:
        session.rollback()
        return None
    except Unneeded:
        session.rollback()
        model.fetched_bytes, model.expected_at = _stored_bytes(session, model), None
        session.commit()
        logger.info("krater.model_fetch: %s stopped, nobody waits for it any more", model.id)
        return model  # it stays pending: the next one who names it goes on with the files that are stored
    except NoRoom as exc:
        session.rollback()
        model.error, model.next_try_at = f"Krater's storage for models is full: {exc}.", clock() + NO_ROOM_RETRY
        model.expected_at = None
        session.commit()
        return model
    except (model_layout.Unusable, NoSuchModel, NeedsLicense) as exc:
        session.rollback()
        _fail(session, model, clock(), str(exc) if isinstance(exc, model_layout.Unusable) else GONE)
        return model
    except Exception as exc:
        session.rollback()
        _leftovers["possible"] = _leftovers["possible"] or isinstance(exc, StorageError)
        logger.warning(
            "krater.model_fetch: %s, try %d failed at %.1f of %.1f GB: %s",
            model.id,
            model.attempts + 1,
            model.fetched_bytes / 1e9,
            model.total_bytes / 1e9,
            _reason(exc),
        )
        if not isinstance(exc, HubError | StorageError | Damaged):
            logger.exception("krater.model_fetch: %s", model.id)
        model.expected_at = None
        why = str(exc) if isinstance(exc, HubError | Damaged) else "Krater couldn't store it."
        model.attempts, model.fetched_bytes = model.attempts + 1, _stored_bytes(session, model)
        if model.attempts > len(RETRY_AFTER):
            _fail(session, model, clock(), why)
        else:
            model.error, model.next_try_at = why, clock() + RETRY_AFTER[model.attempts - 1]
            session.commit()
        return model
    # A job's max wait is for machines, and it couldn't look for one until now (as in `image_import.run_one`).
    session.execute(
        sa.update(ComputeJob)
        .where(ComputeJob.model_id == model.id, ComputeJob.state == ComputeJobState.QUEUED)
        .values(queued_at=sa.func.greatest(ComputeJob.queued_at, model.finished_at))
        .execution_options(synchronize_session=False)
    )
    session.commit()
    logger.info("krater.model_fetch: %s ready, %.1f GB", model.id, model.total_bytes / 1e9)
    return model


GONE = "It isn't public on Hugging Face any more."


def _fail(session: Session, model: StoredModel, now: datetime, why: str) -> None:
    model.state, model.error, model.finished_at, model.next_try_at = MODEL_FAILED, why, now, None
    model.expected_at = None
    model.fetched_bytes = _stored_bytes(session, model)
    session.commit()


def _large(model: StoredModel) -> list[dict[str, Any]]:
    """The large files that aren't in parts: an older Krater stored them."""
    return [file for file in model.files if file["size"] >= model_layout.SUMS_FROM and not file.get("part_bytes")]


def _sums_key(model: StoredModel, name: str) -> str:
    return f"{model.prefix}sums/{name}"


def _keep_sums(store: ObjectStore, model: StoredModel, file: dict[str, Any], sums: list[str]) -> None:
    """Beside the file, since the model may take several runs."""
    store.put_bytes(_sums_key(model, file["name"]), json.dumps(sums).encode(), content_type="application/json")


def _sums(store: ObjectStore, model: StoredModel) -> dict[str, list[str]]:
    """Of the files that have them: one that was stored by an older Krater has none."""
    found = {}
    for file in _large(model):
        key = _sums_key(model, file["name"])
        if store.head(key) is not None:
            found[file["name"]] = json.loads(b"".join(store.iter_bytes(key)))
    return found


def add_sums(
    session: Session,
    store: ObjectStore,
    settings: Settings,
    *,
    clock: Callable[[], datetime],
    should_stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
) -> StoredModel | None:
    """A model from before Krater made sums of blocks gets them, so that a site's machines can share it: one that a job
    waits for or runs with, one file in each run. It is read from the storage and checked against its own sum. It makes
    way for a model that has to be fetched. Commits."""
    needed = sa.exists().where(ComputeJob.model_id == StoredModel.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))
    model = session.scalars(
        sa.select(StoredModel)
        .where(StoredModel.state == MODEL_READY, StoredModel.repo.is_not(None), ~StoredModel.block_sums, needed)
        .order_by(StoredModel.created_at)
        .limit(1)
    ).first()
    if model is None:
        return None
    key, prefix = model.manifest_key, model.prefix
    session.commit()  # nothing is held while it reads
    missing = [file for file in _large(model) if store.head(_sums_key(model, file["name"])) is None]
    session.commit()
    if missing:
        file, began = missing[0], time.monotonic()
        sums, whole, read, looked = model_layout.BlockSums(), hashlib.sha256(), 0, began
        for chunk in store.iter_bytes(f"{prefix}files/{file['name']}"):
            if should_stop():
                return None
            sums.update(chunk)
            whole.update(chunk)
            read += len(chunk)
            if time.monotonic() - looked >= PROGRESS_SECONDS:
                looked = time.monotonic()
                waits = _next(session, clock()) is not None
                session.commit()
                if waits:
                    return model  # the next run fetches that one first
            ahead = read / (settings.compute_model_fetch_mbytes_per_second * 1_000_000) - (time.monotonic() - began)
            if ahead > 0:
                sleep(min(ahead, 5.0))
        if read != file["size"]:
            raise Damaged("A stored file of a model came back with another size.")  # tried again: it may be the storage
        if file.get("sha256") and whole.hexdigest() != file["sha256"]:
            logger.error("krater.model_fetch: %s is damaged in the storage, fetching it again", model.id)
            remove(session, store, model)
            return model
        _keep_sums(store, model, file, sums.finish())
        session.commit()
        if len(missing) > 1:
            return model
    said = json.loads(b"".join(store.iter_bytes(key)))
    sums = _sums(store, model)
    for each in said["files"]:
        if each["name"] in sums:
            each.update(block_bytes=model_layout.SUM_BLOCK, blocks=sums[each["name"]])
    session.refresh(model, with_for_update=True)
    if model.state == MODEL_READY:  # it may have made room for another
        store.put_bytes(key, json.dumps(said).encode(), content_type="application/json")
        model.block_sums = True
    session.commit()
    logger.info("krater.model_fetch: %s can be shared by a site's machines now", model.id)
    return model


def _fetch(
    session: Session,
    store: ObjectStore,
    hub: Hub,
    settings: Settings,
    model: StoredModel,
    clock: Callable[[], datetime],
    should_stop: Callable[[], bool],
    sleep: Callable[[float], None],
) -> bool:
    """True when all of it is stored."""
    model.fetched_bytes = _stored_bytes(session, model)  # a worker that died left it as it was
    logger.info(
        "krater.model_fetch: %s begins, %.1f of %.1f GB stored",
        model.id,
        model.fetched_bytes / 1e9,
        model.total_bytes / 1e9,
    )
    make_room(session, store, settings, model, clock())
    until, fetched = clock() + SLICE, False  # from here: else a slow look at the storage left time for one file a run
    # An earlier try's error is over: its jobs' page would say "It tries again soon" for as long as this one runs.
    model.progress_at, model.error, model.next_try_at = clock(), None, None
    model.expected_at = None
    session.commit()
    pace = _Pace(model.fetched_bytes)
    for file in _in_order(model):
        if file["name"] in model.done:
            continue
        if fetched and clock() >= until and not comes_soon(model, clock()):  # else machines wait for the rest
            return False
        if should_stop():
            raise Stopped
        if file["size"] >= model_layout.SUMS_FROM and not file.get("part_bytes"):
            _begin_parts(session, store, model)  # the small files are there now
            file = next(each for each in model.files if each["name"] == file["name"])
        before = _stored_bytes(session, model)
        said, logged = [time.monotonic(), 0], [time.monotonic()]

        def came(arrived: int, checks: bool = False, before=before, said=said, logged=logged) -> None:
            """`checks`: it is read again, and nothing comes meanwhile."""
            if time.monotonic() - said[0] < PROGRESS_SECONDS:
                return
            if checks:
                model.progress_at = clock()
            elif arrived > said[1]:
                model.fetched_bytes, model.progress_at = before + arrived, clock()
                if (left := pace.left(before + arrived, model.total_bytes)) is not None:
                    model.expected_at = clock() + left
            said[:] = time.monotonic(), arrived
            if time.monotonic() - logged[0] >= LOG_SECONDS and not checks:
                logged[0] = time.monotonic()
                done, total = (before + arrived) / 1e9, model.total_bytes / 1e9
                logger.info("krater.model_fetch: %s, %.1f of %.1f GB came", model.id, done, total)
            needed = _needed(session, model.id) or _asked(session, model.id, clock())
            session.commit()
            if not needed:
                raise Unneeded

        how = dict(
            rate=settings.compute_model_fetch_mbytes_per_second * 1_000_000,
            should_stop=should_stop,
            came=came,
            sleep=sleep,
        )
        if file.get("part_bytes"):
            pieces = _in_parts(session, store, hub, model, file, **how)
        else:
            pieces = _whole(store, hub, model, file, **how)
        model.done[file["name"]] = pieces
        flag_modified(model, "done")
        model.fetched_bytes, model.error, model.attempts, fetched = _stored_bytes(session, model), None, 0, True
        model.progress_at = clock()
        session.commit()
    sums = _sums(store, model)
    said, layers = model_layout.manifest(model.files, model.done, source=model.source, sums=sums)
    model.block_sums = all(file["name"] in sums for file in _large(model))
    store.put_bytes(model.manifest_key, json.dumps(said).encode(), content_type="application/json")
    model.layers, model.state, model.finished_at, model.error = layers, MODEL_READY, clock(), None
    model.next_try_at, model.attempts, model.expected_at = None, 0, None
    session.commit()
    return True


def _in_order(model: StoredModel) -> list[dict[str, Any]]:
    """The small files first: with them there, machines can begin with the parts of the large ones."""
    return sorted(model.files, key=lambda file: file["size"] >= model_layout.SUMS_FROM)


def _begin_parts(session: Session, store: ObjectStore, model: StoredModel) -> None:
    """From now on its large files come in parts, but for those that an older Krater stored whole. The manifest says all
    but the pieces, which nobody knows before the files are there."""
    model.files = [
        {**file, "part_bytes": model_parts.PART}
        if file["size"] >= model_layout.SUMS_FROM and file["name"] not in model.done
        else file
        for file in model.files
    ]
    said, _ = model_layout.manifest(model.files, {f["name"]: [] for f in model.files}, source=model.source)
    store.put_bytes(model.manifest_key, json.dumps(said).encode(), content_type="application/json")
    session.commit()


def _whole(store: ObjectStore, hub: Hub, model: StoredModel, file: dict[str, Any], **how: Any) -> list[dict[str, Any]]:
    """Fetches a small file, and returns its pieces."""
    key, sums = f"{model.prefix}files/{file['name']}", _Sums(model, file)
    download = _Download(hub, model, file, sums=sums, **how)
    try:
        store.put_stream(key, download, size_bytes=file["size"])
        sums.check()
    except (Damaged, model_layout.Unusable):
        store.delete(key)
        raise
    finally:
        download.close()
    return sums.pieces


def _in_parts(
    session: Session, store: ObjectStore, hub: Hub, model: StoredModel, file: dict[str, Any], **how: Any
) -> list[dict[str, Any]]:
    """Fetches what is missing of a large file, and returns its pieces."""
    file_id, size = model_layout.file_id(model.source, file), file["part_bytes"]
    had = model_parts.stored(session, model, file_id)
    session.commit()
    sums = _Sums(model, file)
    download = _Download(hub, model, file, start=min(had * size, file["size"]), sums=None if had else sums, **how)
    try:
        number = had
        while part := download.read(size):
            blocks = model_layout.BlockSums()
            blocks.update(part)
            store.put_bytes(model_parts.key(model, file_id, number), part)
            # After the part itself: machines ask for what has a row.
            session.add(StoredModelPart(model_id=model.id, file_id=file_id, number=number, blocks=blocks.finish()))
            session.commit()
            number += 1
        if had:
            # A sum can't go on where another worker left it. This comes last: machines may be waiting for the parts,
            # and they check the whole file themselves.
            for number in range(-(-file["size"] // size)):
                for chunk in store.iter_bytes(model_parts.key(model, file_id, number)):
                    if how["should_stop"]():
                        raise Stopped
                    sums.update(chunk)
                    how["came"](0, checks=True)
        sums.check()
    except (Damaged, model_layout.Unusable) as exc:
        session.rollback()
        model_parts.drop(session, store, model, file_id)
        if had:  # also when its header is wrong: the storage may have damaged that
            raise Damaged(f"{file['name']} isn't what Hugging Face says it is.") from exc
        raise
    finally:
        download.close()
    return sums.pieces
