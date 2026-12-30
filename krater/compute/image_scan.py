"""What an image's scan means for the jobs on it (docs/compute/images.md, "Scanning"), with
`KRATER_COMPUTE_IMAGE_SCANS` on. `krater.compute.image_scanner` does the looking.

An `ImageScan` belongs to one digest in one project, and every job on that digest uses it. No job starts on an image
with no finished scan, or with a finding that blocks (`blocks`) and that no admin allowed (`refusal`, asked by the
scheduler). A private copy needs a scan of every layer, since its machine gets them all (`done_at`). Images get their
scan in one of two ways:

- `ImageScans.source` and `.copy`, while Krater imports an image, before anything of it is ready. Each sees every
  layer, so a key that a later layer deletes is found. A blocked image fails its import (`Blocked`).
- `ImageScans.next`, for what is stored already: SIFs that the team made or uploaded, images from before the setting was
  on, and each image again after `RESCAN_AFTER`, since new vulnerabilities become known. That never touches a running
  job.

With image signing on (`krater.compute.image_signing`), a SIF that the team made is signed right after a scan that lets
jobs run on it, in the same try (`ImageScans._sign`): the signed bytes are the scanned ones, whatever the database says
about an earlier scan. A SIF that Krater built is signed as it is built, and never later (`image_import.build_again`).

Only the import worker scans, in the `image_import` task. No row is locked and no transaction is open during a scan.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater.compute import image_copy, image_signing, sif
from krater.compute.image_import import (
    MAX_ATTEMPTS,
    NO_ROOM_RETRY,
    RETRY_AFTER,
    TOOL_TIMEOUT_SECONDS,
    Blocked,
    ImportFailed,
    ImportStopped,
    checksum,
    require_disk,
    require_private,
    require_room,
    require_size,
)
from krater.compute.image_room import NoRoom, TooBig, room_for
from krater.compute.image_scanner import (
    PRIVATE_KEY,
    Findings,
    ScanFailed,
    Scanner,
    blob_path,
    require_config_size,
    scratch_bytes,
)
from krater.compute.image_signing import Signer, SignFailed
from krater.config import Settings, get_settings
from krater.models import (
    ComputeJob,
    DefinitionBuild,
    DefinitionFile,
    ImageCopy,
    ImageImport,
    ImageScan,
    Project,
    SifUpload,
)
from krater.models.compute_job import FINISHED_JOB_STATES
from krater.models.definition_file import BUILD_READY
from krater.models.image_import import IMPORT_READY
from krater.models.image_scan import BLOCKED_PRIVATE_KEY, BLOCKED_VULNERABILITY
from krater.models.sif_upload import SIF_READY
from krater.registry import MAX_MANIFEST_BYTES, Blob, Registry, parse_reference, platform_entry
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore

logger = logging.getLogger(__name__)

RESCAN_AFTER = timedelta(days=7)
#: At most one image is scanned again in this time, and only when nothing waits to be imported.
RESCAN_PAUSE = timedelta(hours=1)
#: After its last try, a stored image that can't be scanned is tried again this often.
FAILED_RETRY = timedelta(days=1)
#: How a refusal for vulnerabilities starts, in a job's reason and in the error of its import.
VULNERABLE = "The image has packages with known high or critical vulnerabilities that an update fixes"
#: How many findings a job's reason names.
NAMED = 3
#: How many findings a page lists: of those that stop jobs, of those that only warn but have a fix, and of the others.
LISTED_BLOCKING, LISTED_FIXABLE, LISTED_OTHERS = 500, 500, 50
#: Packages with nothing but the kernel's headers. Nothing runs them, and the machine has a kernel of its own.
KERNEL_HEADERS = re.compile(r"linux-libc-dev(-.*)?|linux(-\w+)*-headers(-.*)?|kernel(-\w+)*-(headers|devel)(-.*)?")

type Image = ImageCopy | ImageImport | sif.OwnSif
#: Named by its own sha256 (from before Krater signed it), and not by the image it was made from.
_OWN = (DefinitionBuild, SifUpload)


def digest_of(image: Image) -> str:
    return f"sha256:{image.team_sha256}" if isinstance(image, _OWN) else image.source_digest


def _project_id(image: Image) -> uuid.UUID:
    return image.definition.project_id if isinstance(image, DefinitionBuild) else image.project_id


def image_of(job: ComputeJob) -> Image | None:
    return sif.source(job) or job.image_copy


def find(session: Session, image: Image, *, lock: bool = False) -> ImageScan | None:
    """`image`'s scan, read afresh. `lock` holds off a rescan's result until the caller commits."""
    found = sa.select(ImageScan).where(ImageScan.project_id == _project_id(image), ImageScan.digest == digest_of(image))
    if lock:
        found = found.with_for_update(read=True)
    return session.scalar(found.execution_options(populate_existing=True))


def done_at(scan: ImageScan | None, image: Image) -> datetime | None:
    """When the last scan that says enough about `image` finished: for a copy, one that saw every layer."""
    if scan is None:
        return None
    return scan.layers_at if isinstance(image, ImageCopy) else scan.scanned_at


def blocks(found: dict) -> bool:
    """Whether a finding stops every job on its image. All others only warn. This is the one place that decides."""
    if "path" in found:  # a secret
        return found["type"] == PRIVATE_KEY  # not a `SAMPLE_KEY`
    return has_fix(found) and get_settings().compute_image_scans_block_fixable


def has_fix(found: dict) -> bool:
    """Whether an update of the image's packages would take the vulnerability away."""
    return bool(found["fixed"]) and not KERNEL_HEADERS.fullmatch(found["package"])


def keys(scan: ImageScan) -> list[dict]:
    """The private keys that block."""
    return [each for each in scan.secrets if blocks(each)]


def fixable(scan: ImageScan) -> list[dict]:
    """The vulnerabilities that block and that no admin allowed."""
    return [each for each in scan.vulnerabilities if blocks(each) and vulnerability_key(each) not in scan.allowed]


def vulnerability_key(found: dict) -> str:
    return f"{found['id']} {found['package']}"


def why_blocked(scan: ImageScan) -> str | None:
    """One of `BLOCKED_REASONS`, or `None` if jobs may run. From the findings, not from `scan.blocked`: that is what the
    settings said when it was written."""
    if keys(scan):
        return BLOCKED_PRIVATE_KEY
    return BLOCKED_VULNERABILITY if fixable(scan) else None


def judge(scan: ImageScan) -> None:
    scan.blocked = why_blocked(scan)


def try_again(session: Session, image: Image) -> None:
    """For a new job on `image`: forget the tries of a scan that never finished, or of a signature that is missing, as
    `image_import.request_row` does. Nothing is written for an image that has both."""
    scan = find(session, image)
    if scan is None or not scan.gave_up:
        return
    if done_at(scan, image) is not None and not image_signing.missing(image, get_settings()):
        return
    session.refresh(scan, with_for_update=True)
    if scan.gave_up:
        scan.gave_up, scan.attempts, scan.next_try_at = False, 0, None


def refusal(scan: ImageScan) -> str | None:
    """Why no job may start on the image, for its team; `None` if one may."""
    blocked = why_blocked(scan)
    if blocked == BLOCKED_PRIVATE_KEY:
        paths = [each["path"] for each in keys(scan)]
        return (
            f"The image holds {'a private key' if len(paths) == 1 else 'private keys'}: {_named(paths)}. A later build "
            "step that deletes the file isn't enough, since the layer before it still has it: build the image without "
            "the key. Make a new key, and give it to the job as a project secret."
        )
    if blocked == BLOCKED_VULNERABILITY:
        # One line for each package, since one update often fixes many.
        packages: dict[str, dict] = {}
        for each in fixable(scan):
            packages.setdefault(each["package"], each)
        said = [
            f"{each['package']} {each['installed']} (fixed in {each['fixed']}, {each['id']})"
            for each in packages.values()
        ]
        return f"{VULNERABLE}: {_named(said)}. Update them and push the image again, or ask an admin to allow this one."
    return None


def for_page(scan: ImageScan) -> dict:
    """What a page shows of `scan`: what stops jobs first, then what has a fix, and how much it leaves out."""
    stopping, warned = fixable(scan), [each for each in scan.vulnerabilities if not blocks(each)]
    with_fix, others = [each for each in warned if has_fix(each)], [each for each in warned if not has_fix(each)]
    allowed = [each for each in scan.vulnerabilities if blocks(each) and vulnerability_key(each) in scan.allowed]
    rows = [(each, "yes") for each in stopping[:LISTED_BLOCKING]]
    rows += [(each, "no") for each in with_fix[:LISTED_FIXABLE]]
    rows += ([(each, "allowed") for each in allowed] + [(each, "no") for each in others])[:LISTED_OTHERS]
    secrets = [each for each in scan.secrets if not blocks(each)]
    return {
        "blocked": why_blocked(scan),
        "private_keys": keys(scan)[:LISTED_BLOCKING],
        "secrets": secrets[:LISTED_OTHERS],
        "more_secrets": len(keys(scan)[LISTED_BLOCKING:]) + len(secrets[LISTED_OTHERS:]),
        "rows": rows,
        "stopping": len(stopping),
        "with_fix": len(with_fix),
        "more_rows": len(scan.vulnerabilities) - len(rows),
        "more_stopping": len(stopping[LISTED_BLOCKING:]),
        "left_out": scan.left_out,
    }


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
    #: Signs the teams' own SIFs that have no signature that counts. None: signing is off, or this worker can't.
    signer: Signer | None = None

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
        """Raise `Blocked` unless jobs may run on `image`. A result that isn't old, and that saw every layer, is used
        again."""
        known = find(self.session, image)
        self.session.commit()
        if known is None or known.layers_at is None or self.clock() - known.layers_at >= RESCAN_AFTER:
            known = self._record(image, scan())
        why = refusal(known)
        if why is not None:
            raise Blocked(why)
        if known.blocked is not None:  # from when the setting was stricter
            self.session.refresh(known, with_for_update=True)
            judge(known)
            self.session.commit()

    def blocks(self, row: ImageCopy | ImageImport) -> bool:
        scan = find(self.session, row)
        return scan is not None and why_blocked(scan) is not None

    # -- What is stored already ------------------------------------------------------------------------------------

    def next(self, *, idle: bool, prepare: Callable[[], None] = lambda: None) -> ImageScan | None:
        """Scan one stored image, or sign it, if one needs it: the first that a job waits for, or, when the worker is
        `idle`, the one whose last try is the oldest. Returns its row, with `gave_up` once its last try failed."""
        image = _next(self.session, idle=idle, now=self.clock(), unsigned=self._unsigned)
        self.session.commit()
        if image is None:
            return None
        prepare()
        scan = _row(self.session, image, now=self.clock())
        scan.tried_at = self.clock()
        if scan.gave_up:  # the daily try: it is the last one again, so new jobs wait for it
            scan.gave_up, scan.attempts = False, MAX_ATTEMPTS - 1
        if scan.attempts >= MAX_ATTEMPTS:
            scan.error = "The scan stopped before it finished, every time it was tried."
            self._give_up(scan)
            return scan
        # Now, so that a try that never finishes (no memory left) counts, and has its wait. Only a try that ended gives
        # up: jobs still wait while the last one runs.
        scan.attempts += 1
        scan.next_try_at = scan.tried_at + RETRY_AFTER[min(scan.attempts, len(RETRY_AFTER)) - 1]
        self.session.commit()
        try:
            findings = self._stored(image)
        except Exception as exc:
            return self._failed(scan, exc)
        unsigned = self._unsigned(image)  # then the tries go on until it is signed
        scan = self._record(image, findings, every_layer=not isinstance(image, ImageImport), ended=not unsigned)
        if not unsigned:
            return scan
        if refusal(scan) is None:
            try:
                self._sign(image)
            except Exception as exc:
                return self._failed(scan, exc)
        _end_tries(scan)
        self.session.commit()
        return scan

    def _failed(self, scan: ImageScan, exc: Exception) -> ImageScan | None:
        """Note a try that failed with `exc`. Returns what `next` does."""
        if isinstance(exc, ImportStopped | NoRoom):  # not the image's fault
            self.session.rollback()
            scan.attempts -= 1
            scan.next_try_at = self.clock() + NO_ROOM_RETRY
            if isinstance(exc, NoRoom):
                logger.warning("krater.image_scan: no room for %s", scan.id)
                scan.no_room, scan.error = True, str(exc)
            self.session.commit()
            return None
        logger.warning("krater.image_scan: %s, try %d failed (%s)", scan.id, scan.attempts, type(exc).__name__)
        self.session.rollback()
        scan.no_room = False
        scan.error = str(exc) if isinstance(exc, ScanFailed | TooBig | SignFailed) else type(exc).__name__
        if isinstance(exc, TooBig) or scan.attempts >= MAX_ATTEMPTS:
            self._give_up(scan)
        self.session.commit()
        return scan

    def _give_up(self, scan: ImageScan) -> None:
        scan.gave_up, scan.no_room, scan.next_try_at = True, False, self.clock() + FAILED_RETRY
        self.session.commit()

    def is_news(self, scan: ImageScan) -> bool:
        """Whether an admin must hear of `scan`: it gave up, and not for what they were told last time."""
        if not scan.gave_up or scan.reported == scan.error:
            return False
        scan.reported = scan.error
        self.session.commit()
        return True

    def _stored(self, image: Image) -> Findings:
        if isinstance(image, ImageCopy):
            manifest = self._manifest(image, image.source_digest)
            entry = platform_entry(manifest)
            if entry is not None:
                manifest = self._manifest(image, entry["digest"])
            return self._layers(manifest, self._stored_blob(image))
        with self._folder(image.sif_bytes) as folder:
            path = os.path.join(folder, "image.sif")
            self._download_sif(image, path)
            return self.scanner.scan_sif(path)

    def _download_sif(self, image: ImageImport | sif.OwnSif, path: str) -> None:
        if self._download(image.sif_key, path) != image.sif_sha256:
            raise ScanFailed("The stored SIF isn't the file that Krater checked.")

    # -- Signing ---------------------------------------------------------------------------------------------------

    def _unsigned(self, image: Image) -> bool:
        return self.signer is not None and isinstance(image, _OWN) and image_signing.missing(image, self.settings)

    def _sign(self, image: sif.OwnSif) -> None:
        """Sign the stored SIF of `image`, which was just scanned. The signed file is a new one under a key of its own,
        since a machine may be downloading the old one, which `image_cleanup` deletes later."""
        # Here, because they import the services, and those import this module.
        from krater.compute import definition_build, sif_upload

        was = image.sif_key
        # The file is read again, because its scan uses it up. Both times it must have the same sha256.
        with self._folder(image.sif_bytes, scratch=False) as folder:
            path = os.path.join(folder, "image.sif")
            self._download_sif(image, path)
            self.signer.sign(path)
            sha256, size = checksum(path)
            if isinstance(image, DefinitionBuild):
                key = definition_build.signed_key(image, sha256)
            else:
                key = sif_upload.signed_key(image, sha256)
            require_private(self.store)
            require_room(self.session, room_for(self.settings), size)
            self._going()
            self.store.upload_file(key, path)
        if isinstance(image, DefinitionBuild):
            definition_build.lock_project(self.session, image.definition.project_id)
        self.session.refresh(image, with_for_update=True)
        if not image.ready or image.sif_key != was:
            self.session.rollback()  # it ended meanwhile: the cleanup finds the new file, which no row names
            return
        # `image_cleanup` takes this lock too, and before it the file belonged to no row.
        if self.store.head(key) is None:
            raise ImportFailed("The signed SIF isn't in the storage any more.")
        image.unsigned_sha256 = image.team_sha256
        image.sif_key, image.sif_sha256, image.sif_bytes = key, sha256, size
        image.signing_key, image.signed_sha256 = self.signer.key_id, sha256
        self.session.commit()
        logger.info("krater.image_scan: signed %s", image)

    def _manifest(self, copy: ImageCopy, digest: str) -> dict:
        body = self.store.read_prefix(image_copy.blob_key(copy.project_id, digest), MAX_MANIFEST_BYTES)
        return json.loads(body or b"{}")

    # -- Both ------------------------------------------------------------------------------------------------------

    def _layers(self, manifest: dict, fetch: Callable[[Blob, str], None]) -> Findings:
        """Scan the image of `manifest`. All its layers are on the worker's disk at once, compressed."""
        if not isinstance(manifest.get("config"), dict) or not isinstance(manifest.get("layers"), list):
            raise ScanFailed("The image's manifest has no layers that Krater can scan.")
        require_config_size(manifest["config"]["size"])
        blobs = {Blob(each["digest"], each["size"]) for each in [manifest["config"], *manifest["layers"]]}
        with self._folder(sum(blob.size for blob in blobs)) as folder:
            os.makedirs(os.path.dirname(blob_path(folder, "")))
            for blob in blobs:
                fetch(blob, blob_path(folder, blob.digest))
            return self.scanner.scan_layers(folder, manifest)

    def _record(self, image: Image, findings: Findings, *, every_layer: bool = True, ended: bool = True) -> ImageScan:
        """Store a finished scan. One that didn't see every layer adds to the secrets that an earlier one found. Not
        `ended`: the image needs more of this try."""
        scan = _row(self.session, image, now=self.clock())
        was, could_run = scan.blocked, scan.scanned_at is not None or _used(self.session, image)
        kept = [] if every_layer else [each for each in scan.secrets if each not in findings.secrets]
        scan.secrets, scan.vulnerabilities = [*findings.secrets, *kept], findings.vulnerabilities
        scan.scanned_at, scan.scanner, scan.left_out = self.clock(), findings.scanner, findings.left_out
        if every_layer:
            scan.layers_at = scan.scanned_at
        if ended:
            _end_tries(scan)
        judge(scan)
        if could_run and scan.blocked != was and (was is None or scan.blocked == BLOCKED_PRIVATE_KEY):
            scan.blocked_later_at = scan.scanned_at
        logger.info("krater.image_scan: %s scanned, blocked: %s", scan.id, scan.blocked)
        self.session.commit()
        return scan

    @contextlib.contextmanager
    def _folder(self, size: int, *, scratch: bool = True) -> Iterator[str]:
        """A folder for an image of `size` bytes, and with `scratch` what its scan needs. A disk that fills up meanwhile
        is `NoRoom` too."""
        most = self.settings.compute_image_work_max_gb * 10**9
        require_disk(size + (min(scratch_bytes(size), most) if scratch else 0), self.settings)
        try:
            with tempfile.TemporaryDirectory(
                prefix="krater-scan-", dir=self.settings.compute_image_work_dir or None
            ) as folder:
                yield folder
        except OSError as exc:
            if exc.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            raise NoRoom("The disk of the worker that imports images filled up during a scan.") from None

    def _stored_blob(self, copy: ImageCopy) -> Callable[[Blob, str], None]:
        return lambda blob, path: self._download(image_copy.blob_key(copy.project_id, blob.digest), path)

    def _download(self, key: str, path: str) -> str:
        """Returns the sha256 of what the storage gave."""
        digest = hashlib.sha256()
        with open(path, "wb") as file:
            for chunk in self.store.iter_bytes(key):
                self._going()
                digest.update(chunk)
                file.write(chunk)
        return digest.hexdigest()

    def _going(self) -> None:
        if self.should_stop():
            raise ImportStopped


def _end_tries(scan: ImageScan) -> None:
    scan.attempts, scan.next_try_at, scan.gave_up, scan.no_room = 0, None, False, False
    scan.error = scan.reported = None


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


_PROJECT_OF_BUILD = (
    sa.select(DefinitionFile.project_id).where(DefinitionFile.id == DefinitionBuild.definition_id).scalar_subquery()
)
#: The kinds of stored image, with the job's column for each. A copy goes first: it has every layer.
_MODELS = (
    (ImageCopy, ComputeJob.image_copy_id, ImageCopy.state == IMPORT_READY, ImageCopy.project_id),
    (ImageImport, ComputeJob.image_import_id, ImageImport.state == IMPORT_READY, ImageImport.project_id),
    (DefinitionBuild, ComputeJob.definition_build_id, DefinitionBuild.state == BUILD_READY, _PROJECT_OF_BUILD),
    (SifUpload, ComputeJob.sif_upload_id, SifUpload.state == SIF_READY, SifUpload.project_id),
)


def _used(session: Session, image: Image) -> bool:
    """Whether a job on `image`'s digest ever had a machine, from a copy or a SIF."""
    digest = digest_of(image)
    same = sa.or_(
        ComputeJob.image_copy.has(ImageCopy.source_digest == digest),
        ComputeJob.image_import.has(ImageImport.source_digest == digest),
        ComputeJob.definition_build.has(DefinitionBuild.team_sha256 == digest.removeprefix("sha256:")),
        ComputeJob.sif_upload.has(SifUpload.team_sha256 == digest.removeprefix("sha256:")),
    )
    ran = sa.exists().where(ComputeJob.project_id == _project_id(image), ComputeJob.attempts > 0, same)
    return bool(session.scalar(sa.select(ran)))


def _next(session: Session, *, idle: bool, now: datetime, unsigned: Callable[[Image], bool]) -> Image | None:
    """Of the stored images of projects that can run jobs. A digest is looked at once, by its copy if it has one, and a
    job on any image of the digest waits for that. But a copy that nobody waits for, and whose scan failed or had no
    room, holds up no SIF: the job's own image goes then. Each `unsigned` SIF that its scan lets jobs run on is there
    for itself: two rows may have one digest, and each has its own file to sign."""
    unfinished = ComputeJob.state.not_in(FINISHED_JOB_STATES)
    columns = (ImageScan.scanned_at, ImageScan.layers_at, ImageScan.tried_at, ImageScan.next_try_at)
    columns += (ImageScan.attempts, ImageScan.no_room)
    scans = {
        (scan.project_id, scan.digest): scan
        for scan in session.execute(sa.select(ImageScan.project_id, ImageScan.digest, *columns))
    }
    images: dict[tuple[uuid.UUID, str], Image] = {}
    waited_for: dict[tuple[uuid.UUID, str], Image] = {}
    to_sign: list[tuple[tuple[uuid.UUID, str], Image, bool]] = []
    for model, column, ready, project_id in _MODELS:
        wanted = sa.exists().where(column == model.id, unfinished)
        for image, waits in session.execute(
            sa.select(model, wanted)
            .join(Project, Project.id == project_id)
            .where(ready, Project.status.in_(LAUNCHABLE_STATUSES))
            .order_by(model.created_at)
        ):
            key = (_project_id(image), digest_of(image))
            images.setdefault(key, image)
            if waits:
                waited_for.setdefault(key, image)
            if unsigned(image):
                to_sign.append((key, image, waits))
    # By the last try, not by the last scan: an image that can never be scanned mustn't be first each time.
    never = datetime.min.replace(tzinfo=UTC)
    waiting: list[tuple[datetime, Image]] = []
    due: list[tuple[datetime, Image]] = []
    for key, image in images.items():
        scan = scans.get(key)
        if scan is not None and scan.next_try_at is not None and scan.next_try_at > now:
            continue
        last, tried = done_at(scan, image), scan.tried_at if scan is not None else None
        if key in waited_for and done_at(scan, waited_for[key]) is None:
            goes = waited_for[key] if scan is not None and (scan.attempts or scan.no_room) else image
            waiting.append((tried or never, goes))
        elif last is None or now - last >= RESCAN_AFTER:
            due.append((tried or last or never, image))
    for key, image, waits in to_sign:
        scan = scans.get(key)
        if done_at(scan, image) is None:
            continue  # its scan comes first
        if (scan.next_try_at is None or scan.next_try_at <= now) and refusal(find(session, image)) is None:
            (waiting if waits else due).append((scan.tried_at or never, image))
    if waiting:
        return min(waiting, key=lambda each: each[0])[1]
    # A try with no room did next to nothing.
    tries = [scan.tried_at for scan in scans.values() if scan.tried_at is not None and not scan.no_room]
    recent = any(now - at < RESCAN_PAUSE for at in tries)
    if not idle or recent or not due:
        return None
    return min(due, key=lambda each: each[0])[1]
