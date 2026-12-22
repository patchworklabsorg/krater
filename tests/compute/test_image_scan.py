"""What an image's scan means for the jobs on it (`krater.compute.image_scan`, `KRATER_COMPUTE_IMAGE_SCANS`)."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest
import sqlalchemy as sa
from pydantic import ValidationError

from krater.compute import image_copy, image_import, image_scan, image_scanner, offers
from krater.compute.image_import import ApptainerBuilder, NotReady
from krater.compute.image_scanner import CONFIG_NAME, FakeScanner, Findings, TrivyScanner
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

HOST = "https://krater.example.org"
SECRET_FOUND = {"type": "private-key", "title": "Asymmetric Private Key", "path": "/app/id_key"}
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def on(imports_on, sif_cloud, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_scans", True)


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
    assert Settings().compute_image_scans is False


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
def test_a_fixable_finding_blocks(db_session, submit, worker, registry, fake, provider) -> None:
    publish(registry, [layer(packages=b"torch bash")])
    job = submit(provider)
    row = worker.copy() if provider == "vast" else worker.build()
    worker.schedule(fake, provider)
    assert row.state == IMPORT_FAILED
    assert job.state is ComputeJobState.FAILED and _started(db_session) == 0
    assert "torch 1.0 (fixed in 2.0, CVE-1)" in job.state_reason and "bash" not in job.state_reason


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


def test_a_refusal_names_each_package_once_and_the_worst_first() -> None:
    found = [FIXABLE | {"id": f"CVE-{n}", "package": f"p{n // 2}"} for n in range(10)]
    scan = ImageScan(secrets=[], vulnerabilities=found, allowed=[])
    image_scan.judge(scan)
    said = image_scan.refusal(scan)
    assert (
        "p0 1.0 (fixed in 2.0, CVE-0), p1 1.0 (fixed in 2.0, CVE-2), p2 1.0 (fixed in 2.0, CVE-4), and 2 more" in said
    )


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
        assert worker.next().attempts == attempt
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
    assert worker.next().scanned_at == worker.now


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


def test_the_rescan_finds_what_the_database_learned_later(db_session, submit, worker, tools, registry, fake) -> None:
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
    _scan_row(db_session).scanned_at = worker.now - image_scan.RESCAN_AFTER
    (tools.work / image_scanner.DB_FOLDER).rename(tools.bin / "yesterdays")
    tools.publish([FIXABLE], worker.now)
    assert worker.next(idle=False) is None  # an import goes first
    assert ops_alerts._images_blocked(db_session, worker.settings, worker.now) is None
    scan = worker.next()
    assert scan.vulnerabilities == [FIXABLE] and scan.blocked_later_at == worker.now

    said = ops_alerts._images_blocked(db_session, worker.settings, worker.now)
    assert said.startswith("1 image(s)") and "`image_scans`" in said and "torch" not in said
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


def test_a_finished_projects_images_arent_scanned_again(db_session, submit, faked, project) -> None:
    submit()
    faked.copy()
    db_session.execute(sa.text("UPDATE projects SET status = 'completed'"))
    db_session.expire_all()
    faked.now += image_scan.RESCAN_AFTER
    assert faked.next() is None


def test_a_job_that_fails_can_be_submitted_again_once_the_image_is_allowed(
    db_session, submit, worker, registry, fake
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
