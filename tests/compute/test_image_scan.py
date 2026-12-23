"""What an image's scan means for the jobs on it (`krater.compute.image_scan`, `KRATER_COMPUTE_IMAGE_SCANS`)."""

from __future__ import annotations

import errno
import json
import logging
import os
from dataclasses import replace
from datetime import timedelta

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from krater.compute import image_copy, image_import, image_scan, image_scanner, offers
from krater.compute.image_import import ApptainerBuilder, NotReady
from krater.compute.image_room import NoRoom
from krater.compute.image_scanner import CONFIG_NAME, SAMPLE_KEY, FakeScanner, Findings, TrivyScanner
from krater.config import Settings, get_settings
from krater.models import ComputeInstance, ComputeJobState, ImageCopy, ImageImport, ImageScan
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING, IMPORT_READY
from krater.registry import Blob, FakeRegistry, PulledImage, PulledManifest
from krater.services import ops_alerts
from krater.storage.fake import FakeObjectStore
from tests.compute import test_definition_build as definitions
from tests.compute.scan_tools import FIXABLE, KEY, SECRET, UNFIXABLE, Tools, digest, layer, manifest_of, sif, tar
from tests.compute.test_image_import import DIGEST, PINNED, _events, _pass, _submit
from tests.compute.test_image_import import imports_on as imports_on
from tests.compute.test_image_import import registry as registry
from tests.compute.test_image_import import sif_cloud as sif_cloud
from tests.compute.test_scheduler import NOW, _instance, _runner_starts

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the scans' tools and disk checks are Linux")

HOST = "https://krater.example.org"
SECRET_FOUND = {"type": "private-key", "title": "Asymmetric Private Key", "path": "/app/id_key"}
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def on(imports_on, sif_cloud, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans", True)


@pytest.fixture
def fixable_blocks(monkeypatch) -> None:
    """Vulnerabilities with a fix block. By default they only warn."""
    monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", True)


@pytest.fixture
def tools(tmp_path, monkeypatch) -> Tools:
    monkeypatch.setattr(image_scanner, "DB_MIN_BYTES", 1)
    tools = Tools(tmp_path, monkeypatch)
    tools.publish([FIXABLE, UNFIXABLE], NOW)
    return tools


class Worker:
    """The import worker, with the real scanner code over a script (`tools`) or a `FakeScanner`."""

    def __init__(self, session, registry, work, scanner=None) -> None:
        self.session, self.registry, self.now, self.store = session, registry, NOW, FakeObjectStore()
        self.settings = Settings(
            compute_providers=["vast", "cloud"],
            compute_max_hourly_cost_cents=500,
            compute_pin_image_digest=True,
            compute_image_imports=True,
            compute_image_scans=True,
            compute_definition_files=True,
            compute_store_capacity_gb=100,
            compute_runner_url=HOST,
            compute_image_work_dir=str(work),
            compute_image_work_min_free_gb=0,
            compute_image_work_min_free_files=0,
        )
        self.scanner = scanner or TrivyScanner(ApptainerBuilder(work_dir=str(work)))
        self.builder = image_import.FakeBuilder()

    @property
    def scans(self) -> image_scan.ImageScans:
        return image_scan.ImageScans(
            self.session, self.scanner, self.store, self.registry, self.settings, clock=lambda: self.now
        )

    def _prepare(self) -> None:
        self.scanner.prepare(self.now)

    def copy(self, *, scan: bool = True) -> ImageCopy | None:
        return image_copy.run_next(
            self.session, self.store, self.registry, self.settings, clock=lambda: self.now, prepare=self._prepare,
            scan=self.scans.copy if scan else None,
        )  # fmt: skip

    def build(self, *, scan: bool = True) -> ImageImport | None:
        return image_import.run_next(
            self.session, self.builder, self.store, self.registry, self.settings, clock=lambda: self.now,
            prepare=self._prepare, scan=self.scans.source if scan else None,
        )  # fmt: skip

    def next(self, *, idle: bool = True) -> ImageScan | None:
        return self.scans.next(idle=idle, prepare=self._prepare)

    def schedule(self, fake, provider: str = "vast", **settings) -> None:
        _pass(
            self.session,
            fake,
            self.registry,
            provider=provider,
            settings=self.settings.model_copy(update=settings),
            now=self.now,
            image_store=self.store,
        )


@pytest.fixture
def worker(db_session, registry, tools) -> Worker:
    publish(registry, [layer(a=b"x")])
    return Worker(db_session, registry, tools.work)


@pytest.fixture
def faked(db_session, registry, tmp_path) -> Worker:
    publish(registry, [layer(a=b"x")])
    return Worker(db_session, registry, tmp_path, FakeScanner())


def publish(registry: FakeRegistry, layers: list[bytes], config: dict | None = None) -> str:
    """Make these layers `IMAGE`; returns the digest of its linux/amd64 manifest."""
    manifest, blobs = manifest_of(layers, config)
    body = json.dumps(manifest).encode()
    entry = {"digest": digest(body), "platform": {"os": "linux", "architecture": "amd64"}}
    index = json.dumps({"manifests": [entry]}).encode()
    registry.images[PINNED] = PulledImage(
        [
            PulledManifest(DIGEST, "application/vnd.oci.image.index.v1+json", index),
            PulledManifest(digest(body), "application/vnd.oci.image.manifest.v1+json", body),
        ],
        [Blob(each, len(content)) for each, content in blobs.items()],
    )
    registry.blobs |= blobs
    return digest(body)


@pytest.fixture
def fake(fake):
    fake.add_offer(2001, 2001, "RTX 3060", dph_base=0.05, min_bid=0.04, storage_cost=0.1, gpu_ram_mb=12288)
    return fake


@pytest.fixture
def submit(db_session, member, project, registry):
    return lambda provider="vast", **rest: _submit(
        db_session, member, rest.pop("project", project), registry, provider=provider, **rest
    )


def _scan_row(db_session) -> ImageScan:
    return db_session.scalars(sa.select(ImageScan).execution_options(populate_existing=True)).one()


def _started(db_session) -> int:
    return db_session.scalar(sa.select(sa.func.count()).select_from(ComputeInstance))


def _everything_stored(db_session) -> str:
    """Every row of every table, as text."""
    names = db_session.scalars(sa.text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")).all()
    return "\n".join(
        str(row) for name in names for row in db_session.execute(sa.text(f'SELECT t::text FROM "{name}" t'))
    )


def test_scans_need_imports() -> None:
    with pytest.raises(ValidationError, match="KRATER_COMPUTE_IMAGE_IMPORTS=true"):
        Settings(compute_image_scans=True)
    assert Settings().compute_image_scans is False and Settings().compute_image_scans_block_fixable is False


# -- Private keys ----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_key_that_a_later_layer_deletes_blocks_and_its_value_is_nowhere(
    db_session, submit, worker, tools, registry, fake, caplog, provider
) -> None:
    caplog.set_level(logging.DEBUG)
    publish(registry, [layer(app__id_key=KEY), layer(**{"app__.wh.id_key": b""})], {"config": {"Env": ["A=b"]}})
    job = submit(provider)
    row = worker.copy() if provider == "vast" else worker.build()
    worker.schedule(fake, provider)

    assert row.state == IMPORT_FAILED and row.attempts == 1 and not row.no_room  # no other try
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0
    assert "holds a private key: /app/id_key." in job.state_reason
    assert "Make a new key" in job.state_reason and "krater secrets set" in job.state_reason
    assert _scan_row(db_session).secrets == [SECRET_FOUND]
    assert worker.builder.builds == []
    # The script printed the key, as Trivy could.
    ops_alerts.check(db_session, worker.settings, now=NOW)
    db_session.flush()
    assert "/app/id_key" in _everything_stored(db_session)
    for text in (_everything_stored(db_session), caplog.text, job.state_reason, row.error):
        assert SECRET not in text and "PRIVATE KEY-----" not in text


def test_a_key_in_the_images_settings_blocks(submit, worker, registry, fake) -> None:
    publish(registry, [layer(a=b"x")], {"config": {"Env": [f"SSH_KEY={KEY.decode()}"]}})
    job = submit()
    worker.copy()
    worker.schedule(fake)
    assert job.state is ComputeJobState.FAILED and CONFIG_NAME in job.state_reason


def test_another_kind_of_secret_only_warns(db_session, submit, faked, fake) -> None:
    faked.scanner.findings = Findings(
        [{"type": "aws-access-key-id", "title": "AWS Access Key ID", "path": "/x"}], [], "Fake 1"
    )
    job = submit()
    assert faked.copy().ready
    faked.schedule(fake)
    assert job.state is ComputeJobState.STARTING, job.state_reason
    assert _scan_row(db_session).secrets[0]["path"] == "/x"


# -- Vulnerabilities -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_fixable_finding_can_block(db_session, submit, worker, registry, fake, fixable_blocks, provider) -> None:
    publish(registry, [layer(packages=b"torch bash")])
    job = submit(provider)
    row = worker.copy() if provider == "vast" else worker.build()
    worker.schedule(fake, provider)
    assert row.state == IMPORT_FAILED
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0
    assert "torch 1.0 (fixed in 2.0, CVE-1)" in job.state_reason and "bash" not in job.state_reason


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_fixable_finding_only_warns_and_a_key_beside_it_still_blocks(
    db_session, submit, worker, registry, fake, provider
) -> None:
    publish(registry, [layer(packages=b"torch bash")])
    job = submit(provider)
    row = worker.copy() if provider == "vast" else worker.build()
    worker.schedule(fake, provider)
    assert row.ready and job.state is ComputeJobState.STARTING, job.state_reason
    scan = _scan_row(db_session)
    assert scan.vulnerabilities == [FIXABLE, UNFIXABLE] and scan.blocked is None

    scan.secrets = [SECRET_FOUND]
    assert "holds a private key: /app/id_key." in image_scan.refusal(scan)
    assert "torch" not in image_scan.refusal(scan)


def test_the_setting_counts_at_once_for_an_image_that_was_scanned(
    db_session, submit, worker, registry, fake, monkeypatch
) -> None:
    def fixable_blocks(on: bool) -> None:
        monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", on)

    def alert() -> str | None:
        return ops_alerts._images_blocked(db_session, worker.settings, worker.now)

    publish(registry, [layer(packages=b"torch")])
    job = submit()
    assert worker.copy().ready

    fixable_blocks(True)
    worker.schedule(fake)
    assert job.state is ComputeJobState.FAILED and "CVE-1" in job.state_reason and _started(db_session) == 0
    assert _scan_row(db_session).blocked is None and alert() is None  # not scanned again yet
    worker.now += image_scan.RESCAN_AFTER
    assert worker.next().blocked == "vulnerability" and alert() is not None

    fixable_blocks(False)
    assert _scan_row(db_session).blocked == "vulnerability" and alert() is None
    job = submit(name="again")
    worker.schedule(fake)
    assert job.state is ComputeJobState.STARTING, job.state_reason


@pytest.mark.parametrize("scanned", ["for this import", "earlier, when they only warned"])
def test_an_import_that_vulnerabilities_blocked_goes_on_once_they_only_warn(
    db_session, submit, worker, registry, fake, monkeypatch, scanned
) -> None:
    publish(registry, [layer(packages=b"torch")])
    if scanned != "for this import":
        submit()
        assert worker.copy().ready
    monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", True)
    waiting = submit("cloud")
    assert worker.build().state == IMPORT_FAILED
    monkeypatch.setattr(get_settings(), "compute_image_scans_block_fixable", False)
    worker.schedule(fake, "cloud")
    assert waiting.state is ComputeJobState.FAILED
    assert waiting.state_reason == "A scan blocked the image, but it doesn't any more. Submit the job again."
    job = submit("cloud", name="again")
    assert worker.build().ready
    assert _scan_row(db_session).blocked is None  # so that a rescan that blocks it is news, if the setting is on again
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_an_image_with_only_unfixable_findings_runs(db_session, submit, worker, registry, fake, provider) -> None:
    child = publish(registry, [layer(packages=b"bash")])
    job = submit(provider)
    row = worker.copy() if provider == "vast" else worker.build()
    worker.schedule(fake, provider)
    assert row.ready and job.state is ComputeJobState.STARTING, job.state_reason
    scan = _scan_row(db_session)
    assert scan.vulnerabilities == [UNFIXABLE] and scan.blocked is None
    assert scan.scanner == f"Trivy 0.77.0, database of {NOW:%Y-%m-%d}"
    assert scan.scanned_at == NOW
    if provider == "cloud":  # the image that was scanned, not one that a tool picks from the index
        assert worker.builder.builds == [f"ghcr.io/alice/train@{child}"]


def test_a_refusal_names_each_package_once_and_the_worst_first(fixable_blocks) -> None:
    found = [FIXABLE | {"id": f"CVE-{n}", "package": f"p{n // 2}"} for n in range(10)]
    scan = ImageScan(secrets=[], vulnerabilities=found, allowed=[])
    image_scan.judge(scan)
    said = image_scan.refusal(scan)
    assert (
        "p0 1.0 (fixed in 2.0, CVE-0), p1 1.0 (fixed in 2.0, CVE-2), p2 1.0 (fixed in 2.0, CVE-4), and 2 more" in said
    )


@pytest.mark.parametrize(
    ("path", "stops"),
    [
        ("/app/id_key", True),
        ("/home/test/.ssh/id_rsa", True),
        ("/usr/share/nginx/ssl/server.key", True),
        ("/app/tests/id_rsa", False),
        ("/app/node_modules/x/key.pem", False),
    ],
)
def test_a_private_key_in_a_folder_of_samples_only_warns(tmp_path, path, stops) -> None:
    said = {"secret": "private-key", "title": "Key", "path": path}
    (tmp_path / "report").write_text(json.dumps(said))
    found = image_scanner._read_report(str(tmp_path / "report")).secrets
    scan = ImageScan(secrets=found, vulnerabilities=[], allowed=[])
    image_scan.judge(scan)
    assert (scan.blocked == "private_key") is stops
    assert (path in (image_scan.refusal(scan) or "")) is stops


def test_the_refusal_names_only_the_keys_that_block() -> None:
    found = [SECRET_FOUND | {"type": SAMPLE_KEY, "path": "/app/tests/a"}, SECRET_FOUND | {"path": "/app/b"}]
    scan = ImageScan(secrets=found, vulnerabilities=[], allowed=[])
    image_scan.judge(scan)
    assert "holds a private key: /app/b." in image_scan.refusal(scan)


@pytest.mark.parametrize(
    ("package", "stops"),
    [
        ("linux-libc-dev", False),
        ("linux-headers-6.8.0-31-generic", False),
        ("linux-aws-headers-6.8.0-1008", False),
        ("kernel-headers", False),
        ("kernel-rt-devel", False),
        ("linux-image-6.8.0-31-generic", True),
        ("linux-tools-common", True),
        ("libssl-dev", True),
    ],
)
def test_the_kernels_headers_only_warn(fixable_blocks, package, stops) -> None:
    scan = ImageScan(secrets=[], vulnerabilities=[FIXABLE | {"package": package}], allowed=[])
    image_scan.judge(scan)
    assert (scan.blocked == "vulnerability") is stops


# -- A scanner that fails --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_scanner_that_fails_is_a_failed_try(db_session, submit, worker, tools, fake, provider) -> None:
    tools.break_scans()
    job = submit(provider)
    run = worker.copy if provider == "vast" else worker.build
    for attempt in range(1, image_import.MAX_ATTEMPTS + 1):
        row = run()
        assert row.attempts == attempt and not row.ready
        assert "The image scanner failed with exit code 1." in row.error
        assert db_session.scalars(sa.select(ImageScan)).all() == []
        worker.now += DAY
    assert row.state == IMPORT_FAILED and worker.builder.builds == []
    worker.schedule(fake, provider)
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0


def test_without_a_vulnerability_database_the_image_waits(db_session, submit, worker, tools) -> None:
    (tools.bin / "db" / "metadata.json").unlink()
    submit()
    with pytest.raises(NotReady):
        worker.copy()
    row = db_session.scalars(sa.select(ImageCopy)).one()
    assert row.state == IMPORT_PENDING and row.attempts == 0


# -- One result for a digest in a project ----------------------------------------------------------------------------


def test_a_second_job_on_the_digest_uses_the_stored_result(db_session, submit, worker, tools, fake) -> None:
    first = submit()
    worker.copy()
    assert len(tools.scans()) == 1
    second, third = submit("cloud"), submit(name="again")
    assert worker.build().ready  # the SIF of the same image
    assert len(tools.scans()) == 1
    worker.schedule(fake, "cloud")
    worker.schedule(fake)
    assert second.state is ComputeJobState.STARTING, second.state_reason
    assert "scan" not in (first.state_reason or "") + (third.state_reason or "")
    assert _scan_row(db_session).digest == DIGEST


def test_another_project_gets_a_scan_of_its_own(db_session, submit, worker, tools, other_project) -> None:
    submit()
    submit(project=other_project)
    for _ in range(2):
        worker.copy()
    assert len(tools.scans()) == 2
    assert db_session.scalar(sa.select(sa.func.count()).select_from(ImageScan)) == 2


def test_nothing_is_locked_or_open_during_a_scan(db_session, submit, faked) -> None:
    db_session.expire_on_commit = False  # as the worker's (`krater.db.get_sessionmaker`)
    open_during = []
    faked.scanner.on_scan = lambda: open_during.append(db_session.in_transaction())
    submit()
    submit("cloud")
    faked.copy()
    faked.session.execute(sa.delete(ImageScan))
    faked.build()
    faked.session.execute(sa.delete(ImageScan))
    db_session.commit()
    faked.next()
    assert open_during == [False] * 3


def test_a_sifs_scan_says_nothing_about_a_copy(db_session, submit, worker, tools, registry, fake) -> None:
    """The key is in a layer that a later one deletes, so the SIF doesn't have it and the copy's machine would."""
    publish(registry, [layer(app__id_key=KEY), layer(**{"app__.wh.id_key": b""})])
    worker.builder.sif = sif(tar(a=b"x"))
    in_sif = submit("cloud")
    assert worker.build(scan=False).ready
    scan = worker.next()
    assert scan.scanned_at == NOW and scan.layers_at is None and scan.blocked is None
    worker.schedule(fake, "cloud")
    assert in_sif.state is ComputeJobState.STARTING, in_sif.state_reason

    job = submit()
    assert worker.copy().state == IMPORT_FAILED
    worker.schedule(fake)
    assert job.state is ComputeJobState.FAILED and "/app/id_key" in job.state_reason
    assert _started(db_session) == 1


def test_a_stored_copy_waits_for_a_scan_of_its_layers(db_session, submit, worker, registry, fake) -> None:
    publish(registry, [layer(app__id_key=KEY), layer(**{"app__.wh.id_key": b""})])
    worker.builder.sif = sif(tar(a=b"x"))
    submit("cloud")
    worker.build(scan=False)
    worker.next()
    job = submit()
    assert worker.copy(scan=False).ready
    worker.schedule(fake)
    assert job.state is ComputeJobState.QUEUED and "is scanning its image" in job.state_reason

    assert worker.next(idle=False).layers_at == NOW
    worker.schedule(fake)
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0


@pytest.mark.parametrize("copy_first", [True, False])
def test_a_sifs_rescan_doesnt_make_an_old_scan_of_the_layers_new(db_session, submit, faked, copy_first) -> None:
    submit("cloud")
    assert faked.build().ready
    faked.now += image_scan.RESCAN_AFTER
    if copy_first:
        submit()
        assert faked.copy(scan=False).ready
        assert faked.next().layers_at == faked.now  # the copy goes before the SIF
        assert faked.scanner.scans == ["layers", "layers"]
        return
    scan = faked.next()
    assert scan.scanned_at == faked.now and scan.layers_at == NOW
    submit()
    faked.copy()
    assert faked.scanner.scans == ["layers", "sif", "layers"]


def test_a_job_on_a_sif_gets_its_scan_though_nobody_uses_the_copy(db_session, submit, faked, fake) -> None:
    old = submit()
    assert faked.copy(scan=False).ready
    old.state = ComputeJobState.CANCELLED
    db_session.commit()
    job = submit("cloud")
    assert faked.build(scan=False).ready
    assert faked.next(idle=False) is not None
    assert faked.scanner.scans == ["layers"]  # by the copy, which has every layer
    faked.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason


# -- Images from before the setting, and SIFs from definition files --------------------------------------------------


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_stored_image_waits_for_its_first_scan(db_session, submit, worker, registry, fake, provider) -> None:
    publish(registry, [layer(app__id_key=KEY)])
    worker.builder.sif = sif(tar(app__id_key=KEY))
    job = submit(provider)
    row = worker.copy(scan=False) if provider == "vast" else worker.build(scan=False)
    assert row.ready
    worker.schedule(fake, provider)
    assert job.state is ComputeJobState.QUEUED and "is scanning its image" in job.state_reason
    assert job.held_since == NOW and _started(db_session) == 0
    assert fake.search_bodies == []  # it spends none of the provider's search quota

    worker.next(idle=False)
    worker.schedule(fake, provider)
    assert job.state is ComputeJobState.FAILED and "/app/id_key" in job.state_reason
    assert "image_blocked" in _events(db_session, job) and _started(db_session) == 0


def test_with_scans_off_nothing_changes(db_session, submit, worker, tools, registry, fake) -> None:
    publish(registry, [layer(app__id_key=KEY)])
    job = submit()
    worker.copy(scan=False)
    worker.next()
    assert _scan_row(db_session).blocked  # a result from when it was on
    worker.schedule(fake, compute_image_scans=False)
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_a_stored_image_that_cant_be_scanned_fails_its_jobs_in_the_end(db_session, submit, worker, tools, fake) -> None:
    tools.break_scans()
    job = submit()
    worker.copy(scan=False)
    for attempt in range(1, image_import.MAX_ATTEMPTS + 1):
        scan = worker.next()
        assert (scan.attempts, scan.gave_up) == (attempt, attempt == image_import.MAX_ATTEMPTS)
        assert "exit code 1" in scan.error
        assert worker.next() is None  # it waits
        if attempt < image_import.MAX_ATTEMPTS:
            worker.schedule(fake)
            assert job.state is ComputeJobState.QUEUED
            worker.now += timedelta(hours=2)
    worker.schedule(fake)
    assert job.state is ComputeJobState.FAILED and "couldn't scan its image" in job.state_reason
    assert _started(db_session) == 0 and _scan_row(db_session).scanned_at is None

    tools.break_scans(False)
    worker.now += image_scan.FAILED_RETRY
    scan = worker.next()
    assert scan.scanned_at == worker.now
    assert (scan.attempts, scan.gave_up, scan.error) == (0, False, None)


def _tries_left(db_session, faked, left: int) -> None:
    db_session.add(ImageScan(project_id=db_session.scalars(sa.select(ImageCopy.project_id)).one(), digest=DIGEST,
                             created_at=NOW, attempts=image_import.MAX_ATTEMPTS - left))  # fmt: skip
    db_session.commit()


@pytest.mark.parametrize("ends", ["ready", "stopped"])
def test_jobs_wait_while_the_last_try_runs(db_session, submit, faked, fake, ends) -> None:
    job = submit()
    assert faked.copy(scan=False).ready
    _tries_left(db_session, faked, 1)
    during = []

    def meanwhile() -> None:
        faked.schedule(fake)
        during.append(job.state)
        if ends == "stopped":
            raise image_import.ImportStopped

    faked.scanner.on_scan = meanwhile
    faked.next()
    assert during == [ComputeJobState.QUEUED]
    faked.schedule(fake)
    if ends == "ready":
        assert job.state is ComputeJobState.STARTING, job.state_reason
    else:  # given back, so there is still a last try
        assert job.state is ComputeJobState.QUEUED
        assert _scan_row(db_session).attempts == image_import.MAX_ATTEMPTS - 1


def test_a_try_that_was_killed_counts(db_session, submit, faked, fake) -> None:
    job = submit()
    assert faked.copy(scan=False).ready
    _tries_left(db_session, faked, 0)  # the last one began, and never ended
    faked.schedule(fake)
    assert job.state is ComputeJobState.QUEUED
    scan = faked.next()
    assert scan.gave_up and "stopped before it finished" in scan.error and faked.scanner.scans == []
    faked.schedule(fake)
    assert job.state is ComputeJobState.FAILED and "couldn't scan its image" in job.state_reason
    assert faked.next() is None
    faked.now += image_scan.FAILED_RETRY
    assert faked.next().scanned_at == faked.now


def _gave_up(faked) -> ImageScan:
    """A stored copy that can't be scanned, after its last try."""
    assert faked.copy(scan=False).ready
    faked.scanner.fail = "It is broken."
    for _ in range(image_import.MAX_ATTEMPTS):
        scan = faked.next()
        faked.now += timedelta(hours=1, minutes=1)
    assert scan.gave_up
    return scan


def test_a_new_job_starts_the_tries_again(db_session, submit, faked, fake) -> None:
    submit()
    scan = _gave_up(faked)
    faked.schedule(fake)
    faked.scanner.fail = None
    job = submit(name="again")
    assert (scan.gave_up, scan.attempts, scan.next_try_at) == (False, 0, None)
    faked.schedule(fake)
    assert job.state is ComputeJobState.QUEUED
    assert faked.next().scanned_at == faked.now  # with no day in between
    faked.schedule(fake)
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_with_scans_off_a_new_job_looks_at_no_scan(db_session, submit, faked, monkeypatch) -> None:
    submit()
    scan = _gave_up(faked)
    monkeypatch.setattr(get_settings(), "compute_image_scans", False)
    submit(name="again")
    assert scan.gave_up


@pytest.mark.parametrize("ends", ["ready", "failed", "no room"])
def test_jobs_wait_while_the_daily_try_runs(db_session, submit, faked, fake, ends) -> None:
    submit()
    _gave_up(faked)
    faked.schedule(fake)
    job = submit(name="again")
    db_session.execute(sa.text("UPDATE image_scans SET gave_up = true, attempts = 5"))  # as if submitted before
    db_session.commit()
    faked.now += image_scan.FAILED_RETRY
    during = []

    def meanwhile() -> None:
        faked.schedule(fake)
        during.append(job.state)

    faked.scanner.on_scan, faked.scanner.fail = meanwhile, None if ends == "ready" else "It is broken."
    if ends == "no room":
        faked.settings = faked.settings.model_copy(update={"compute_image_work_min_free_gb": 10**6})
    faked.next()
    scan = _scan_row(db_session)
    if ends == "no room":
        assert scan.no_room and not scan.gave_up
    else:
        assert during == [ComputeJobState.QUEUED] and scan.gave_up is (ends == "failed")
    faked.schedule(fake)
    ended = {"ready": ComputeJobState.STARTING, "failed": ComputeJobState.FAILED, "no room": ComputeJobState.QUEUED}
    assert job.state is ended[ends], job.state_reason


def test_an_admin_hears_once_of_the_same_error(submit, faked) -> None:
    submit()
    scan = _gave_up(faked)
    assert faked.scans.is_news(scan) and not faked.scans.is_news(scan)
    faked.now += image_scan.FAILED_RETRY
    assert not faked.scans.is_news(faked.next())
    submit(name="again")
    assert not faked.scans.is_news(scan)  # it hasn't given up again
    faked.scanner.fail = "It is broken in another way."
    for _ in range(image_import.MAX_ATTEMPTS):
        scan = faked.next()
        faked.now += timedelta(hours=1, minutes=1)
    assert faked.scans.is_news(scan)


# -- The worker's disk -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("short", ["before", "in a tool", "in Krater"])
def test_a_full_disk_uses_no_try_and_an_admin_is_told(
    db_session, submit, worker, tools, fake, monkeypatch, short
) -> None:
    job = submit()
    assert worker.copy(scan=False).ready
    worker.scanner.prepare(worker.now)
    if short == "before":
        worker.settings = worker.settings.model_copy(update={"compute_image_work_min_free_gb": 10**6})
    elif short == "in a tool":
        worker.scanner.tool = replace(worker.scanner.tool, min_free_bytes=10**18)
    else:

        def full(*args) -> None:
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(image_scanner, "lay_out", full)
    for _ in range(image_import.MAX_ATTEMPTS + 1):
        assert worker.next() is None
        worker.now += image_import.NO_ROOM_RETRY
    scan = _scan_row(db_session)
    assert scan.attempts == 0 and scan.no_room and "disk" in scan.error
    worker.schedule(fake)
    assert job.state is ComputeJobState.QUEUED and "no disk room to scan its image" in job.state_reason
    said = ops_alerts._images_no_room(db_session, worker.settings, worker.now)
    assert said.startswith("1 stored job image(s) aren't scanned") and "`image_scans.error`" in said
    assert ops_alerts._images_no_room(db_session, worker.settings, worker.now + 8 * DAY) is None
    off = worker.settings.model_copy(update={"compute_image_scans": False})
    assert ops_alerts._images_no_room(db_session, off, worker.now) is None

    monkeypatch.undo()
    worker.settings = worker.settings.model_copy(update={"compute_image_work_min_free_gb": 0})
    worker.scanner = FakeScanner()
    assert not worker.next().no_room


def test_a_full_disk_during_an_import_uses_no_try(submit, worker, tools) -> None:
    submit()
    worker.scanner.prepare(worker.now)
    worker.scanner.tool = replace(worker.scanner.tool, min_free_bytes=10**18)
    row = worker.copy()
    assert row.state == IMPORT_PENDING and row.no_room and row.attempts == 0


@pytest.mark.parametrize("provider", ["vast", "cloud"])
def test_a_scan_asks_for_the_disk_it_needs(submit, faked, registry, monkeypatch, provider) -> None:
    asked = []
    monkeypatch.setattr(image_scan, "require_disk", lambda size, settings: asked.append(size))
    submit(provider)
    if provider == "vast":
        faked.copy(scan=False)
        size = sum(blob.size for blob in registry.images[PINNED].blobs)
    else:
        size = faked.build(scan=False).sif_bytes
    faked.next()
    assert asked == [size + image_scanner.scratch_bytes(size)]
    faked.session.execute(sa.delete(ImageScan))
    monkeypatch.setattr(image_scan, "scratch_bytes", lambda size: 10**15)
    faked.next()
    assert asked[1:] == [size + 30 * 10**9]  # what an import may use


@pytest.mark.parametrize("step", [timedelta(minutes=1), image_import.NO_ROOM_RETRY])
@pytest.mark.parametrize("waited_for", [True, False])
def test_an_image_that_never_fits_stops_no_other(
    db_session, submit, faked, other_project, monkeypatch, waited_for, step
) -> None:
    job, _ = submit(), submit(project=other_project)
    faked.copy()
    faked.copy()
    of_it = ImageScan.project_id == job.project_id
    if waited_for:
        db_session.execute(sa.delete(ImageScan))
    else:
        db_session.execute(sa.update(ImageScan).where(of_it).values(layers_at=NOW - DAY))  # the oldest
    db_session.commit()
    faked.now += image_scan.RESCAN_AFTER
    stored, tries = image_scan.ImageScans._stored, []

    def one_is_too_big(self, image):
        tries.append(image.project_id)
        if image.project_id == job.project_id:
            raise NoRoom("too little disk")
        return stored(self, image)

    monkeypatch.setattr(image_scan.ImageScans, "_stored", one_is_too_big)
    for _ in range(3):  # within the pause between two rescans
        faked.next()
        faked.now += step
    assert other_project.id in tries and job.project_id in tries
    said = ops_alerts._images_no_room(db_session, faked.settings, faked.now)
    assert "1 stored job image(s) aren't scanned" in said


@pytest.mark.parametrize("why", ["failed", "no room"])
def test_a_copy_that_cant_be_scanned_holds_up_no_sif(db_session, submit, faked, fake, monkeypatch, why) -> None:
    old = submit()
    assert faked.copy(scan=False).ready
    old.state = ComputeJobState.CANCELLED
    db_session.commit()
    job = submit("cloud")
    assert faked.build(scan=False).ready

    def broken(*_):
        raise NoRoom("too little disk") if why == "no room" else image_scanner.ScanFailed("broken")

    monkeypatch.setattr(image_scan.ImageScans, "_layers", broken)
    faked.next(idle=False)
    faked.now += image_import.NO_ROOM_RETRY
    assert faked.next(idle=False).scanned_at == faked.now
    assert faked.scanner.scans == ["sif"]
    faked.schedule(fake, "cloud")
    assert job.state is ComputeJobState.STARTING, job.state_reason
    on_copy = submit(name="on the copy")
    faked.schedule(fake)
    assert on_copy.state is ComputeJobState.QUEUED  # the copy's layers were never seen


# -- A config that is too big ----------------------------------------------------------------------------------------


def test_a_config_that_is_too_big_is_never_fetched_or_tried_again(db_session, submit, worker, registry, fake) -> None:
    manifest, blobs = manifest_of([layer(a=b"x")])
    manifest["config"]["size"] = image_scanner.MAX_CONFIG_BYTES + 1
    body = json.dumps(manifest).encode()
    media_type = "application/vnd.oci.image.manifest.v1+json"
    registry.images[PINNED] = PulledImage([PulledManifest(DIGEST, media_type, body)], [])
    registry.blobs |= blobs
    job = submit("cloud")
    row = worker.build()
    assert row.state == IMPORT_FAILED and row.attempts == 1 and "Its config has 8 MB" in row.error
    assert ("blob", manifest["config"]["digest"]) not in registry.calls
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.FAILED and "too big for Krater" in job.state_reason


def test_a_stored_image_with_a_config_that_is_too_big_fails_at_once(submit, faked, fake, monkeypatch) -> None:
    job = submit()
    assert faked.copy(scan=False).ready
    monkeypatch.setattr(image_scanner, "MAX_CONFIG_BYTES", 1)
    scan = faked.next()
    assert scan.gave_up and scan.attempts == 1 and "Its config has" in scan.error
    faked.schedule(fake)
    assert job.state is ComputeJobState.FAILED


@pytest.mark.parametrize("content", [sif(tar(app__id_key=KEY)), sif(tar(packages=b"torch")), sif(tar(a=b"x"))])
def test_a_sif_from_a_definition_file_is_scanned_before_its_job_runs(
    db_session, member, admin, project, worker, fake, content, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "compute_definition_files", True)
    definition = definitions._approved(db_session, member, admin, project)
    builder = definitions.FakeDefinitionBuilder()
    build = definitions._ready(db_session, admin, definition, worker.store, builder, content=content)
    job = definitions._submit(db_session, member, project, definition)
    worker.schedule(fake, "cloud")
    assert job.state is ComputeJobState.QUEUED and "is scanning its image" in job.state_reason

    scan = worker.next(idle=False)
    assert scan.digest == f"sha256:{build.sif_sha256}" and scan.attempts == 0
    worker.schedule(fake, "cloud")
    if scan.blocked:
        assert job.state is ComputeJobState.FAILED and _started(db_session) == 0
    else:
        assert job.state is ComputeJobState.STARTING, job.state_reason


def test_a_scan_that_blocks_while_the_pass_searches_starts_nothing(
    db_session, submit, faked, fake, monkeypatch
) -> None:
    job = submit()
    faked.copy()
    choose = offers.choose

    def blocked_meanwhile(*args, **kwargs):
        db_session.execute(
            sa.text("UPDATE image_scans SET blocked = 'private_key', secrets = CAST(:found AS jsonb)"),
            {"found": json.dumps([SECRET_FOUND])},
        )
        return choose(*args, **kwargs)

    monkeypatch.setattr(offers, "choose", blocked_meanwhile)
    faked.schedule(fake)
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0


# -- The rescan ------------------------------------------------------------------------------------------------------


def test_the_rescan_finds_what_the_database_learned_later(
    db_session, submit, worker, tools, registry, fake, fixable_blocks
) -> None:
    tools.publish([], NOW)
    publish(registry, [layer(packages=b"torch")])
    running = submit()
    assert worker.copy().ready
    worker.schedule(fake)
    row = _instance(db_session, running)
    fake.set_status(row.provider_instance_id, "running")
    worker.now = NOW + timedelta(minutes=5)
    worker.schedule(fake)
    _runner_starts(db_session, fake, row, worker.now)
    queued = submit(name="queued")

    assert worker.next() is None  # its scan is new
    _scan_row(db_session).layers_at = worker.now - image_scan.RESCAN_AFTER
    (tools.work / image_scanner.DB_FOLDER).rename(tools.bin / "yesterdays")
    tools.publish([FIXABLE], worker.now)
    assert worker.next(idle=False) is None  # an import goes first
    assert ops_alerts._images_blocked(db_session, worker.settings, worker.now) is None
    scan = worker.next()
    assert scan.vulnerabilities == [FIXABLE] and scan.blocked_later_at == worker.now

    said = ops_alerts._images_blocked(db_session, worker.settings, worker.now)
    assert said.startswith("1 image(s)") and "/admin/images#scans" in said and "torch" not in said
    assert ops_alerts._images_blocked(db_session, Settings(), worker.now) is None
    worker.now += timedelta(minutes=1)
    worker.schedule(fake)
    db_session.refresh(running)
    assert running.state is ComputeJobState.RUNNING  # it goes on
    assert queued.state is ComputeJobState.FAILED and "CVE-1" in queued.state_reason
    new = submit(name="new")
    worker.schedule(fake)
    assert new.state is ComputeJobState.FAILED and _started(db_session) == 1


def test_one_image_an_hour_is_scanned_again(db_session, submit, faked, other_project) -> None:
    submit()
    submit(project=other_project)
    faked.copy()
    faked.copy()
    assert len(faked.scanner.scans) == 2
    faked.now += image_scan.RESCAN_AFTER
    first = faked.next()
    assert faked.next() is None
    faked.now += image_scan.RESCAN_PAUSE
    assert faked.next().id != first.id
    faked.now += image_scan.RESCAN_PAUSE
    assert faked.next() is None  # both are fresh
    assert len(faked.scanner.scans) == 4


def test_a_sifs_rescan_keeps_what_its_layers_had(db_session, submit, faked) -> None:
    """The SIF doesn't have a file that a later layer deleted, so its scan says nothing about one."""
    warned = {"type": "aws-access-key-id", "title": "AWS Access Key ID", "path": "/deleted"}
    faked.scanner.findings = Findings([warned], [], "Fake 1")
    submit("cloud")
    assert faked.build().ready
    faked.now += image_scan.RESCAN_AFTER
    faked.scanner.findings = Findings([], [FIXABLE], "Fake 2")
    scan = faked.next()
    assert faked.scanner.scans == ["layers", "sif"]
    assert scan.secrets == [warned] and scan.vulnerabilities == [FIXABLE] and scan.scanner == "Fake 2"


@pytest.mark.parametrize("ran", [True, False])
def test_a_first_scan_that_blocks_an_image_that_jobs_used_tells_an_admin(db_session, submit, faked, ran) -> None:
    job = submit()
    assert faked.copy(scan=False).ready
    job.attempts = int(ran)
    db_session.commit()
    faked.scanner.findings = Findings([SECRET_FOUND], [], "Fake 1")
    assert faked.next().blocked
    assert (ops_alerts._images_blocked(db_session, faked.settings, faked.now) is not None) is ran


def test_a_key_in_an_image_that_was_blocked_already_tells_an_admin(db_session, submit, faked, fixable_blocks) -> None:
    submit()
    assert faked.copy(scan=False).ready
    faked.scanner.findings = Findings([], [FIXABLE], "Fake 1")
    assert faked.next().blocked_later_at is None
    faked.now += image_scan.RESCAN_AFTER
    assert faked.next().blocked_later_at is None  # the same as before
    faked.now += image_scan.RESCAN_AFTER
    faked.scanner.findings = Findings([SECRET_FOUND], [FIXABLE], "Fake 1")
    assert faked.next().blocked_later_at == faked.now
    assert ops_alerts._images_blocked(db_session, faked.settings, faked.now) is not None


def test_a_finished_projects_images_arent_scanned_again(db_session, submit, faked, project) -> None:
    submit()
    faked.copy()
    db_session.execute(sa.text("UPDATE projects SET status = 'completed'"))
    db_session.expire_all()
    faked.now += image_scan.RESCAN_AFTER
    assert faked.next() is None


def test_a_job_that_fails_can_be_submitted_again_once_the_image_is_allowed(
    db_session, submit, worker, registry, fake, fixable_blocks
) -> None:
    publish(registry, [layer(packages=b"torch")])
    submit()
    worker.copy()
    worker.schedule(fake)
    scan = _scan_row(db_session)
    scan.allowed = [image_scan.vulnerability_key(FIXABLE)]
    image_scan.judge(scan)
    db_session.commit()
    job = submit(name="again")
    assert worker.copy().state == IMPORT_READY
    worker.schedule(fake)
    assert job.state is ComputeJobState.STARTING, job.state_reason


def test_a_copy_of_a_plain_manifest_is_scanned_from_the_storage(db_session, submit, worker, registry) -> None:
    """An image with no index: its own digest names the manifest."""
    manifest, blobs = manifest_of([layer(app__id_key=KEY)])
    registry.images[PINNED] = PulledImage(
        [PulledManifest(DIGEST, "application/vnd.oci.image.manifest.v1+json", json.dumps(manifest).encode())],
        [Blob(each, len(content)) for each, content in blobs.items()],
    )
    registry.blobs |= blobs
    submit()
    worker.copy(scan=False)
    assert worker.next().secrets == [SECRET_FOUND]
