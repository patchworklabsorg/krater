"""Which SIF file a job runs, on a provider that runs SIF files (`ProviderInfo.runs_sif`), what a project's SIFs take in
storage, and what the worker does with one that came from outside: from a build machine
(`krater.compute.definition_build`) or from a member (`krater.compute.sif_upload`)."""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from functools import partial

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import ComputeJob, DefinitionBuild, DefinitionFile, ImageCopy, ImageImport, SifUpload
from krater.models.definition_file import BUILD_UPLOADED
from krater.models.sif_upload import SIF_UPLOADED
from krater.providers.types import OfferQuery
from krater.storage import ObjectStore, StorageError, StorageUnavailableError

logger = logging.getLogger(__name__)

#: The biggest SIF that Krater takes from outside.
MAX_BYTES = 20 * 1024**3
#: How a SIF starts (sylabs/sif `pkg/sif/sif.go`): a 32-byte launch script, the magic with its NUL, a 3-byte version
#: and a 3-byte architecture, where "02" is amd64.
_MAGIC, _MAGIC_AT, _ARCH_AT = b"SIF_MAGIC\x00", 32, 45
AMD64 = b"02\x00"
#: How much of the beginning `read_stored` keeps: all descriptors that a SIF may have are in it.
_HEAD_BYTES = 1 << 20

#: A SIF that the team made, not Krater: it is in no registry, and Krater can't make it again.
type OwnSif = DefinitionBuild | SifUpload


@dataclass(frozen=True)
class Sif:
    """A SIF in the store for job images, and the sha256 and size of exactly that file."""

    key: str
    sha256: str
    bytes: int


def for_job(job: ComputeJob) -> Sif | None:
    """`job`'s ready SIF. None for a job that runs its image as named, or while the SIF isn't ready."""
    found = source(job)
    if found is None or not found.ready:
        return None
    return Sif(key=found.sif_key, sha256=found.sif_sha256, bytes=found.sif_bytes)


def on_disk(query: OfferQuery, job: ComputeJob) -> OfferQuery:
    """`query` with what `job` needs on a machine's disk beside its own files."""
    found = source(job)
    return with_image(query, job.project_id, found if found is not None and found.ready else None)


def with_image(query: OfferQuery, project_id: uuid.UUID, image: OwnSif | ImageImport | None) -> OfferQuery:
    """`query` for a job of the project that runs `image`, a ready SIF. `None`: not known yet, so the most counts."""
    return replace(
        query,
        project_id=str(project_id),
        sif_sha256=image.sif_sha256 if image else None,
        sif_bytes=image.sif_bytes if image else None,
    )


def own(job: ComputeJob) -> OwnSif | None:
    """The team's own SIF that `job` runs: built from its definition file, or uploaded."""
    return job.definition_build or job.sif_upload


def source(job: ComputeJob) -> OwnSif | ImageImport | None:
    """The row of the SIF that `job` runs, ready or not: the team's own, or the one Krater builds from the job's image
    (`krater.compute.image_import`)."""
    return own(job) or job.image_import


def built(session: Session, project_id: uuid.UUID) -> list[int]:
    """The size of each SIF in storage that was built from a definition file of the project or uploaded by its team,
    with uploads that are still coming. They are under `images/`, so the listing of the project's files (`stored_usage`)
    doesn't have them. They count when somebody chooses to store more: a new build, or a member's upload. A running
    job's uploads never fail because of them (`runner_api._QuotaUsage`)."""

    def stored(model: type[OwnSif]) -> sa.ColumnElement[int]:
        # A file that was deleted keeps its size, and not its key (`krater.compute.image_cleanup`).
        return sa.case((model.sif_key.is_not(None), model.sif_bytes), else_=model.upload_bytes)

    builds, uploads = stored(DefinitionBuild), stored(SifUpload)
    found = sa.union_all(
        sa.select(builds).join(DefinitionFile).where(DefinitionFile.project_id == project_id, builds.is_not(None)),
        sa.select(uploads).where(SifUpload.project_id == project_id, uploads.is_not(None)),
    )
    return [int(each) for each in session.scalars(found)]


def imported(session: Session, project_id: uuid.UUID) -> list[int]:
    """The size of each SIF and each private copy (`krater.compute.image_copy`) that Krater made from an image of the
    project's jobs. In no quota: the team doesn't choose them. Copies share layers, so a layer counts once."""
    found = sa.select(ImageImport.sif_bytes).where(
        ImageImport.project_id == project_id, ImageImport.sif_key.is_not(None)
    )
    sizes = [int(each) for each in session.scalars(found)]
    seen: set[str] = set()
    copies = sa.select(ImageCopy).where(ImageCopy.project_id == project_id).order_by(ImageCopy.created_at)
    for copy in session.scalars(copies):
        if copy.ready:
            sizes.append(sum(size for digest, size in (copy.blobs or {}).items() if digest not in seen))
            seen.update(copy.blobs or {})
    return sizes


# -- The worker's side of a SIF from outside -----------------------------------------------------------------------


@dataclass(frozen=True)
class Stored:
    """What Krater read from a stored file, whatever whoever uploaded it said."""

    #: Why it is no SIF that Krater takes. None for one it does.
    problem: str | None
    sha256: str = ""
    bytes: int = 0
    #: Its beginning.
    head: bytes = b""


def read_stored(store: ObjectStore, key: str, expected: int | None) -> Stored:
    """Read all of the file at `key`, which should have `expected` bytes."""
    if store.head(key) is None:
        return Stored("The uploaded file isn't in storage.")
    head, digest, size = bytearray(), hashlib.sha256(), 0
    for chunk in store.iter_bytes(key):
        if len(head) < _HEAD_BYTES:
            head += chunk[: _HEAD_BYTES - len(head)]
        digest.update(chunk)
        size += len(chunk)
    problem = None
    if size != expected:
        problem = "The stored file has another size than the upload was for."
    elif head[_MAGIC_AT : _MAGIC_AT + len(_MAGIC)] != _MAGIC:
        problem = "The uploaded file isn't a SIF."
    elif head[_ARCH_AT : _ARCH_AT + len(AMD64)] != AMD64:
        problem = "The SIF isn't for amd64, which Krater's machines are."
    return Stored(problem, digest.hexdigest(), size, bytes(head))


def check_next[Row: DefinitionBuild | SifUpload](
    session: Session,
    store: ObjectStore,
    model: type[Row],
    *,
    key_for: Callable[[Row], str],
    finish: Callable[[Row, Stored], None],
    refuse: Callable[[Row, Stored, Callable[[int, int], bytes]], str | None] = lambda *_: None,
) -> Row | None:
    """Read one uploaded file, if any, and let `finish` make its row ready or failed: the oldest that storage gives.
    One it doesn't give stays for the next run, and the others don't wait for it; with none left, raises its
    `StorageError`. `refuse` may say why a file that is a SIF isn't taken all the same. It gets a function that reads
    the file's bytes at an offset, of a size over 0. No lock is held while it reads up to 20 GB, so a row that ended in
    the meantime stays ended. Commits."""
    uploaded = BUILD_UPLOADED if model is DefinitionBuild else SIF_UPLOADED
    waiting = session.scalars(
        sa.select(model)
        .where(model.state == uploaded)
        .order_by(model.created_at)
        .execution_options(populate_existing=True)
    ).all()
    files = [(row, key_for(row), row.upload_bytes) for row in waiting]
    session.commit()
    unread: StorageError | None = None
    for row, key, expected in files:
        try:
            stored = read_stored(store, key, expected)
            if stored.problem is None:
                stored = replace(stored, problem=refuse(row, stored, partial(_read, store, key)))
        except StorageError as exc:
            logger.warning("krater.sif: storage didn't give the file of %s", row)
            unread = exc
            continue
        session.refresh(row, with_for_update=True)
        if row.state != uploaded:
            session.rollback()
            return None
        finish(row, stored)
        session.commit()
        logger.info("krater.sif: checked %s", row)
        return row
    if unread is not None:
        raise unread
    return None


def _read(store: ObjectStore, key: str, at: int, size: int) -> bytes:
    found = store.read_range(key, at, size)
    if found is None or len(found) != size:
        raise StorageUnavailableError(f"could not read all of {key!r}")
    return found


def clean_up[Row: DefinitionBuild | SifUpload](
    session: Session, store: ObjectStore, model: type[Row], ended: Sequence[str], *, key_for: Callable[[Row], str]
) -> int:
    """Delete what the rows in an `ended` state left in storage. Returns how many it couldn't: each is on its own, so
    one that storage refuses doesn't keep the others, and is tried again at the next run. Commits."""
    left = sa.select(model).where(model.state.in_(ended), model.upload_bytes.is_not(None))
    ids = [row.id for row in session.scalars(left.order_by(model.created_at))]
    session.commit()
    refused = 0
    for row_id in ids:
        row = session.scalar(
            left.where(model.id == row_id).with_for_update(skip_locked=True).execution_options(populate_existing=True)
        )
        if row is None:
            continue
        key = key_for(row)
        try:
            if row.upload_id is not None:
                store.abort_multipart_upload(key, upload_id=row.upload_id)
            store.delete(key)
        except StorageError:
            session.rollback()
            refused += 1
            logger.warning("krater.sif: storage didn't delete what %s left", row_id)
            continue
        row.upload_id = row.upload_bytes = None
        session.commit()
    return refused
