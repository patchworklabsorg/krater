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

import hashlib
import logging
import os
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import ImageImport
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import Registry, RegistryError, parse_reference
from krater.storage import ObjectStore, StorageError

logger = logging.getLogger(__name__)

#: Where SIFs go in the compute bucket. Outside `projects/`, so the cleanup of abandoned job uploads never sees them.
IMAGES_PREFIX = "images/"
#: The empty object each import asks for without a login before it writes anything.
PRIVACY_CHECK_KEY = f"{IMAGES_PREFIX}privacy-check"
#: Tries before an import fails its jobs: a registry or the storage can be down for a while.
MAX_ATTEMPTS = 3
#: The longest one tool may run: a 10 GB CUDA image downloads and builds in well under this on a normal link.
TOOL_TIMEOUT_SECONDS = 3 * 60 * 60
#: How much of a tool's error output an import keeps.
ERROR_CHARS = 500
#: What a tool sees of the worker's environment, which holds its secrets.
PASSED_ENV = ("PATH", "LANG", "SSL_CERT_FILE", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")


class ImportFailed(Exception):
    """A tool or the storage refused. The message says what, for admins."""


class Builder(Protocol):
    def build_sif(self, source: str, path: str) -> None:
        """Build a SIF at `path` from the image `source` (pinned by digest)."""
        ...


def sif_key(project_id: uuid.UUID, digest: str) -> str:
    return f"{IMAGES_PREFIX}{project_id}/{digest.removeprefix('sha256:')}.sif"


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
        row.state, row.attempts, row.error, row.finished_at = IMPORT_PENDING, 0, None, None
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
) -> ImageImport | None:
    """Import the oldest pending image, if any. The worker's `image_import` task runs one at a time (its lock), so no
    row lock is held through a build that can take many minutes. Any error counts as a failed try, so one image can't
    hold up the rest; a try that never finished (the worker was stopped) counts too. `clock` is read again when the
    try ends: a job's max wait starts then. Commits."""
    row = session.scalars(
        sa.select(ImageImport).where(ImageImport.state == IMPORT_PENDING).order_by(ImageImport.created_at).limit(1)
    ).first()
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        row.state, row.finished_at = IMPORT_FAILED, clock()
        row.error = row.error or "The import stopped before it finished, every time it was tried."
        session.commit()
        return row
    row.attempts += 1
    session.commit()
    try:
        sif = _build(row, builder, store, registry, settings)
    except Exception as exc:
        # The log names the import, not the image or the tool's words: those stay on the row.
        logger.warning("krater.image_import: import %s, try %d failed (%s)", row.id, row.attempts, type(exc).__name__)
        row.error = _reason(exc).replace("\x00", "")[:ERROR_CHARS]
        if row.attempts >= MAX_ATTEMPTS:
            row.state, row.finished_at = IMPORT_FAILED, clock()
        session.commit()
        return row
    row.state, row.finished_at, row.error = IMPORT_READY, clock(), None
    row.sif_key, row.sif_sha256, row.sif_bytes = sif
    session.commit()
    logger.info("krater.image_import: import %s ready", row.id)
    return row


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, ImportFailed | RegistryError | StorageError) else f"{type(exc).__name__}: {exc}"


def _build(
    row: ImageImport, builder: Builder, store: ObjectStore, registry: Registry, settings: Settings
) -> tuple[str, str, int]:
    """The stored SIF's key, sha256 and size."""
    if not store.refuses_anonymous_reads(PRIVACY_CHECK_KEY):
        raise ImportFailed("The compute bucket answers without a login, so Krater won't put an image in it.")
    # The image checks at submit may have answered from the digest cache without asking this host, so the guard
    # against internal hosts runs again here, before the tool reaches it.
    registry.check_host(row.source_image)
    source = parse_reference(row.source_image).pinned(row.source_digest)
    key = sif_key(row.project_id, row.source_digest)
    with tempfile.TemporaryDirectory(prefix="krater-sif-", dir=settings.compute_image_work_dir or None) as work:
        path = os.path.join(work, "image.sif")
        builder.build_sif(source, path)
        digest, size = hashlib.sha256(), 0
        with open(path, "rb") as file:
            while chunk := file.read(1 << 20):
                digest.update(chunk)
                size += len(chunk)
        try:
            store.upload_file(key, path)
        except StorageError as exc:
            raise ImportFailed(f"Krater couldn't store the image's SIF: {exc}") from exc
    return key, digest.hexdigest(), size


@dataclass
class ApptainerBuilder:
    """`apptainer` on the worker's host. It pulls without a login, as the checks at submit do, and sees none of the
    worker's settings or secrets: only `PASSED_ENV`, and an empty home folder."""

    work_dir: str | None = None
    timeout: int = TOOL_TIMEOUT_SECONDS

    def build_sif(self, source: str, path: str) -> None:
        with tempfile.TemporaryDirectory(prefix="krater-apptainer-", dir=self.work_dir) as scratch:
            env = {name: os.environ[name] for name in PASSED_ENV if name in os.environ}
            env |= {"HOME": scratch, "APPTAINER_CACHEDIR": scratch, "APPTAINER_TMPDIR": scratch}
            # The architecture of Krater's machines, not of the host that builds: a multi-platform image's digest
            # names every platform.
            self._run(["apptainer", "build", "--force", "--arch", "amd64", path, f"docker://{source}"], env)

    def _run(self, command: list[str], env: dict[str, str]) -> None:
        name = " ".join(command[:2])
        try:
            done = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError:
            raise ImportFailed(f"{command[0]} isn't installed on the worker that imports images.") from None
        except subprocess.TimeoutExpired:
            raise ImportFailed(f"{name} took longer than {self.timeout // 60} minutes.") from None
        if done.returncode != 0:
            said = (done.stderr or done.stdout).strip()[-ERROR_CHARS:]
            raise ImportFailed(f"{name} failed: {said}")


def builder_for(settings: Settings) -> ApptainerBuilder:
    return ApptainerBuilder(work_dir=settings.compute_image_work_dir or None)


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
