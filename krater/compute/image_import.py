"""Patchwork's own copy of each job's image (docs/compute/images.md, "One image for every provider").

With `KRATER_COMPUTE_IMAGE_IMPORTS` on, a job whose image resolved to a digest at submit gets an `ImageImport` for
that digest (`request`), shared with every other job on it. The worker's `image_import` task (`run_next`, on the
`images` queue) then:

1. copies the image, by digest, to `<KRATER_COMPUTE_IMAGE_NAMESPACE>/<registry>/<repository>@<the same digest>`
   (`crane copy`), so a later change to the member's tag, or the image being deleted, changes nothing;
2. checks a machine can pull the copy without a login;
3. when a job on a provider that runs SIF files asked for it (`ProviderInfo.runs_sif`), builds a SIF from the copy
   (`apptainer build`) and stores it in the compute bucket under `images/`, with its sha256 and size.

Until the import is ready the job waits in the queue; once it is, the scheduler launches the copy (`launch_image`).
An import that fails `MAX_ATTEMPTS` times fails its jobs; the reason stays on the import and in the admin alert, since a
tool's output can name hosts a member shouldn't learn about. The tools run in `ToolImporter`; tests use
`FakeImporter`. Only the worker runs this: the registry login never reaches the portal or a machine.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import ImageImport
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import ImageUnavailable, Registry, RegistryError, parse_reference
from krater.storage import ObjectStore, StorageError

logger = logging.getLogger(__name__)

#: Where SIFs go in the compute bucket. Outside `projects/`, so the cleanup of abandoned job uploads never sees them.
IMAGES_PREFIX = "images/"
#: Tries before an import fails its jobs: a registry or the storage can be down for a while.
MAX_ATTEMPTS = 3
#: The longest one tool may run: a 10 GB CUDA image copies and builds in well under this on a normal link.
TOOL_TIMEOUT_SECONDS = 3 * 60 * 60
#: How much of a tool's error output an import keeps.
ERROR_CHARS = 500


class ImportFailed(Exception):
    """A tool or the storage refused. The message says what, for members and admins."""


class Importer(Protocol):
    def copy(self, source: str, target: str) -> None:
        """Copy the image `source` (pinned by digest) to `target` in Patchwork's registry, keeping its digest."""
        ...

    def build_sif(self, source: str, path: str) -> None:
        """Build a SIF at `path` from the image `source` in Patchwork's registry."""
        ...


def target_ref(namespace: str, image: str, digest: str) -> str:
    """Where `image` at `digest` is copied: the source's registry and repository under the namespace, so two images
    never share a name, at the same digest. Not by project: one copy serves every project that names the image. A
    registry's port can't be part of a repository name, so `host:5000` becomes `host_5000`."""
    ref = parse_reference(image)
    return f"{namespace.rstrip('/')}/{ref.registry.replace(':', '_')}/{ref.repository}@{digest}"


def sif_key(digest: str) -> str:
    return f"{IMAGES_PREFIX}{digest.removeprefix('sha256:')}.sif"


def request(session: Session, image: str, digest: str, *, needs_sif: bool, now: datetime) -> ImageImport:
    """The import for `digest`, made if there is none. A failed one is tried again, from this job's image: what failed
    (a registry, the storage, a source repository deleted or made private) may work now, and a new job shouldn't fail
    for an old outage or another member's image. `needs_sif`: the job's provider runs SIF files, so the import builds
    one; a ready import without one is done again (the copy is already there, so only the build takes time). A Docker
    provider's job needs only the copy, and doesn't wait for (or fail on) a build it doesn't use."""
    session.execute(
        insert(ImageImport)
        .values(source_digest=digest, source_image=image, state=IMPORT_PENDING, attempts=0, created_at=now)
        .on_conflict_do_nothing(index_elements=["source_digest"])
    )
    row = session.scalars(sa.select(ImageImport).where(ImageImport.source_digest == digest).with_for_update()).one()
    if row.state == IMPORT_FAILED:
        row.state, row.attempts, row.error, row.finished_at = IMPORT_PENDING, 0, None, None
        row.source_image = image
    if needs_sif and not row.needs_sif:
        row.needs_sif = True
        if row.state == IMPORT_READY:
            row.state, row.attempts, row.finished_at = IMPORT_PENDING, 0, None
    return row


def launch_image(row: ImageImport) -> str:
    """What a Docker provider's machine pulls for a job with a ready import."""
    assert row.patchwork_ref is not None
    return row.patchwork_ref


def run_next(
    session: Session,
    importer: Importer,
    store: ObjectStore,
    registry: Registry,
    settings: Settings,
    *,
    now: datetime,
) -> ImageImport | None:
    """Import the oldest pending image, if any. The worker's `image_import` task runs one at a time (its lock), so no
    row lock is held through a copy that can take many minutes. Any error counts as a failed try, so one image can't
    hold up the rest; a try that never finished (the worker was stopped) counts too. Commits."""
    row = session.scalars(
        sa.select(ImageImport).where(ImageImport.state == IMPORT_PENDING).order_by(ImageImport.created_at).limit(1)
    ).first()
    if row is None:
        return None
    if row.attempts >= MAX_ATTEMPTS:
        row.state, row.finished_at = IMPORT_FAILED, now
        row.error = row.error or "The import stopped before it finished, every time it was tried."
        session.commit()
        return row
    row.attempts += 1
    session.commit()
    try:
        target, sif = _import(row, importer, store, registry, settings)
    except Exception as exc:
        logger.warning("krater.image_import: %s (try %d) failed: %s", row.source_digest, row.attempts, exc)
        row.error = _reason(exc)[:ERROR_CHARS]
        if row.attempts >= MAX_ATTEMPTS:
            row.state, row.finished_at = IMPORT_FAILED, now
        session.commit()
        return row
    row.state, row.finished_at, row.error, row.patchwork_ref = IMPORT_READY, now, None, target
    if sif is not None:
        row.sif_key, row.sif_sha256, row.sif_bytes = sif
    session.commit()
    logger.info("krater.image_import: %s ready as %s", row.source_image, target)
    return row


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, ImportFailed | RegistryError | StorageError) else f"{type(exc).__name__}: {exc}"


def _import(
    row: ImageImport, importer: Importer, store: ObjectStore, registry: Registry, settings: Settings
) -> tuple[str, tuple[str, str, int] | None]:
    # The image checks at submit may have answered from the digest cache without asking this host, so the guard
    # against internal hosts runs again here, before the tool reaches it.
    registry.check_host(row.source_image)
    source = parse_reference(row.source_image).pinned(row.source_digest)
    target = target_ref(settings.compute_image_namespace, row.source_image, row.source_digest)
    importer.copy(source, target)
    # Machines pull the copy without a login. A new package on ghcr.io is private, and a machine rented for a job
    # it can't pull is paid for nothing: so ask for the copy the way a machine does.
    try:
        registry.image_size(target)
    except ImageUnavailable as exc:
        raise ImportFailed(
            f"{target} can't be pulled without a login ({exc}). An admin must make the package public."
        ) from None
    if not row.needs_sif:
        return target, None
    key = sif_key(row.source_digest)
    with tempfile.TemporaryDirectory(prefix="krater-sif-", dir=settings.compute_image_work_dir or None) as work:
        path = os.path.join(work, "image.sif")
        importer.build_sif(target, path)
        digest, size = hashlib.sha256(), 0
        with open(path, "rb") as file:
            while chunk := file.read(1 << 20):
                digest.update(chunk)
                size += len(chunk)
        try:
            store.upload_file(key, path)
        except StorageError as exc:
            raise ImportFailed(f"Krater couldn't store the image's SIF: {exc}") from exc
    return target, (key, digest.hexdigest(), size)


@dataclass
class ToolImporter:
    """`crane` and `apptainer` on the worker's host. The login is written to a private config folder for each call and
    passed to apptainer in its environment, never on a command line."""

    user: str
    token: str
    work_dir: str | None = None
    timeout: int = TOOL_TIMEOUT_SECONDS

    def copy(self, source: str, target: str) -> None:
        with tempfile.TemporaryDirectory(prefix="krater-crane-", dir=self.work_dir) as config:
            env = {**os.environ, "DOCKER_CONFIG": config}
            host = parse_reference(target).registry
            self._run(["crane", "auth", "login", host, "-u", self.user, "--password-stdin"], env, stdin=self.token)
            self._run(["crane", "copy", source, target], env)

    def build_sif(self, source: str, path: str) -> None:
        with tempfile.TemporaryDirectory(prefix="krater-apptainer-", dir=self.work_dir) as scratch:
            env = {
                **os.environ,
                "APPTAINER_DOCKER_USERNAME": self.user,
                "APPTAINER_DOCKER_PASSWORD": self.token,
                "APPTAINER_CACHEDIR": scratch,
                "APPTAINER_TMPDIR": scratch,
            }
            # The architecture of Krater's machines, not of the host that builds: a multi-platform image's digest
            # names every platform.
            self._run(["apptainer", "build", "--force", "--arch", "amd64", path, f"docker://{source}"], env)

    def _run(self, command: list[str], env: dict[str, str], *, stdin: str | None = None) -> None:
        name = " ".join(command[:2])
        try:
            done = subprocess.run(
                command,
                env=env,
                input=stdin,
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


def importer_for(settings: Settings) -> ToolImporter:
    return ToolImporter(
        user=settings.compute_image_registry_user,
        token=settings.compute_image_registry_token,
        work_dir=settings.compute_image_work_dir or None,
    )


@dataclass
class FakeImporter:
    """For tests: records what it copied and writes `sif` as the built file. `fail` makes every call refuse."""

    sif: bytes = b"SIF-fake"
    fail: str | None = None
    copies: list[tuple[str, str]] = field(default_factory=list)
    builds: list[str] = field(default_factory=list)

    def copy(self, source: str, target: str) -> None:
        if self.fail:
            raise ImportFailed(self.fail)
        self.copies.append((source, target))

    def build_sif(self, source: str, path: str) -> None:
        if self.fail:
            raise ImportFailed(self.fail)
        self.builds.append(source)
        with open(path, "wb") as file:
            file.write(self.sif)
