"""The Apptainer SIF Krater builds from a job's image (docs/compute/images.md, "One image for every provider").

A provider that runs SIF files (`ProviderInfo.runs_sif`) can't pull a Docker image. With
`KRATER_COMPUTE_IMAGE_IMPORTS` on, a job on one gets an `ImageImport` for its project and the digest its image resolved
to at submit (`request`). The worker's `image_import` task (`run_next`, on the `images` queue) then builds a SIF from
the image, by digest (`apptainer build`), and stores it in the compute bucket under the project's own prefix
(`project_prefix`), with its sha256 and size.

Images can hold a project's private keys, so nothing here is public: the SIF goes only to the compute bucket, and
nothing is written until the bucket has refused a read without a login (`ObjectStore.refuses_anonymous_reads`). An
import belongs to one project: a digest another project names never leads to this project's SIF.

Until the import is ready the job waits in the queue. An import that fails `MAX_ATTEMPTS` times fails its jobs; the
reason stays on the import, for admins, since a tool's output can name hosts and images. `ApptainerBuilder` runs the
tool; tests use `FakeBuilder`. Only the worker runs this. For a provider that pulls Docker images,
`krater.compute.image_copy` copies the image itself, with the same tries, waits and privacy check (`run_one`).
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.compute import image_room
from krater.compute.image_room import NoRoom, Room, TooBig, room_for
from krater.config import Settings
from krater.models import ComputeJob, ComputeJobState, ImageCopy, ImageImport, Project
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.definition_file import BUILT_FOLDER
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.models.sif_upload import UPLOADS_FOLDER
from krater.registry import Registry, RegistryError, parse_reference
from krater.storage import ObjectStore, StorageError

if TYPE_CHECKING:
    from krater.compute.image_signing import Signer

logger = logging.getLogger(__name__)

#: Where SIFs go in the compute bucket. Outside `projects/`, so the cleanup of abandoned job uploads never sees them.
IMAGES_PREFIX = "images/"
#: The empty object each import asks for without a login before it writes anything.
PRIVACY_CHECK_KEY = f"{IMAGES_PREFIX}privacy-check"
#: How long to wait after each failed try, since a registry or the storage can be down for a while. The try after the
#: last wait fails the import, and its jobs.
RETRY_AFTER = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30), timedelta(hours=1))
MAX_ATTEMPTS = len(RETRY_AFTER) + 1
#: How long to wait when the storage is too full. Not a failed try: the image isn't at fault, and space can come back.
NO_ROOM_RETRY = timedelta(minutes=15)
#: The longest one tool may run: a 10 GB CUDA image downloads and builds in well under this on a normal link.
TOOL_TIMEOUT_SECONDS = 3 * 60 * 60
#: How often a running tool's disk use is checked.
DISK_CHECK_SECONDS = 2.0
#: How much of a tool's error output an import keeps.
ERROR_CHARS = 500
#: A tool that was given a share of the disk (`ApptainerBuilder.run`) needs no more files than this.
SHARE_FILES = 10_000
#: The work folders of an import: its SIF, what the tool unpacks, a layer that is being copied, and a scan's files.
WORK_PREFIXES = ("krater-sif-", "krater-apptainer-", "krater-copy-", "krater-scan-")
#: The file in the work folder that a run holds locked (`work_folder`).
WORK_LOCK = ".krater-lock"
#: What a tool sees of the worker's environment, which holds its secrets.
PASSED_ENV = (
    *("PATH", "LANG", "SSL_CERT_FILE"),
    *("HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"),
)


class ImportFailed(Exception):
    """A tool or the storage refused. The message says what, for admins."""


class ImportStopped(Exception):
    """The worker is stopping, so the build did too."""


class DiskShort(ImportFailed):
    """The worker's disk is nearly full, whoever filled it."""


class NotReady(Exception):
    """This worker can't build anything now, whatever the image. The message is safe for an alert."""


class Blocked(Exception):
    """The image's scan found something that stops every job on it (`krater.compute.image_scan`). The message is for
    its team."""


class Builder(Protocol):
    def build_sif(self, source: str, path: str) -> None:
        """Build a SIF at `path` from the image `source` (pinned by digest)."""
        ...


def project_prefix(project_id: uuid.UUID) -> str:
    """Where a project's images are. A machine's host sees the key in its download address, so this doesn't tell it the
    project. A plain hash is enough: the id is random, so nobody can guess it from the hash."""
    return f"{IMAGES_PREFIX}{hashlib.sha256(b'krater images ' + project_id.bytes).hexdigest()[:32]}/"


def project_finder(session: Session) -> Callable[[str], uuid.UUID | None]:
    """Which project a stored key under `images/` belongs to: the prefix is a hash, so it can't be read from the key."""
    owners = {project_prefix(project_id): project_id for project_id in session.scalars(sa.select(Project.id))}
    return lambda key: owners.get("/".join(key.split("/")[:2]) + "/")


def sif_folder(project_id: uuid.UUID, digest: str) -> str:
    """Where the SIFs built from `digest` are, whichever try built them."""
    return f"{project_prefix(project_id)}{digest.removeprefix('sha256:')}/"


def sif_key(project_id: uuid.UUID, digest: str, sif_sha256: str) -> str:
    """Named by its own checksum too: two builds of one image differ, and a later one never replaces the file that a
    ready import's `sif_sha256` describes."""
    return f"{sif_folder(project_id, digest)}{sif_sha256}.sif"


def request(session: Session, project_id: uuid.UUID, image: str, digest: str, *, now: datetime) -> ImageImport:
    """The project's import for `digest`, made if there is none. A failed one is tried again, from this job's image:
    what failed (a registry, the storage, a source repository deleted or made private) may work now."""
    return request_row(session, ImageImport, project_id, image, digest, now=now, needs_sif=True)


def request_row[Row: (ImageImport, ImageCopy)](
    session: Session, model: type[Row], project_id: uuid.UUID, image: str, digest: str, *, now: datetime, **values
) -> Row:
    session.execute(
        insert(model)
        .values(
            project_id=project_id,
            source_digest=digest,
            source_image=image,
            state=IMPORT_PENDING,
            attempts=0,
            created_at=now,
            **values,
        )
        .on_conflict_do_nothing(index_elements=["project_id", "source_digest"])
    )
    row = session.scalars(
        sa.select(model).where(model.project_id == project_id, model.source_digest == digest).with_for_update()
    ).one()
    if row.state == IMPORT_FAILED:
        row.state, row.attempts, row.error, row.finished_at, row.next_try_at = IMPORT_PENDING, 0, None, None, None
        row.source_image, row.no_room = image, False
    return row


def run_next(
    session: Session,
    builder: Builder,
    store: ObjectStore,
    registry: Registry,
    settings: Settings,
    *,
    clock: Callable[[], datetime],
    prepare: Callable[[], None] = lambda: None,
    room: Room | None = None,
    scan: Callable[[ImageImport], str] | None = None,
    signer: Signer | None = None,
) -> ImageImport | None:
    """Build the oldest pending SIF, if any (`run_one`). `scan` looks at its image first, and says which one to build
    from (`krater.compute.image_scan.ImageScans.source`). `signer` signs what was built."""
    room = room or room_for(settings)

    def build(row: ImageImport) -> dict[str, object]:
        key, sha256, size = _build(session, row, builder, store, registry, settings, room, scan, signer)
        signed = {"signing_key": signer.key_id, "signed_sha256": sha256} if signer is not None else {}
        return {"sif_key": key, "sif_sha256": sha256, "sif_bytes": size, "retried_at": None, **signed}

    return run_one(
        session,
        ImageImport,
        ComputeJob.image_import_id,
        build,
        also=ImageImport.retried_at.is_not(None),
        clock=clock,
        prepare=prepare,
    )


def run_one[Row: (ImageImport, ImageCopy)](
    session: Session,
    model: type[Row],
    job_column: sa.orm.InstrumentedAttribute,
    work: Callable[[Row], dict[str, object]],
    *,
    also: sa.ColumnElement[bool] | None = None,
    clock: Callable[[], datetime],
    prepare: Callable[[], None] = lambda: None,
) -> Row | None:
    """Do `work` for the oldest pending row of `model`, if any, and set the columns it returns. The worker's
    `image_import` task runs one at a time (its lock), so no row lock is held through work that can take many minutes.
    Any error counts as a failed try, so one image can't hold up the rest; a try that never finished (the worker was
    killed) counts too. One that the worker stopped itself (`ImportStopped`) and a full storage (`NoRoom`) don't: the
    row waits. A run that another took over from (its worker looked dead) writes nothing. `prepare` runs before a try,
    and what it raises leaves the row waiting. A row waits for good once no unfinished job needs it, unless it matches
    `also`. `clock` is read again when the try ends. Commits."""
    needed = sa.exists().where(job_column == model.id, ComputeJob.state.not_in(FINISHED_JOB_STATES))
    row = session.scalars(
        sa.select(model)
        .where(model.state == IMPORT_PENDING, sa.or_(model.next_try_at.is_(None), model.next_try_at <= clock()))
        # Not for jobs that were all cancelled meanwhile: a new job on the image finds the row and wakes it.
        .where(needed if also is None else sa.or_(needed, also))
        .order_by(model.created_at)
        .limit(1)
    ).first()
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        _fail(row, clock())
        if row.no_room or not row.error:  # `error` is from before the tries that never finished
            row.error = "The import stopped before it finished, every time it was tried."
        row.no_room = False
        session.commit()
        return row
    prepare()
    row.attempts += 1
    attempt = row.attempts
    if isinstance(row, ImageCopy):
        row.blobs = None  # from here on it may have layers in the storage (`image_copy.delete_leftovers`)
    session.commit()
    try:
        done = work(row)
    except ImportStopped:
        if not _still_ours(session, row, attempt):
            return None
        row.attempts -= 1
        session.commit()
        logger.info("krater.image_import: %s %s stopped with the worker, and waits", model.__tablename__, row.id)
        return None
    except NoRoom as exc:
        if not _still_ours(session, row, attempt):
            return None
        logger.warning("krater.image_import: no room for %s %s", model.__tablename__, row.id)
        row.attempts -= 1
        row.no_room, row.error, row.next_try_at = True, str(exc), clock() + NO_ROOM_RETRY
        session.commit()
        return row
    except (TooBig, Blocked) as exc:
        if not _still_ours(session, row, attempt):
            return None
        # No later try can work. `no_room` on a failed row means that it is too big, and the member is told its sizes.
        logger.warning("krater.image_import: %s %s ended (%s)", model.__tablename__, row.id, type(exc).__name__)
        _fail(row, clock())
        row.no_room, row.error = isinstance(exc, TooBig), str(exc)
        session.commit()
        return row
    except Exception as exc:
        if not _still_ours(session, row, attempt):
            return None
        # The log names the import, not the image or the tool's words: those stay on the row.
        logger.warning(
            "krater.image_import: %s %s, try %d failed (%s)",
            model.__tablename__,
            row.id,
            row.attempts,
            type(exc).__name__,
        )
        row.no_room = False
        row.error = _reason(exc).replace("\x00", "")[:ERROR_CHARS]
        if row.attempts >= MAX_ATTEMPTS:
            _fail(row, clock())
        else:
            row.next_try_at = clock() + RETRY_AFTER[row.attempts - 1]
        session.commit()
        return row
    if not _still_ours(session, row, attempt):
        return None
    row.state, row.finished_at, row.error, row.no_room = IMPORT_READY, clock(), None, False
    for column, value in done.items():
        setattr(row, column, value)
    # A job's max wait is for offers, and it can't look for one until now. `queued_at` starts that wait (as when a
    # compute halt ends, `krater.services.compute_halt`).
    session.execute(
        sa.update(ComputeJob)
        .where(job_column == row.id, ComputeJob.state == ComputeJobState.QUEUED)
        .values(queued_at=sa.func.greatest(ComputeJob.queued_at, row.finished_at))
        .execution_options(synchronize_session=False)
    )
    session.commit()
    logger.info("krater.image_import: %s %s ready", model.__tablename__, row.id)
    return row


def rebuild_lost(session: Session, row: ImageImport | ImageCopy, *, now: datetime) -> None:
    """`build_again`, for a ready image whose file is not in the storage any more (the store was changed or lost)."""
    build_again(session, row, "It was ready, but its file is not in the storage any more.", now=now)


def build_again(
    session: Session,
    row: ImageImport | ImageCopy,
    why: str,
    *,
    now: datetime,
    fresh_after: timedelta | None = None,
) -> None:
    """Make a ready image again. It keeps its count of tries, so one that is no good each time (a worker with other
    storage or signing settings) fails in the end, instead of being built for ever. Commits. With `fresh_after`, an
    image that was ready for longer than that gets all its tries: it is in no such loop."""
    finished_at = row.finished_at
    session.refresh(row, with_for_update=True)
    if row.state == IMPORT_READY and row.finished_at == finished_at:
        logger.warning("krater.image_import: making %s %s again: %s", row.__tablename__, row.id, why)
        if fresh_after is not None and finished_at is not None and now - finished_at > fresh_after:
            row.attempts = 0
        row.state, row.finished_at, row.next_try_at = IMPORT_PENDING, None, now
        row.error = why
    session.commit()


def _fail(row: ImageImport | ImageCopy, now: datetime) -> None:
    row.state, row.finished_at = IMPORT_FAILED, now
    if isinstance(row, ImageCopy):
        row.blobs = None  # the layers it did store are still there (`image_copy.delete_leftovers`)
    else:
        row.retried_at = None


def _still_ours(session: Session, row: ImageImport | ImageCopy, attempt: int) -> bool:
    """Lock the import, and whether this try is still its latest."""
    session.refresh(row, with_for_update=True)
    if row.state == IMPORT_PENDING and row.attempts == attempt:
        return True
    logger.warning("krater.image_import: %s %s, try %d was overtaken", row.__tablename__, row.id, attempt)
    session.rollback()
    return False


def _reason(exc: Exception) -> str:
    ours = ImportFailed | RegistryError | StorageError
    return str(exc) if isinstance(exc, ours) else f"{type(exc).__name__}: {exc}"


def _build(
    session: Session,
    row: ImageImport,
    builder: Builder,
    store: ObjectStore,
    registry: Registry,
    settings: Settings,
    room: Room,
    scan: Callable[[ImageImport], str] | None,
    signer: Signer | None,
) -> tuple[str, str, int]:
    """The stored SIF's key, sha256 and size."""
    require_private(store)
    # The image checks at submit may have answered from the digest cache without asking this host, so the guard
    # against internal hosts runs again here, before the tool reaches it.
    registry.check_host(row.source_image)
    source = parse_reference(row.source_image).pinned(row.source_digest)
    # A SIF is about as big as the image's compressed layers: don't build for hours what can't be stored.
    image_bytes = registry.image_size(source)
    require_size(image_bytes, settings)
    require_room(session, room, image_bytes)
    if scan is not None:
        source = scan(row)
    with tempfile.TemporaryDirectory(prefix="krater-sif-", dir=settings.compute_image_work_dir or None) as work:
        path = os.path.join(work, "image.sif")
        builder.build_sif(source, path)
        if signer is not None:
            signer.sign(path)
        sha256, size = checksum(path)
        key = sif_key(row.project_id, row.source_digest, sha256)
        require_private(store)  # again, as is the room: the build may have taken hours
        require_room(session, room, size)
        try:
            store.upload_file(key, path)
        except StorageError as exc:
            raise ImportFailed(f"Krater couldn't store the image's SIF: {exc}") from exc
    return key, sha256, size


def checksum(path: str) -> tuple[str, int]:
    """The sha256 and the size of the file at `path`."""
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as file:
        while chunk := file.read(1 << 20):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def abort_unfinished_uploads(store: ObjectStore) -> None:
    """Abort the uploads that a stopped worker left half done: they take space that no listing shows. Only the
    `image_import` task calls this, before its work: it runs one at a time, so none of these is still going. Members'
    own uploads (`definitions/`, `uploads/`) aren't its to abort."""
    for upload in store.list_multipart_uploads(IMAGES_PREFIX):
        if f"/{BUILT_FOLDER}" not in upload.key and f"/{UPLOADS_FOLDER}" not in upload.key:
            store.abort_multipart_upload(upload.key, upload_id=upload.upload_id)


def require_size(image_bytes: int, settings: Settings) -> None:
    most = settings.compute_image_max_gb
    if image_bytes > most * 10**9:
        raise TooBig(f"It has {image_bytes / 1e9:.1f} GB of compressed layers, and an image may have {most} GB.")


def require_disk(more_bytes: int, settings: Settings) -> None:
    """The worker's disk is shared: a download that would leave less than the margin free waits, as for the storage."""
    free = shutil.disk_usage(settings.compute_image_work_dir or tempfile.gettempdir()).free
    if free - more_bytes < settings.compute_image_work_min_free_gb * 10**9:
        raise NoRoom(
            f"The worker that imports images has {free / 1e9:.1f} GB of disk free, too little for a part of "
            f"{more_bytes / 1e9:.1f} GB."
        )


def require_room(session: Session, room: Room, more_bytes: int) -> None:
    """`image_room.require`, for the worker's own images. It commits, since the work after it takes long. Imports and
    copies are made one at a time, so none of them has to count another."""
    image_room.require(session, room, more_bytes)
    session.commit()


def require_private(store: ObjectStore) -> None:
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise ImportFailed("The compute bucket answers without a login, so Krater won't put an image in it.")


@contextlib.contextmanager
def work_folder(work_dir: str) -> Iterator[None]:
    """Hold the work folder for a whole run, and start it with nothing left from builds that were cut off. The system
    frees the lock when the process ends, however it ends."""
    # Imported here: `fcntl` is Unix-only, and the portal imports this module too. A build runs only on Linux, but the
    # portal and its tests must start on a Windows machine.
    import fcntl

    with open(os.path.join(work_dir, WORK_LOCK), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NotReady("Another image build is still using the import worker's folder.") from None
        _clear_leftovers(work_dir)
        yield


def _clear_leftovers(work_dir: str) -> None:
    """Delete the folders of builds that were cut off (a crash, no memory left): nothing else does, and they hold up to
    tens of GB. Only under `work_folder`'s lock."""
    left = [entry.path for entry in os.scandir(work_dir) if entry.name.startswith(WORK_PREFIXES)]
    for folder in left:
        # An image can hold folders that even their owner may not open.
        for parent, folders, _ in os.walk(folder):
            for each in folders:
                path = os.path.join(parent, each)
                if not os.path.islink(path):
                    os.chmod(path, 0o700)
        shutil.rmtree(folder, ignore_errors=True)
    if any(os.path.lexists(folder) for folder in left):
        raise NotReady("The import worker can't delete the folders that an earlier build left on its disk.")
    if left:
        logger.warning("krater.image_import: deleted %d folders of builds that were cut off", len(left))


def tool_versions() -> list[str]:
    """What builds a SIF here, and scans images. `mksquashfs` and `proot` come with `apptainer`."""
    said = []
    for command in (
        ["apptainer", "--version"],
        ["/usr/libexec/apptainer/bin/mksquashfs", "-version"],
        ["trivy", "--version"],
    ):
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            line = (done.stdout or done.stderr).strip().splitlines()[0]
            said.append(line.replace("Version:", "trivy"))
        except (OSError, subprocess.TimeoutExpired, IndexError):
            said.append(f"no {os.path.basename(command[0])}")
    return said


@dataclass
class ApptainerBuilder:
    """`apptainer` on the worker's host. It pulls without a login, as the checks at submit do, and sees none of the
    worker's settings or secrets: only `PASSED_ENV`, and an empty home folder."""

    work_dir: str | None = None
    timeout: float = TOOL_TIMEOUT_SECONDS
    #: The most of the work disk one build may use, and what it must leave free, in bytes and in files. Files count only
    #: on a file system with a fixed number of them (ext4).
    max_bytes: int | None = None
    min_free_bytes: int = 0
    max_files: int | None = None
    min_free_files: int = 0
    #: The egress proxy's address. The tool gets it for plain HTTP too, which the proxy refuses: sent directly, it could
    #: reach the storage.
    proxy: str = ""
    should_stop: Callable[[], bool] = lambda: False

    def build_sif(self, source: str, path: str) -> None:
        with tempfile.TemporaryDirectory(prefix="krater-apptainer-", dir=self.work_dir) as scratch:
            env = self.env(scratch) | {"APPTAINER_CACHEDIR": scratch, "APPTAINER_TMPDIR": scratch}
            # The architecture of Krater's machines, not of the host that builds: a multi-platform image's digest
            # names every platform.
            self.run(["apptainer", "build", "--force", "--arch", "amd64", path, f"docker://{source}"], env)

    def env(self, home: str) -> dict[str, str]:
        env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
        if self.proxy:
            env = {name: value for name, value in env.items() if name.upper() != "NO_PROXY"}
            env |= dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), self.proxy)
        return env | {"HOME": home}

    def run(self, command: list[str], env: dict[str, str], *, hidden_as: str = "", share: int | None = None) -> None:
        """`hidden_as` names a tool whose output must not get into an error: it can quote what is in the image. `share`
        is how many bytes it may need in its home folder: a disk that fills up is `DiskShort` only if the tool has no
        more than that."""
        name = hidden_as or " ".join(command[:2])
        free_before = self._free()
        self._check_disk(free_before)
        try:
            tool = subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except FileNotFoundError:
            raise ImportFailed(f"{command[0]} isn't installed on the worker that imports images.") from None
        deadline = time.monotonic() + self.timeout
        try:
            while True:
                try:
                    out, err = tool.communicate(timeout=DISK_CHECK_SECONDS)
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() > deadline:
                        raise ImportFailed(f"{name} took longer than {self.timeout / 60:.0f} minutes.") from None
                    if self.should_stop():
                        raise ImportStopped from None
                    self._check_share(free_before, env["HOME"], share, name)
        finally:
            # The tool's own children too (mksquashfs): they would go on writing.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(tool.pid, signal.SIGKILL)
            tool.wait()
        if tool.returncode != 0 and hidden_as:
            self._check_share(free_before, env["HOME"], share, name)  # a full disk may be why
            raise ImportFailed(f"{name} failed with exit code {tool.returncode}.")
        if tool.returncode != 0:
            said = (err or out).strip()[-ERROR_CHARS:]
            raise ImportFailed(f"{name} failed: {said}")

    def _check_share(self, before: tuple[int, int, int], home: str, share: int | None, name: str) -> None:
        try:
            self._check_disk(before)
        except ImportFailed as exc:
            if share is None:
                raise
            used, files = _used(home)
            if used > share or files > SHARE_FILES:
                raise ImportFailed(
                    f"{name} was stopped: it may take {share / 1e9:.1f} GB and {SHARE_FILES} files on the disk for "
                    "this image, and it took more."
                ) from None
            raise DiskShort(str(exc)) from None  # others filled it

    def _free(self) -> tuple[int, int, int]:
        """The work disk's free bytes, its free files, and how many files it can hold."""
        disk = os.statvfs(self.work_dir or tempfile.gettempdir())
        return disk.f_bavail * disk.f_frsize, disk.f_favail, disk.f_files

    def _check_disk(self, before: tuple[int, int, int]) -> None:
        """Measured as the disk's free space, which is quick for any number of files. Anything else writing there counts
        too, so give imports a disk or volume of their own."""
        free, files, room = self._free()
        if free < self.min_free_bytes:
            raise DiskShort(f"The import worker's disk has only {free / 1e9:.1f} GB free.")
        if self.max_bytes is not None and before[0] - free > self.max_bytes:
            raise ImportFailed(f"The image needs more than the {self.max_bytes / 1e9:.0f} GB an import may use.")
        # btrfs says 0. ZFS and XFS work the number out from the free space, so there a few large files look like many.
        if not room or room != before[2]:
            return
        if files < self.min_free_files:
            raise DiskShort(f"The import worker's disk has room for only {files} more files.")
        if self.max_files is not None and before[1] - files > self.max_files:
            raise ImportFailed(f"The image has more than the {self.max_files} files an import may write.")


def _used(folder: str) -> tuple[int, int]:
    """The bytes and the files in `folder`, which a tool may be changing."""
    used = files = 0
    for at, _folders, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):
                used += os.lstat(os.path.join(at, name)).st_blocks * 512
                files += 1
    return used, files


def builder_for(settings: Settings, should_stop: Callable[[], bool] = lambda: False) -> ApptainerBuilder:
    return ApptainerBuilder(
        work_dir=settings.compute_image_work_dir or None,
        max_bytes=settings.compute_image_work_max_gb * 10**9,
        min_free_bytes=settings.compute_image_work_min_free_gb * 10**9,
        max_files=settings.compute_image_work_max_files,
        min_free_files=settings.compute_image_work_min_free_files,
        proxy=settings.compute_image_egress_proxy,
        should_stop=should_stop,
    )


@dataclass
class FakeBuilder:
    """For tests: records what it built from and writes `sif` as the built file. `fail` makes it refuse."""

    sif: bytes = b"SIF-fake"
    fail: str | None = None
    builds: list[str] = field(default_factory=list)

    def build_sif(self, source: str, path: str) -> None:
        if self.fail:
            raise ImportFailed(self.fail)
        self.builds.append(source)
        with open(path, "wb") as file:
            file.write(self.sif)
