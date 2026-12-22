"""What an image's scan means for the jobs on it (docs/compute/images.md, "Scanning"), with
`KRATER_COMPUTE_IMAGE_SCANS` on. `krater.compute.image_scanner` does the looking.

An `ImageScan` belongs to one digest in one project, and every job on that digest uses it. No job starts on an image
with no finished scan, with a private key, or with a high or critical vulnerability that an update fixes and no admin
allowed (`refusal`, asked by the scheduler). Images get their scan in one of two ways:

- `ImageScans.source` and `.copy`, while Krater imports an image, before anything of it is ready. Each sees every
  layer, so a key that a later layer deletes is found. A blocked image fails its import (`Blocked`).
- `ImageScans.next`, for what is stored already: SIFs built from definition files, images from before the setting was
  on, and each image again after `RESCAN_AFTER`, since new vulnerabilities become known. That never touches a running
  job.

Only the import worker scans, in the `image_import` task. No row is locked and no transaction is open during a scan.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.compute import image_copy
from krater.compute.image_import import (
    MAX_ATTEMPTS,
    NO_ROOM_RETRY,
    RETRY_AFTER,
    TOOL_TIMEOUT_SECONDS,
    Blocked,
    ImportStopped,
    require_disk,
    require_size,
)
from krater.compute.image_room import NoRoom
from krater.compute.image_scanner import PRIVATE_KEY, Findings, ScanFailed, Scanner, blob_path
from krater.config import Settings
from krater.models import ComputeJob, DefinitionBuild, DefinitionFile, ImageCopy, ImageImport, ImageScan, Project
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.definition_file import BUILD_READY
from krater.models.image_import import IMPORT_READY
from krater.models.image_scan import BLOCKED_PRIVATE_KEY, BLOCKED_VULNERABILITY
from krater.registry import MAX_MANIFEST_BYTES, Blob, Registry, parse_reference, platform_entry
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore

logger = logging.getLogger(__name__)

RESCAN_AFTER = timedelta(days=7)
#: At most one image is scanned again in this time, and only when nothing waits to be imported.
RESCAN_PAUSE = timedelta(hours=1)
#: After its last try, a stored image that can't be scanned is tried again this often.
FAILED_RETRY = timedelta(days=1)
#: How many findings a job's reason names.
NAMED = 3

type Image = ImageCopy | ImageImport | DefinitionBuild


def digest_of(image: Image) -> str:
    return f"sha256:{image.sif_sha256}" if isinstance(image, DefinitionBuild) else image.source_digest


def _project_id(image: Image) -> uuid.UUID:
    return image.definition.project_id if isinstance(image, DefinitionBuild) else image.project_id


def image_of(job: ComputeJob) -> Image | None:
    return job.definition_build or job.image_import or job.image_copy


def find(session: Session, image: Image, *, lock: bool = False) -> ImageScan | None:
    """`image`'s scan, read afresh. `lock` holds off a rescan's result until the caller commits."""
    found = sa.select(ImageScan).where(ImageScan.project_id == _project_id(image), ImageScan.digest == digest_of(image))
    if lock:
        found = found.with_for_update(read=True)
    return session.scalar(found.execution_options(populate_existing=True))


def fixable(scan: ImageScan) -> list[dict]:
    """The vulnerabilities that block: an update fixes them, and no admin allowed them."""
    return [each for each in scan.vulnerabilities if each["fixed"] and vulnerability_key(each) not in scan.allowed]


def vulnerability_key(found: dict) -> str:
    return f"{found['id']} {found['package']}"


def judge(scan: ImageScan) -> None:
    if any(each["type"] == PRIVATE_KEY for each in scan.secrets):
        scan.blocked = BLOCKED_PRIVATE_KEY
    else:
        scan.blocked = BLOCKED_VULNERABILITY if fixable(scan) else None


def refusal(scan: ImageScan) -> str | None:
    """Why no job may start on the image, for its team; `None` if one may."""
    if scan.blocked == BLOCKED_PRIVATE_KEY:
        keys = [each for each in scan.secrets if each["type"] == PRIVATE_KEY]
        return (
            f"The image holds {'a private key' if len(keys) == 1 else 'private keys'}: "
            f"{_named([each['path'] for each in keys])}. A later build step that deletes the file isn't enough, since "
            "the layer before it still has it: build the image without the key. Make a new key, and give it to the "
            "job as a project secret (krater secrets set)."
        )
    if scan.blocked == BLOCKED_VULNERABILITY:
        # One line for each package, since one update often fixes many.
        packages: dict[str, dict] = {}
        for each in fixable(scan):
            packages.setdefault(each["package"], each)
        said = [
            f"{each['package']} {each['installed']} (fixed in {each['fixed']}, {each['id']})"
            for each in packages.values()
        ]
        return (
            f"The image has packages with known high or critical vulnerabilities that an update fixes: {_named(said)}. "
            "Update them and push the image again."
        )
    return None


def _named(items: list[str]) -> str:
    more = f", and {len(items) - NAMED} more" if len(items) > NAMED else ""
    return ", ".join(items[:NAMED]) + more


@dataclass
class ImageScans:
    """The import worker's scans, in one run of its task."""

    session: Session
    scanner: Scanner
    store: ObjectStore
    registry: Registry
    settings: Settings
    clock: Callable[[], datetime]
    should_stop: Callable[[], bool] = lambda: False

    # -- While an image is imported --------------------------------------------------------------------------------

    def source(self, row: ImageImport) -> str:
        """Before a SIF is built: scan the layers of its Docker image, which the SIF won't have. Returns the exact image
        to build from: a tool that picks from the index itself could pick another amd64 image than the scanned one."""
        ref = parse_reference(row.source_image)
        image = self.registry.pull_manifests(ref.pinned(row.source_digest))
        pinned = ref.pinned(image.platform.digest)
        require_size(sum(blob.size for blob in image.blobs), self.settings)
        deadline = time.monotonic() + TOOL_TIMEOUT_SECONDS

        def fetch(blob: Blob, path: str) -> None:
            self.registry.download_blob(pinned, blob, path, deadline=deadline, going=self._going)

        self._require_clean(row, lambda: self._layers(json.loads(image.platform.body), fetch))
        return pinned

    def copy(self, row: ImageCopy, manifest: bytes) -> None:
        """Once a copy's layers are stored, and before it is ready."""
        self._require_clean(row, lambda: self._layers(json.loads(manifest), self._stored_blob(row)))

    def _require_clean(self, image: Image, scan: Callable[[], Findings]) -> None:
        """Raise `Blocked` unless jobs may run on `image`. A result that isn't old is used again."""
        known = find(self.session, image)
        self.session.commit()
        if known is None or known.scanned_at is None or self.clock() - known.scanned_at >= RESCAN_AFTER:
            known = self._record(image, scan())
        why = refusal(known)
        if why is not None:
            raise Blocked(why)

    def blocks(self, row: ImageCopy | ImageImport) -> bool:
        scan = find(self.session, row)
        return scan is not None and scan.blocked is not None

    # -- What is stored already ------------------------------------------------------------------------------------

    def next(self, *, idle: bool, prepare: Callable[[], None] = lambda: None) -> ImageScan | None:
        """Scan one stored image, if one needs it: the first that a job waits for, or, when the worker is `idle`, the
        one whose last scan is the oldest. Returns its row, with `attempts` over 0 if the scan failed."""
        image = _next(self.session, idle=idle, now=self.clock())
        self.session.commit()
        if image is None:
            return None
        prepare()
        scan = _row(self.session, image, now=self.clock())
        scan.attempts += 1
        scan.tried_at = self.clock()
        # Now, so that a try that never finishes (no memory left) counts, and has its wait.
        last = scan.attempts >= MAX_ATTEMPTS
        scan.next_try_at = scan.tried_at + (FAILED_RETRY if last else RETRY_AFTER[scan.attempts - 1])
        self.session.commit()
        try:
            findings = self._stored(image)
        except (ImportStopped, NoRoom):  # not the image's fault
            scan.attempts -= 1
            scan.next_try_at = self.clock() + NO_ROOM_RETRY
            self.session.commit()
            return None
        except Exception as exc:
            logger.warning("krater.image_scan: %s, try %d failed (%s)", scan.id, scan.attempts, type(exc).__name__)
            self.session.rollback()
            return scan
        return self._record(image, findings, every_layer=not isinstance(image, ImageImport))

    def _stored(self, image: Image) -> Findings:
        if isinstance(image, ImageCopy):
            manifest = self._manifest(image, image.source_digest)
            entry = platform_entry(manifest)
            if entry is not None:
                manifest = self._manifest(image, entry["digest"])
            return self._layers(manifest, self._stored_blob(image))
        require_disk(image.sif_bytes, self.settings)
        with self._folder() as folder:
            path = os.path.join(folder, "image.sif")
            self._download(image.sif_key, path)
            return self.scanner.scan_sif(path)

    def _manifest(self, copy: ImageCopy, digest: str) -> dict:
        body = self.store.read_prefix(image_copy.blob_key(copy.project_id, digest), MAX_MANIFEST_BYTES)
        return json.loads(body or b"{}")

    # -- Both ------------------------------------------------------------------------------------------------------

    def _layers(self, manifest: dict, fetch: Callable[[Blob, str], None]) -> Findings:
        """Scan the image of `manifest`. All its layers are on the worker's disk at once, compressed."""
        if not isinstance(manifest.get("config"), dict) or not isinstance(manifest.get("layers"), list):
            raise ScanFailed("The image's manifest has no layers that Krater can scan.")
        blobs = {Blob(each["digest"], each["size"]) for each in [manifest["config"], *manifest["layers"]]}
        require_disk(sum(blob.size for blob in blobs), self.settings)
        with self._folder() as folder:
            os.makedirs(os.path.dirname(blob_path(folder, "")))
            for blob in blobs:
                fetch(blob, blob_path(folder, blob.digest))
            return self.scanner.scan_layers(folder, manifest)

    def _record(self, image: Image, findings: Findings, *, every_layer: bool = True) -> ImageScan:
        """Store a finished scan. One that didn't see every layer adds to the secrets that an earlier one found."""
        scan = _row(self.session, image, now=self.clock())
        was_free = scan.scanned_at is not None and scan.blocked is None
        kept = [] if every_layer else [each for each in scan.secrets if each not in findings.secrets]
        scan.secrets, scan.vulnerabilities = [*findings.secrets, *kept], findings.vulnerabilities
        scan.scanned_at, scan.scanner = self.clock(), findings.scanner
        scan.attempts, scan.next_try_at = 0, None
        judge(scan)
        if was_free and scan.blocked is not None:
            scan.blocked_later_at = scan.scanned_at
        logger.info("krater.image_scan: %s scanned, blocked: %s", scan.id, scan.blocked)
        self.session.commit()
        return scan

    def _folder(self) -> tempfile.TemporaryDirectory[str]:
        return tempfile.TemporaryDirectory(prefix="krater-scan-", dir=self.settings.compute_image_work_dir or None)

    def _stored_blob(self, copy: ImageCopy) -> Callable[[Blob, str], None]:
        return lambda blob, path: self._download(image_copy.blob_key(copy.project_id, blob.digest), path)

    def _download(self, key: str, path: str) -> None:
        with open(path, "wb") as file:
            for chunk in self.store.iter_bytes(key):
                self._going()
                file.write(chunk)

    def _going(self) -> None:
        if self.should_stop():
            raise ImportStopped


def _row(session: Session, image: Image, *, now: datetime) -> ImageScan:
    """`image`'s row, made if there is none, locked."""
    project_id, digest = _project_id(image), digest_of(image)
    session.execute(
        insert(ImageScan)
        .values(project_id=project_id, digest=digest, created_at=now)
        .on_conflict_do_nothing(index_elements=["project_id", "digest"])
    )
    return session.scalars(
        sa.select(ImageScan)
        .where(ImageScan.project_id == project_id, ImageScan.digest == digest)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def _next(session: Session, *, idle: bool, now: datetime) -> Image | None:
    """The stored images of projects that can run jobs. A copy goes before a SIF of the same digest: it has every
    layer."""
    unfinished = ComputeJob.state.not_in(FINISHED_JOB_STATES)
    found: list[tuple[bool, datetime | None, Image]] = []
    seen: set[tuple[uuid.UUID, str]] = set()
    columns = (ImageScan.project_id, ImageScan.digest, ImageScan.scanned_at, ImageScan.tried_at, ImageScan.next_try_at)
    scans = {(scan.project_id, scan.digest): scan for scan in session.execute(sa.select(*columns))}
    for model, column, ready, project_id in (
        (ImageCopy, ComputeJob.image_copy_id, ImageCopy.state == IMPORT_READY, ImageCopy.project_id),
        (ImageImport, ComputeJob.image_import_id, ImageImport.state == IMPORT_READY, ImageImport.project_id),
        (
            DefinitionBuild,
            ComputeJob.definition_build_id,
            DefinitionBuild.state == BUILD_READY,
            sa.select(DefinitionFile.project_id)
            .where(DefinitionFile.id == DefinitionBuild.definition_id)
            .scalar_subquery(),
        ),
    ):
        wanted = sa.exists().where(column == model.id, unfinished)
        for image, waited_for in session.execute(
            sa.select(model, wanted)
            .join(Project, Project.id == project_id)
            .where(ready, Project.status.in_(LAUNCHABLE_STATUSES))
            .order_by(model.created_at)
        ):
            key = (_project_id(image), digest_of(image))
            scan = scans.get(key)
            if key in seen or (scan is not None and scan.next_try_at is not None and scan.next_try_at > now):
                continue
            seen.add(key)
            found.append((waited_for, scan.scanned_at if scan is not None else None, image))
    for waited_for, scanned_at, image in found:
        if waited_for and scanned_at is None:
            return image
    recent = any(scan.tried_at is not None and now - scan.tried_at < RESCAN_PAUSE for scan in scans.values())
    due = [each for each in found if each[1] is None or now - each[1] >= RESCAN_AFTER]
    if not idle or recent or not due:
        return None
    return min(due, key=lambda each: (each[1] is not None, each[1] or now))[2]
