"""The Apptainer SIF Krater builds from a job's image (docs/compute/images.md, "One image for every provider").

A provider that runs SIF files (`ProviderInfo.runs_sif`) can't pull a Docker image. With
`KRATER_COMPUTE_IMAGE_IMPORTS` on, a job on one gets an `ImageImport` for its project and the digest its image resolved
to at submit (`request`). The worker's `image_import` task (`run_next`, on the `images` queue) then builds a SIF from
the image, by digest (`apptainer build`), and stores it in the compute bucket under `images/<project id>/`, with its
sha256 and size.

Images can hold a project's private keys, so nothing here is public: the SIF goes only to the compute bucket, and
nothing is written until the bucket has refused a read without a login (`ObjectStore.refuses_anonymous_reads`). An
import belongs to one project: a digest another project names never leads to this project's SIF.

Until the import is ready the job waits in the queue. An import that fails `MAX_ATTEMPTS` times fails its jobs; the
reason stays on the import, for admins, since a tool's output can name hosts and images. `ApptainerBuilder` runs the
tool; tests use `FakeBuilder`. Only the worker runs this. Providers that pull Docker images run the image as named.
"""

from __future__ import annotations

import contextlib
import fcntl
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
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import ComputeJob, ComputeJobState, ImageImport
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import Registry, RegistryError, parse_reference
from krater.storage import ObjectStore, StorageError

logger = logging.getLogger(__name__)

#: Where SIFs go in the compute bucket. Outside `projects/`, so the cleanup of abandoned job uploads never sees them.
IMAGES_PREFIX = "images/"
#: The empty object each import asks for without a login before it writes anything.
PRIVACY_CHECK_KEY = f"{IMAGES_PREFIX}privacy-check"
#: How long to wait after each failed try, since a registry or the storage can be down for a while. The try after the
#: last wait fails the import, and its jobs.
RETRY_AFTER = (timedelta(minutes=2), timedelta(minutes=10), timedelta(minutes=30), timedelta(hours=1))
MAX_ATTEMPTS = len(RETRY_AFTER) + 1
#: The longest one tool may run: a 10 GB CUDA image downloads and builds in well under this on a normal link.
TOOL_TIMEOUT_SECONDS = 3 * 60 * 60
#: How often a running tool's disk use is checked.
DISK_CHECK_SECONDS = 2.0
#: How much of a tool's error output an import keeps.
ERROR_CHARS = 500
#: The work folders of an import: its SIF, and what the tool unpacks.
WORK_PREFIXES = ("krater-sif-", "krater-apptainer-")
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


class NotReady(Exception):
    """This worker can't build anything now, whatever the image. The message is safe for an alert."""


class Builder(Protocol):
    def build_sif(self, source: str, path: str) -> None:
        """Build a SIF at `path` from the image `source` (pinned by digest)."""
        ...


def sif_key(project_id: uuid.UUID, digest: str, sif_sha256: str) -> str:
    """Named by its own checksum too: two builds of one image differ, and a later one never replaces the file that a
    ready import's `sif_sha256` describes."""
    return f"{IMAGES_PREFIX}{project_id}/{digest.removeprefix('sha256:')}/{sif_sha256}.sif"


def request(session: Session, project_id: uuid.UUID, image: str, digest: str, *, now: datetime) -> ImageImport:
    """The project's import for `digest`, made if there is none. A failed one is tried again, from this job's image:
    what failed (a registry, the storage, a source repository deleted or made private) may work now."""
    session.execute(
        insert(ImageImport)
        .values(
            project_id=project_id,
            source_digest=digest,
            source_image=image,
            state=IMPORT_PENDING,
            needs_sif=True,
            attempts=0,
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=["project_id", "source_digest"])
    )
    row = session.scalars(
        sa.select(ImageImport)
        .where(ImageImport.project_id == project_id, ImageImport.source_digest == digest)
        .with_for_update()
    ).one()
    if row.state == IMPORT_FAILED:
        row.state, row.attempts, row.error, row.finished_at, row.next_try_at = IMPORT_PENDING, 0, None, None, None
        row.source_image = image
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
) -> ImageImport | None:
    """Import the oldest pending image, if any. The worker's `image_import` task runs one at a time (its lock), so no
    row lock is held through a build that can take many minutes. Any error counts as a failed try, so one image can't
    hold up the rest; a try that never finished (the worker was killed) counts too, and one that the worker stopped
    itself doesn't. A run that another took over from (its worker looked dead) writes nothing. `prepare` runs before a
    try, and what it raises leaves the import waiting. `clock` is read again when the try ends. Commits."""
    row = session.scalars(
        sa.select(ImageImport)
        .where(
            ImageImport.state == IMPORT_PENDING,
            sa.or_(ImageImport.next_try_at.is_(None), ImageImport.next_try_at <= clock()),
        )
        .order_by(ImageImport.created_at)
        .limit(1)
    ).first()
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        row.state, row.finished_at = IMPORT_FAILED, clock()
        row.error = row.error or "The import stopped before it finished, every time it was tried."
        session.commit()
        return row
    prepare()
    row.attempts += 1
    attempt = row.attempts
    session.commit()
    try:
        sif = _build(row, builder, store, registry, settings)
    except ImportStopped:
        if not _still_ours(session, row, attempt):
            return None
        row.attempts -= 1
        session.commit()
        logger.info("krater.image_import: import %s stopped with the worker, and waits for the next one", row.id)
        return None
    except Exception as exc:
        if not _still_ours(session, row, attempt):
            return None
        # The log names the import, not the image or the tool's words: those stay on the row.
        logger.warning("krater.image_import: import %s, try %d failed (%s)", row.id, row.attempts, type(exc).__name__)
        row.error = _reason(exc).replace("\x00", "")[:ERROR_CHARS]
        if row.attempts >= MAX_ATTEMPTS:
            row.state, row.finished_at = IMPORT_FAILED, clock()
        else:
            row.next_try_at = clock() + RETRY_AFTER[row.attempts - 1]
        session.commit()
        return row
    if not _still_ours(session, row, attempt):
        return None
    row.state, row.finished_at, row.error = IMPORT_READY, clock(), None
    row.sif_key, row.sif_sha256, row.sif_bytes = sif
    # A job's max wait is for offers, and it can't look for one until now. `queued_at` starts that wait (as when a
    # compute halt ends, `krater.services.compute_halt`).
    session.execute(
        sa.update(ComputeJob)
        .where(ComputeJob.image_import_id == row.id, ComputeJob.state == ComputeJobState.QUEUED)
        .values(queued_at=sa.func.greatest(ComputeJob.queued_at, row.finished_at))
        .execution_options(synchronize_session=False)
    )
    session.commit()
    logger.info("krater.image_import: import %s ready", row.id)
    return row


def _still_ours(session: Session, row: ImageImport, attempt: int) -> bool:
    """Lock the import, and whether this try is still its latest."""
    session.refresh(row, with_for_update=True)
    if row.state == IMPORT_PENDING and row.attempts == attempt:
        return True
    logger.warning("krater.image_import: import %s, try %d was overtaken", row.id, attempt)
    session.rollback()
    return False


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, ImportFailed | RegistryError | StorageError) else f"{type(exc).__name__}: {exc}"


def _build(
    row: ImageImport, builder: Builder, store: ObjectStore, registry: Registry, settings: Settings
) -> tuple[str, str, int]:
    """The stored SIF's key, sha256 and size."""
    _require_private(store)
    # The image checks at submit may have answered from the digest cache without asking this host, so the guard
    # against internal hosts runs again here, before the tool reaches it.
    registry.check_host(row.source_image)
    source = parse_reference(row.source_image).pinned(row.source_digest)
    with tempfile.TemporaryDirectory(prefix="krater-sif-", dir=settings.compute_image_work_dir or None) as work:
        path = os.path.join(work, "image.sif")
        builder.build_sif(source, path)
        digest, size = hashlib.sha256(), 0
        with open(path, "rb") as file:
            while chunk := file.read(1 << 20):
                digest.update(chunk)
                size += len(chunk)
        key = sif_key(row.project_id, row.source_digest, digest.hexdigest())
        _require_private(store)  # again: the build may have taken hours
        try:
            store.upload_file(key, path)
        except StorageError as exc:
            raise ImportFailed(f"Krater couldn't store the image's SIF: {exc}") from exc
    return key, digest.hexdigest(), size


def _require_private(store: ObjectStore) -> None:
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise ImportFailed("The compute bucket answers without a login, so Krater won't put an image in it.")


@contextlib.contextmanager
def work_folder(work_dir: str) -> Iterator[None]:
    """Hold the work folder for a whole run, and start it with nothing left from builds that were cut off. The system
    frees the lock when the process ends, however it ends."""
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
    """What builds a SIF here. `mksquashfs` and `proot` come with `apptainer`."""
    said = []
    for command in (["apptainer", "--version"], ["/usr/libexec/apptainer/bin/mksquashfs", "-version"]):
        try:
            done = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            said.append((done.stdout or done.stderr).strip().splitlines()[0])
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
            env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
            if self.proxy:
                env = {name: value for name, value in env.items() if name.upper() != "NO_PROXY"}
                env |= dict.fromkeys(("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"), self.proxy)
            env |= {"HOME": scratch, "APPTAINER_CACHEDIR": scratch, "APPTAINER_TMPDIR": scratch}
            # The architecture of Krater's machines, not of the host that builds: a multi-platform image's digest
            # names every platform.
            self._run(["apptainer", "build", "--force", "--arch", "amd64", path, f"docker://{source}"], env)

    def _run(self, command: list[str], env: dict[str, str]) -> None:
        name = " ".join(command[:2])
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
                    self._check_disk(free_before)
        finally:
            # The tool's own children too (mksquashfs): they would go on writing.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(tool.pid, signal.SIGKILL)
            tool.wait()
        if tool.returncode != 0:
            said = (err or out).strip()[-ERROR_CHARS:]
            raise ImportFailed(f"{name} failed: {said}")

    def _free(self) -> tuple[int, int, int]:
        """The work disk's free bytes, its free files, and how many files it can hold."""
        disk = os.statvfs(self.work_dir or tempfile.gettempdir())
        return disk.f_bavail * disk.f_frsize, disk.f_favail, disk.f_files

    def _check_disk(self, before: tuple[int, int, int]) -> None:
        """Measured as the disk's free space, which is quick for any number of files. Anything else writing there counts
        too, so give imports a disk or volume of their own."""
        free, files, room = self._free()
        if free < self.min_free_bytes:
            raise ImportFailed(f"The import worker's disk has only {free / 1e9:.1f} GB free.")
        if self.max_bytes is not None and before[0] - free > self.max_bytes:
            raise ImportFailed(f"The image needs more than the {self.max_bytes / 1e9:.0f} GB an import may use.")
        # btrfs says 0. ZFS and XFS work the number out from the free space, so there a few large files look like many.
        if not room or room != before[2]:
            return
        if files < self.min_free_files:
            raise ImportFailed(f"The import worker's disk has room for only {files} more files.")
        if self.max_files is not None and before[1] - files > self.max_files:
            raise ImportFailed(f"The image has more than the {self.max_files} files an import may write.")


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
