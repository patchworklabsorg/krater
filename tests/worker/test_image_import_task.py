"""The worker's `image_import` task (`krater.compute.image_import`)."""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from procrastinate.testing import InMemoryConnector

from krater.compute import egress_guard, image_import, image_signing
from krater.config import get_settings
from krater.models.image_import import IMPORT_FAILED, IMPORT_READY
from krater.services import ops_alerts
from krater.worker import app as worker_app
from krater.worker import imports as import_worker
from krater.worker.imports import ImportWorker

CONTEXT = SimpleNamespace(should_abort=lambda: False)
PROXY = "http://egress-proxy:3128"


def test_every_failure_the_worker_reports_has_an_alert_rule() -> None:
    # An unknown key raises inside `_report_failure`, which swallows it: the alert would silently never open.
    keys = set(re.findall(r'_report_failure\(\s*"([a-z_]+)"', Path(worker_app.__file__).read_text()))
    assert "image_import" in keys
    assert keys <= set(ops_alerts.FAILURE_RULES)


def test_image_import_does_nothing_with_imports_off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", False)
    with patch("krater.worker.app.compute_image_import.run_next") as run_next:
        worker_app.image_import(CONTEXT, 0)
    run_next.assert_not_called()


def test_a_failed_imports_alert_names_the_import_and_not_the_image(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    failed = SimpleNamespace(
        state=IMPORT_FAILED, id="imp-1", project_id="proj-1", source_image="ghcr.io/a/b:v1", error="ghcr.io/a/b: nope"
    )
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_copy.run_next", return_value=None),
        patch("krater.worker.app.compute_image_import.run_next", return_value=failed),
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
    key, message = report.call_args.args
    assert key == "image_import" and "imp-1" in message and "proj-1" in message
    assert f"{get_settings().base_url}/admin/images?state=failed#imports" in message
    assert "ghcr.io" not in message


def test_a_failed_copys_alert_names_the_copy_and_not_the_image(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    failed = SimpleNamespace(state=IMPORT_FAILED, id="copy-1", project_id="proj-1", source_image="ghcr.io/a/b:v1")
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_copy.run_next", return_value=failed),
        patch("krater.worker.app.compute_image_import.run_next", return_value=None) as build,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
    key, message = report.call_args.args
    assert key == "image_import" and "copy-1" in message and "ghcr.io" not in message
    build.assert_called_once()  # a failed copy doesn't stop the SIF builds


def test_a_task_that_breaks_alerts_without_the_errors_text(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    broke = RuntimeError("UPDATE image_imports SET source_image='ghcr.io/a/b:v1'")
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_copy.run_next", return_value=None),
        patch("krater.worker.app.compute_image_import.run_next", side_effect=broke),
        patch("krater.worker.app.logger") as log,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
    report.assert_called_once_with("image_import", "The import task stopped on a RuntimeError.")
    assert "ghcr.io" not in str(log.mock_calls)


def test_a_ready_import_raises_no_alert(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_copy.run_next", return_value=None),
        patch("krater.worker.app.compute_image_import.run_next", return_value=SimpleNamespace(state=IMPORT_READY)),
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
    report.assert_not_called()


def test_one_failed_import_opens_the_alert(db_session) -> None:
    from datetime import UTC, datetime

    from krater.models import OpsAlert

    ops_alerts.record_failure(db_session, "image_import", "Import x failed", now=datetime(2026, 12, 21, tzinfo=UTC))
    db_session.flush()
    row = db_session.get(OpsAlert, "task:image_import") or db_session.query(OpsAlert).one()
    assert row.opened_at is not None


@pytest.fixture
def run_next(monkeypatch):
    """The task with imports on, as far as `run_next`."""
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.get_registry", return_value="the checking registry"),
        patch("krater.worker.app.compute_image_copy.run_next", return_value=None),
        patch("krater.worker.app.compute_image_import.run_next", return_value=None) as run_next,
    ):
        yield run_next


@pytest.mark.parametrize(
    ("env", "guarded", "proxy", "builds"),
    [
        ("production", True, PROXY, True),
        ("production", False, PROXY, False),
        ("production", True, "", False),
        ("production", False, "", False),
        ("development", True, "", False),
        ("development", False, "", True),
    ],
)
def test_only_a_worker_with_both_egress_settings_builds(monkeypatch, run_next, env, guarded, proxy, builds) -> None:
    monkeypatch.setattr(get_settings(), "env", env)
    monkeypatch.setattr(get_settings(), "compute_image_egress_guarded", guarded)
    monkeypatch.setattr(get_settings(), "compute_image_egress_proxy", proxy)
    with patch("krater.worker.app._report_failure") as report:
        worker_app.image_import(CONTEXT, 0)
    assert run_next.called is builds
    assert report.called is not builds


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
def test_a_guarded_worker_proves_it_before_a_build(monkeypatch, run_next, tmp_path: Path) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_egress_guarded", True)
    monkeypatch.setattr(get_settings(), "compute_image_egress_proxy", PROXY)
    monkeypatch.setattr(get_settings(), "compute_image_work_dir", str(tmp_path))
    (tmp_path / "krater-sif-old").mkdir()
    run_next.side_effect = lambda *_, prepare, **__: prepare()
    with (
        patch("krater.worker.app.egress_guard.prove", side_effect=egress_guard.Unguarded("It is open.")) as prove,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
        assert "It is open." in report.call_args.args[1]
        prove.side_effect = None
        worker_app.image_import(CONTEXT, 0)
    prove.assert_called_with(PROXY)
    assert not (tmp_path / "krater-sif-old").exists() and report.call_count == 1


def test_a_guarded_worker_proves_it_before_a_copy_too_and_copies_through_the_proxy(monkeypatch, run_next) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_egress_guarded", True)
    monkeypatch.setattr(get_settings(), "compute_image_egress_proxy", PROXY)
    with (
        patch("krater.worker.app.egress_guard.prove", side_effect=egress_guard.Unguarded("It is open.")),
        patch("krater.worker.app.registry_behind_proxy", return_value="the proxied registry") as behind,
        patch("krater.worker.app.compute_image_copy.run_next", side_effect=lambda *_, prepare, **__: prepare()) as copy,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
    behind.assert_called_once_with(PROXY)
    assert copy.call_args.args[2] == "the proxied registry"
    assert copy.call_args.kwargs["should_stop"] is CONTEXT.should_abort
    assert "It is open." in report.call_args.args[1]
    run_next.assert_not_called()


def test_a_worker_that_stops_during_a_copy_starts_no_build(run_next) -> None:
    stopping = []
    context = SimpleNamespace(should_abort=lambda: bool(stopping))
    with patch("krater.worker.app.compute_image_copy.run_next", side_effect=lambda *_, **__: stopping.append(1)):
        worker_app.image_import(context, 0)
    run_next.assert_not_called()


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
def test_a_run_that_finds_the_work_folder_in_use_does_nothing(monkeypatch, run_next, tmp_path: Path) -> None:
    # The running build's worker looked dead, so its job's lock was freed.
    monkeypatch.setattr(get_settings(), "compute_image_work_dir", str(tmp_path))
    with image_import.work_folder(str(tmp_path)), patch("krater.worker.app._report_failure") as report:
        (tmp_path / "krater-sif-running").mkdir()
        worker_app.image_import(CONTEXT, 0)
        assert (tmp_path / "krater-sif-running").exists()
    run_next.assert_not_called()
    assert "still using" in report.call_args.args[1]


def test_a_worker_without_its_signing_key_builds_no_sif_and_copies_go_on(monkeypatch, run_next, tmp_path) -> None:
    key = tmp_path / "key.pem"
    public = image_signing.new_key(str(key))
    monkeypatch.setattr(get_settings(), "compute_image_signing_keys", [public])
    with (
        patch("krater.worker.app.compute_image_copy.run_next", return_value=None) as copy,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(CONTEXT, 0)
        run_next.assert_not_called()
        copy.assert_called_once()
        name, message = report.call_args.args
        assert name == "image_import" and "KRATER_COMPUTE_IMAGE_SIGNING_KEY_FILE" in message

        monkeypatch.setattr(get_settings(), "compute_image_signing_key_file", str(key))
        worker_app.image_import(CONTEXT, 0)
    assert run_next.call_args.kwargs["signer"].public == public and report.call_count == 1


def test_only_the_import_worker_gets_the_signing_key() -> None:
    services = yaml.safe_load((Path(__file__).parents[2] / "docker-compose.yml").read_text())["services"]
    has = {name for name, each in services.items() if "SIGNING_KEY_PATH" in yaml.safe_dump(each)}
    assert has == {"import-worker"}


def _run_worker(update_heartbeat, stop_after: float | None = None) -> tuple[ImportWorker, list]:
    """An import worker until it stops, with the jobs it queued. (The test connector's listener ends at once.)"""

    async def run() -> tuple[ImportWorker, list]:
        connector = InMemoryConnector()
        with worker_app.app.replace_connector(connector) as app:
            async with app.open_async():
                worker = ImportWorker(app, queues=["images"], update_heartbeat_interval=0.05, listen_notify=False)
                if stop_after:
                    asyncio.get_running_loop().call_later(stop_after, worker.stop)
                with patch("procrastinate.manager.JobManager.update_heartbeat", update_heartbeat):
                    await asyncio.wait_for(worker.run(), 5)
        return worker, list(connector.jobs.values())

    return asyncio.run(run())


def test_the_import_worker_stops_when_its_heartbeat_breaks() -> None:
    beat = AsyncMock(side_effect=[None, RuntimeError("the database went away")])
    worker, _ = _run_worker(beat)
    assert worker.broke and beat.await_count == 2


def test_the_import_worker_runs_until_told_to_stop_and_queues_nothing() -> None:
    beat = AsyncMock()
    worker, jobs = _run_worker(beat, stop_after=0.5)
    assert beat.await_count > 1 and not worker.broke and jobs == []


@pytest.mark.skipif(os.name == "nt", reason="the import worker's locks and tools are Linux")
@pytest.mark.parametrize("broke", [False, True])
def test_the_import_worker_clears_its_folder_at_start_and_exits_with_an_error_if_it_broke(
    monkeypatch, tmp_path: Path, broke: bool
) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_work_dir", str(tmp_path))
    (tmp_path / "krater-sif-old").mkdir()
    with patch("krater.worker.imports.ImportWorker") as worker, patch.object(worker_app.app, "open_async"):
        worker.return_value.run, worker.return_value.broke = AsyncMock(), broke
        assert import_worker.main() == int(broke)
    assert worker.call_args.kwargs == {"queues": ["images"], "concurrency": 2, "shutdown_graceful_timeout": 0}
    assert not (tmp_path / "krater-sif-old").exists()


def test_every_queue_has_a_worker_with_and_without_the_import_worker() -> None:
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    assert "--queues=${KRATER_WORKER_QUEUES:-default,images}" in services["worker"]["command"]
    assert services["import-worker"]["command"] == ["python", "-m", "krater.worker.imports"]
    used = {task.queue for task in worker_app.app.tasks.values()} - {"builtin"}  # procrastinate's own, never deferred
    assert used == {"default", "images"}


def test_without_the_profile_compose_makes_neither_the_import_worker_nor_its_network() -> None:
    # The network needs Docker Engine 28, so an older one must never have to make it.
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    assert {name for name, each in services.items() if "imports" in each.get("networks", [])} == {
        name for name, each in services.items() if each.get("profiles") == ["imports"]
    }


def test_the_import_worker_has_no_way_out_but_the_proxy() -> None:
    compose = yaml.safe_load(Path("docker-compose.yml").read_text())
    assert compose["networks"]["imports"]["internal"] is True
    on_it = {name for name, service in compose["services"].items() if "imports" in service.get("networks", [])}
    assert on_it == {"import-worker", "egress-proxy"}
    assert compose["services"]["import-worker"]["networks"] == ["imports"]


@pytest.fixture
def scans_on(run_next, monkeypatch):
    """The task with scans on: yields what it made of `ImageScans`."""
    monkeypatch.setattr(get_settings(), "compute_image_scans", True)
    monkeypatch.setattr(get_settings(), "compute_image_work_dir", "")
    with (
        patch("krater.worker.app.TrivyScanner") as scanner,
        patch("krater.worker.app.image_scan.ImageScans") as scans,
    ):
        scans.return_value.next.return_value = None
        scans.return_value.scanner = scanner.return_value
        yield scans.return_value


def test_with_scans_off_the_task_scans_nothing(run_next) -> None:
    with patch("krater.worker.app.TrivyScanner") as scanner:
        worker_app.image_import(CONTEXT, 0)
    scanner.assert_not_called()
    assert run_next.call_args.kwargs["scan"] is None


def test_with_scans_on_each_import_is_scanned_and_then_one_stored_image(scans_on, run_next) -> None:
    worker_app.image_import(CONTEXT, 0)
    assert run_next.call_args.kwargs["scan"] is scans_on.source
    assert worker_app.compute_image_copy.run_next.call_args.kwargs["scan"] is scans_on.copy
    assert scans_on.next.call_args.kwargs["idle"] is True
    run_next.call_args.kwargs["prepare"]()
    scans_on.scanner.prepare.assert_called_once()

    run_next.return_value = SimpleNamespace(state=IMPORT_READY)
    worker_app.image_import(CONTEXT, 0)
    assert scans_on.next.call_args.kwargs["idle"] is False


@pytest.mark.parametrize("blocked", [True, False])
def test_a_blocked_image_is_its_teams_to_fix(scans_on, run_next, blocked) -> None:
    run_next.return_value = SimpleNamespace(state=IMPORT_FAILED, id="i", project_id="p")
    scans_on.blocks.return_value = blocked
    with patch("krater.worker.app._report_failure") as report:
        worker_app.image_import(CONTEXT, 0)
    assert report.called is not blocked


@pytest.mark.parametrize("news", [True, False])
def test_a_stored_image_that_cant_be_scanned_opens_an_alert_after_its_last_try(scans_on, news) -> None:
    scans_on.next.return_value = SimpleNamespace(id="scan-1", project_id="p")
    scans_on.is_news.return_value = news
    with patch("krater.worker.app._report_failure") as report:
        worker_app.image_import(CONTEXT, 0)
    assert report.called is news
    if report.called:
        assert report.call_args.args[0] == "image_scan" and "scan-1" in report.call_args.args[1]
