"""Signed SIFs (`krater.compute.image_signing`): with a key in the settings, no job starts on a SIF without a signature
that counts, however the SIF came to be. Real Apptainer signs in `python -m krater.compute.check_imports` and
verifies in `runner/test-sandbox.sh`."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from datetime import timedelta

import pytest
import sqlalchemy as sa

from krater import signing_keys
from krater.compute import image_cleanup, image_import, image_scan, image_signing, sif_upload
from krater.compute.image_import import ApptainerBuilder, NotReady
from krater.compute.image_room import NoRoom
from krater.compute.image_scanner import FakeScanner, Findings, sif_layout
from krater.compute.image_signing import FakeSigner, SignFailed
from krater.config import get_settings
from krater.models import ComputeJobState, ImageScan, PartnerAssignment, PartnerMachine
from krater.models.image_import import IMPORT_PENDING
from krater.models.sif_upload import SIF_FAILED
from tests.compute import test_definition_build as definitions
from tests.compute import test_sif_upload as uploads
from tests.compute.scan_tools import layer, tar
from tests.compute.scan_tools import sif as make_sif
from tests.compute.test_image_import import _events, _submit
from tests.compute.test_image_import import imports_on as imports_on
from tests.compute.test_image_import import registry as registry
from tests.compute.test_image_import import sif_cloud as sif_cloud
from tests.compute.test_image_scan import DAY, SECRET_FOUND, Worker, _started, publish
from tests.compute.test_image_scan import fake as fake
from tests.compute.test_scheduler import NOW
from tests.test_signing_keys import KEY, make_key

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the import worker's tools are Linux")

OLD = make_key()
KEY_ID, OLD_ID = signing_keys.key_id(KEY), signing_keys.key_id(OLD)
SIF = uploads.SIF


@pytest.fixture(autouse=True)
def on(imports_on, sif_cloud, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans", True)
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)


class SigningWorker(Worker):
    """An import worker with a `FakeSigner`. `keys` changes the settings, and with them the key that it signs with."""

    def __init__(self, session, registry, work, monkeypatch) -> None:
        super().__init__(session, registry, work, FakeScanner())
        self.monkeypatch = monkeypatch
        self.signer: FakeSigner | None = None

    def keys(self, *keys: str) -> None:
        self.settings = self.settings.model_copy(update={"compute_image_signing_keys": list(keys)})
        self.monkeypatch.setattr(get_settings(), "compute_image_signing_keys", list(keys))
        self.signer = FakeSigner(signing_keys.key_id(keys[0])) if keys else None

    @property
    def scans(self) -> image_scan.ImageScans:
        scans = super().scans
        scans.signer = self.signer
        return scans

    def build(self, *, scan: bool = True):
        return image_import.run_next(
            self.session, self.builder, self.store, self.registry, self.settings, clock=lambda: self.now,
            prepare=self._prepare, scan=self.scans.source if scan else None, signer=self.signer,
        )  # fmt: skip


@pytest.fixture
def worker(db_session, registry, tmp_path, monkeypatch) -> SigningWorker:
    publish(registry, [layer(a=b"x")])
    worker = SigningWorker(db_session, registry, tmp_path, monkeypatch)
    worker.keys(KEY)
    return worker


@pytest.fixture
def allowed(db_session, admin, project):
    sif_upload.allow(db_session, admin, project, True, reason="They build it in their own lab.")
    return project


@pytest.fixture(params=["upload", "definition"])
def own(request, db_session, member, admin, allowed, worker):
    """A SIF that the team made, stored and checked, and what submits a job on it."""
    if request.param == "upload":
        image = uploads._ready(db_session, member, allowed, worker.store)
        return image, lambda **rest: uploads._submit(db_session, member, allowed, image, **rest)
    definition = definitions._approved(db_session, member, admin, allowed)
    builder = definitions.FakeDefinitionBuilder()
    image = definitions._ready(db_session, admin, definition, worker.store, builder, content=SIF)
    return image, lambda **rest: definitions._submit(db_session, member, allowed, definition, **rest)


def _stored(worker, image) -> bytes:
    return b"".join(worker.store.iter_bytes(image.sif_key))


def _files(worker) -> set[str]:
    return {each.key for each in worker.store.list_prefix("")}


def _signed(content: bytes, key_id: str = KEY_ID) -> bytes:
    return content + b"|signed by " + key_id.encode()


def _check(worker, image, content: bytes = SIF, key_id: str = KEY_ID) -> None:
    """The stored file is `content` with a signature, and the row says so."""
    body = _stored(worker, image)
    assert body == _signed(content, key_id)
    assert (image.signed_by, image.sif_sha256, image.sif_bytes) == (key_id, hashlib.sha256(body).hexdigest(), len(body))


# -- An import from a Docker image ---------------------------------------------------------------------------------


def test_an_import_is_signed_before_it_is_hashed_and_stored(
    db_session, member, project, registry, worker, fake
) -> None:
    job = _submit(db_session, member, project, registry)
    row = worker.build()
    _check(worker, row, worker.builder.sif)
    assert row.sif_key == image_import.sif_key(project.id, row.source_digest, row.sif_sha256)
    assert _files(worker) == {row.sif_key}  # the unsigned file was never there
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_an_import_that_cant_be_signed_is_a_failed_try(db_session, member, project, registry, worker) -> None:
    _submit(db_session, member, project, registry)
    worker.signer.fail = SignFailed("Signing the SIF failed with exit code 255.")
    row = worker.build()
    assert (row.state, row.attempts, row.signed_by) == (IMPORT_PENDING, 1, None)
    assert "exit code 255" in row.error and _files(worker) == set()


@pytest.mark.parametrize("was", ["off", "a removed key"])
def test_an_import_without_a_signature_that_counts_is_built_again(
    db_session, member, project, registry, worker, fake, was
) -> None:
    """Signing the stored file would sign what the database says that Krater built."""
    worker.keys(*([] if was == "off" else [OLD]))
    job = _submit(db_session, member, project, registry)
    row = worker.build()
    assert row.ready and row.signed_by == (None if was == "off" else OLD_ID)
    worker.keys(KEY)
    worker.next()
    assert worker.signer.signed == []  # not by a rescan either

    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.QUEUED and "to sign it" in job.state_reason and job.held_since == NOW
    assert row.state == IMPORT_PENDING and _started(db_session) == 0
    assert worker.build() is row
    _check(worker, row, worker.builder.sif)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_an_import_that_used_its_tries_is_still_built_again(
    db_session, member, project, registry, worker, fake
) -> None:
    worker.keys()
    _submit(db_session, member, project, registry)
    row = worker.build()
    row.attempts = image_import.MAX_ATTEMPTS
    worker.keys(KEY)
    worker.now += DAY
    worker.schedule(fake, "cloud")
    assert (row.state, row.attempts) == (IMPORT_PENDING, 0)
    assert worker.build().signed_by == KEY_ID


def test_a_worker_that_doesnt_sign_builds_no_import_for_ever(
    db_session, member, project, registry, worker, fake
) -> None:
    """It has other settings than the scheduler: a deploy that is half done."""
    job = _submit(db_session, member, project, registry)
    worker.signer = None
    for _ in range(image_import.MAX_ATTEMPTS + 1):
        worker.build()
        worker.now += timedelta(minutes=1)
        worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and len(worker.builder.builds) == image_import.MAX_ATTEMPTS


def test_an_older_releases_build_doesnt_count_as_signed(db_session, member, project, registry, worker) -> None:
    _submit(db_session, member, project, registry)
    row = worker.build()
    assert not image_signing.missing(row, worker.settings)
    row.sif_sha256 = "e" * 64  # all that such a release writes: it doesn't know the signature's columns
    assert row.signed_by is None and image_signing.missing(row, worker.settings)


# -- SIFs that the team made ---------------------------------------------------------------------------------------


def test_the_teams_own_sif_is_signed_right_after_its_scan(db_session, own, worker, fake) -> None:
    image, submit = own
    before = image.sif_sha256
    job = submit()
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.QUEUED and "is scanning its image" in job.state_reason

    scan = worker.next(idle=False)
    assert (scan.attempts, scan.gave_up, scan.error) == (0, False, None)
    _check(worker, image)
    assert image.team_sha256 == image.unsigned_sha256 == before != image.sif_sha256
    assert scan.digest == f"sha256:{before}"  # the scan stays the image's
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason
    assert worker.next() is None and len(worker.signer.signed) == 1


def test_a_sif_that_was_scanned_before_signing_is_scanned_again_and_signed(db_session, own, worker, fake) -> None:
    image, submit = own
    worker.keys()
    job = submit()
    assert worker.next(idle=False).scanned_at == NOW
    assert image.signed_by is None and worker.next() is None
    worker.keys(KEY)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.QUEUED and job.state_reason == "Waiting: Krater is signing its image."
    assert job.held_since == NOW and _started(db_session) == 0

    # The scan is of the very bytes that get the signature: an earlier one says nothing about them.
    worker.next(idle=False)
    assert len(worker.scanner.scans) == 2
    _check(worker, image)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_a_stored_sif_that_nobody_waits_for_is_signed_when_the_worker_is_idle(own, worker) -> None:
    image, _ = own
    assert worker.next(idle=False) is None
    worker.next()
    assert image.signed_by == KEY_ID


def test_a_file_that_changed_in_the_storage_gets_no_signature(db_session, own, worker, fake) -> None:
    image, submit = own
    job = submit()
    worker.store.put_bytes(image.sif_key, SIF + b"!")
    for _ in range(image_import.MAX_ATTEMPTS):
        scan = worker.next()
        worker.now += timedelta(hours=2)
    assert scan.gave_up and "isn't the file that Krater checked" in scan.error
    assert image.signed_by is None and worker.signer.signed == []
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0


def test_a_file_that_changes_between_the_scan_and_the_signature_gets_none(own, worker) -> None:
    image, _ = own
    worker.scanner.on_scan = lambda: worker.store.put_bytes(image.sif_key, SIF + b"!")
    scan = worker.next()
    assert scan.attempts == 1 and "isn't the file" in scan.error
    assert image.signed_by is None and worker.signer.signed == []


def test_a_blocked_sif_is_signed_only_once_an_admin_allows_it(db_session, own, worker, fake) -> None:
    image, submit = own
    worker.scanner.findings = Findings(scanner="fake", vulnerabilities=[], secrets=[SECRET_FOUND])
    scan = worker.next()
    assert scan.blocked and image.signed_by is None
    assert worker.next() is None  # and no try is spent on it
    db_session.execute(sa.update(ImageScan).values(blocked=None, secrets=[], scanned_at=NOW - DAY))
    job = submit()
    worker.scanner.findings = Findings(scanner="fake", vulnerabilities=[], secrets=[])
    worker.next(idle=False)
    _check(worker, image)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_a_scan_that_blocks_no_job_any_more_keeps_no_signature_back(db_session, own, worker, monkeypatch) -> None:
    """`refusal` decides, as it does for a job, and not what the scan's row said when it was written."""
    image, submit = own
    worker.signer.fail = SignFailed("no")
    worker.next()
    db_session.execute(sa.update(ImageScan).values(blocked="vulnerability", next_try_at=None))
    worker.signer.fail = None
    monkeypatch.setattr(image_scan, "refusal", lambda scan: None)
    submit()
    worker.next(idle=False)
    _check(worker, image)


def test_a_signature_that_never_works_fails_the_job_and_a_new_job_starts_the_tries_again(
    db_session, own, worker, fake
) -> None:
    image, submit = own
    job = submit()
    worker.signer.fail = SignFailed("Signing the SIF failed with exit code 255.")
    for attempt in range(1, image_import.MAX_ATTEMPTS + 1):
        scan = worker.next()
        assert (scan.attempts, scan.gave_up) == (attempt, attempt == image_import.MAX_ATTEMPTS)
        assert "exit code 255" in scan.error and scan.scanned_at is not None
        assert worker.next() is None  # it waits
        worker.schedule(fake, "cloud")
        worker.now += timedelta(hours=2)
    assert job.state is ComputeJobState.FAILED and "couldn't sign its image" in job.state_reason
    assert "image_sign_failed" in _events(db_session, job) and _started(db_session) == 0
    assert _files(worker) == {image.sif_key}

    worker.signer.fail = None
    again = submit(name="again")
    assert scan.gave_up is False
    worker.next(idle=False)
    worker.schedule(fake, "cloud")
    assert again.state is ComputeJobState.STARTING, again.state_reason


def test_a_full_disk_uses_no_try(own, worker) -> None:
    image, _ = own
    worker.signer.fail = NoRoom("The disk is full.")
    assert worker.next() is None
    scan = worker.session.scalars(sa.select(ImageScan)).one()
    assert (scan.attempts, scan.no_room, image.signed_by) == (0, True, None)


def test_an_image_that_ends_while_it_is_signed_stays_ended(db_session, own, worker) -> None:
    image, _ = own
    was, sign = image.sif_key, worker.signer.sign

    def meanwhile(path: str) -> None:
        sign(path)
        db_session.execute(sa.update(type(image)).values(state=SIF_FAILED))
        db_session.commit()

    worker.signer.sign = meanwhile
    worker.next()
    db_session.refresh(image)
    assert (image.sif_key, image.signed_by, image.unsigned_sha256) == (was, None, None)


def test_the_unsigned_file_goes_once_no_machine_is_getting_it(db_session, own, worker) -> None:
    image, _ = own
    was = image.sif_key
    machine = PartnerMachine(site_code="PTN-1", machine_key="m-1", gpu_name="RTX 3090", num_gpus=1, gpu_ram_mb=1,
                             disk_free_gb=1, last_seen_at=NOW, first_seen_at=NOW)  # fmt: skip
    db_session.add(machine)
    db_session.flush()
    getting = PartnerAssignment(
        machine_id=machine.id, label="job", gpu_indexes=[0], disk_gb=1, launch={"sif_key": was}, created_at=NOW
    )
    db_session.add(getting)
    worker.next()
    assert image.sif_key != was
    image_cleanup.delete_unused(db_session, worker.store)
    assert _files(worker) == {was, image.sif_key}
    getting.ended_at = NOW
    db_session.commit()
    image_cleanup.delete_unused(db_session, worker.store)
    assert _files(worker) == {image.sif_key}


def test_a_signed_upload_that_its_team_deletes_leaves_no_file(db_session, member, allowed, worker) -> None:
    upload = uploads._ready(db_session, member, allowed, worker.store)
    worker.next()
    assert upload.signed_by == KEY_ID and len(_files(worker)) == 2
    sif_upload.delete(db_session, member, upload=upload, now=NOW)
    db_session.commit()
    assert sif_upload.clean_up(db_session, worker.store) == 0
    image_cleanup.delete_unused(db_session, worker.store)
    assert _files(worker) == set() and upload.upload_bytes is None


# -- Rotation ------------------------------------------------------------------------------------------------------


def test_after_a_rotation_a_sif_of_the_old_key_counts_until_that_key_is_removed(
    db_session, member, project, registry, own, worker, fake
) -> None:
    image, submit = own
    for number in (2002, 2003):
        fake.add_offer(number, number, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    worker.keys(OLD)
    imported = _submit(db_session, member, project, registry)
    row = worker.build()
    worker.next()
    _check(worker, image, key_id=OLD_ID)

    worker.keys(KEY, OLD)
    assert worker.next() is None
    job = submit()
    worker.schedule(fake, "cloud")
    assert {job.state, imported.state} == {ComputeJobState.STARTING}
    assert row.signed_by == image.signed_by == OLD_ID

    worker.keys(KEY)  # the old key was compromised
    later = submit(name="later")
    worker.schedule(fake, "cloud")
    assert later.state is ComputeJobState.QUEUED and "is signing" in later.state_reason
    before = image.team_sha256
    worker.next(idle=False)
    assert image.signed_by == KEY_ID and image.team_sha256 == before
    worker.schedule(fake, "cloud")
    assert later.state is ComputeJobState.STARTING, later.state_reason


# -- Off, and what can't be signed ----------------------------------------------------------------------------------


def test_without_a_key_nothing_is_signed_and_nothing_waits(db_session, own, worker, fake) -> None:
    image, submit = own
    worker.keys()
    job = submit()
    was = image.sif_key
    worker.next()
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason
    assert (image.sif_key, image.signed_by, image.unsigned_sha256) == (was, None, None)


def test_an_upload_with_a_part_that_no_signature_would_cover_is_refused(db_session, member, allowed, worker) -> None:
    content = make_sif(tar(a=b"x"), besides=(b"text",), group=0xF0000000)
    upload = uploads._upload(db_session, member, allowed, worker.store, content)
    sif_upload.check_next(db_session, worker.store, now=NOW)
    assert upload.state == SIF_FAILED and "belongs to no group" in upload.error
    worker.keys()
    assert uploads._upload(db_session, member, allowed, worker.store, content, name="b.sif")
    assert sif_upload.check_next(db_session, worker.store, now=NOW).ready


# -- The signer ----------------------------------------------------------------------------------------------------

_APPTAINER = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls"), "a") as log:
    log.write(json.dumps({{"args": sys.argv[1:], "env": dict(os.environ)}}) + "\\n")
print(open(sys.argv[3]).read() if sys.argv[1] == "sign" else "")
sys.exit(sys.argv[1] == os.environ.get("BREAK") or os.path.exists(os.path.join(here, "break-" + sys.argv[1])))
"""


@pytest.fixture
def apptainer(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    (folder / "apptainer").write_text(_APPTAINER.format(python=sys.executable))
    (folder / "apptainer").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}:{os.environ['PATH']}")
    return folder


def _calls(folder) -> list[dict]:
    path = folder / "calls"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _key_file(tmp_path):
    path = tmp_path / "key.pem"
    return path, image_signing.new_key(str(path))


def test_the_signer_removes_other_signatures_signs_and_checks(tmp_path, apptainer, caplog) -> None:
    path, public = _key_file(tmp_path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    secret = path.read_text().splitlines()[1]
    settings = get_settings().model_copy(
        update={"compute_image_signing_keys": [public], "compute_image_signing_key_file": str(path)}
    )
    tool = ApptainerBuilder(work_dir=str(tmp_path), proxy="http://proxy:3128")
    signer = image_signing.signer_for(settings, tool)
    assert signer.key_id == signing_keys.key_id(public)
    file = tmp_path / "image.sif"
    file.write_bytes(make_sif(tar(a=b"x"), signatures=(3, 7)))
    with caplog.at_level("DEBUG"):
        signer.sign(str(file))
    calls = _calls(apptainer)
    assert [each["args"][:-1] for each in calls[:3]] == [
        ["sif", "del", "3"],
        ["sif", "del", "7"],
        ["sign", "--key", str(path)],
    ]
    assert calls[3]["args"][:2] == ["verify", "--key"] and len(calls) == 4
    assert not os.path.exists(calls[3]["args"][2])  # the public key's file is gone
    assert not any("PROXY" in name.upper() for each in calls for name in each["env"])
    assert secret not in json.dumps(calls) + caplog.text


@pytest.mark.parametrize(
    ("broken", "said"),
    [("sif", "Removing an old signature"), ("sign", "Signing the SIF"), ("verify", "Checking the new signature")],
)
def test_a_step_that_fails_says_nothing_of_what_the_tool_said(tmp_path, apptainer, caplog, broken, said) -> None:
    path, public = _key_file(tmp_path)
    (apptainer / f"break-{broken}").touch()
    file = tmp_path / "image.sif"
    file.write_bytes(make_sif(tar(a=b"x"), signatures=(3,)))
    signer = image_signing.ApptainerSigner(ApptainerBuilder(work_dir=str(tmp_path)), str(path), public)
    with caplog.at_level("DEBUG"), pytest.raises(SignFailed, match=said) as failed:
        signer.sign(str(file))
    assert path.read_text().splitlines()[1] not in str(failed.value) + caplog.text
    assert "PRIVATE KEY" not in str(failed.value) + caplog.text


def test_a_file_that_is_no_sif_or_has_too_many_signatures_isnt_signed(tmp_path, apptainer) -> None:
    path, public = _key_file(tmp_path)
    signer = image_signing.ApptainerSigner(ApptainerBuilder(work_dir=str(tmp_path)), str(path), public)
    file = tmp_path / "image.sif"
    for content in (b"no SIF", make_sif(tar(a=b"x"), signatures=tuple(range(2, 40)))):
        file.write_bytes(content)
        with pytest.raises(SignFailed):
            signer.sign(str(file))
    assert _calls(apptainer) == []


def test_a_worker_with_no_key_or_another_ones_signs_nothing(tmp_path) -> None:
    path, public = _key_file(tmp_path)
    tool = ApptainerBuilder(work_dir=str(tmp_path))

    def signer(keys, file):
        update = {"compute_image_signing_keys": keys, "compute_image_signing_key_file": str(file)}
        return image_signing.signer_for(get_settings().model_copy(update=update), tool)

    assert signer([], path) is None
    broken = tmp_path / "broken.pem"
    broken.write_text(path.read_text()[:60] + "\n-----END PRIVATE KEY-----\n")
    empty = tmp_path / "empty"  # what the compose file mounts without a key
    empty.touch()
    for keys, file, said in (
        ([public], "", "has no KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE"),
        ([KEY, public], path, "isn't the first one"),
        ([public], tmp_path / "none", "can't be read"),
        ([public], broken, "doesn't hold one Ed25519"),
        ([public], empty, "doesn't hold one Ed25519"),
    ):
        with pytest.raises(NotReady, match=said) as refused:
            signer(keys, file)
        assert path.read_text().splitlines()[1][:20] not in str(refused.value)


def test_the_command_that_makes_a_key(tmp_path, capsys) -> None:
    path = str(tmp_path / "key.pem")
    assert image_signing.main(["new", path]) == 0
    made = capsys.readouterr().out
    assert image_signing.main(["public", path]) == 0
    assert capsys.readouterr().out == made and "PRIVATE" not in made
    signing_keys.parse(made.split()[2])
    assert image_signing.main(["new", path]) == 1  # it overwrites no key
    assert image_signing.main(["old", path]) == 2 and image_signing.main([]) == 2


def test_a_sifs_signatures_and_loose_parts_are_read(tmp_path) -> None:
    def read(**rest):
        body = make_sif(tar(a=b"x"), **rest)
        path = tmp_path / "x.sif"
        path.write_bytes(body)
        with path.open("rb") as file:
            return sif_layout(file, len(body))

    assert (read().signatures, read().loose) == ([], False)
    assert read(signatures=(4, 5)).signatures == [4, 5] and not read(signatures=(4, 5)).loose
    assert read(besides=(b"x",), group=0xF0000000).loose
