"""The worker's `image_import` task (`krater.compute.image_import`)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from krater.config import get_settings
from krater.models.image_import import IMPORT_FAILED, IMPORT_READY
from krater.services import ops_alerts
from krater.worker import app as worker_app


def test_every_failure_the_worker_reports_has_an_alert_rule() -> None:
    # An unknown key raises inside `_report_failure`, which swallows it: the alert would silently never open.
    keys = set(re.findall(r'_report_failure\(\s*"([a-z_]+)"', Path(worker_app.__file__).read_text()))
    assert "image_import" in keys
    assert keys <= set(ops_alerts.FAILURE_RULES)


def test_image_import_does_nothing_with_imports_off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", False)
    with patch("krater.worker.app.compute_image_import.run_next") as run_next:
        worker_app.image_import(0)
    run_next.assert_not_called()


def test_a_failed_imports_alert_names_the_import_and_not_the_image(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    failed = SimpleNamespace(
        state=IMPORT_FAILED, id="imp-1", project_id="proj-1", source_image="ghcr.io/a/b:v1", error="ghcr.io/a/b: nope"
    )
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_import.run_next", return_value=failed),
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(0)
    key, message = report.call_args.args
    assert key == "image_import" and "imp-1" in message and "proj-1" in message
    assert "ghcr.io" not in message


def test_a_task_that_breaks_alerts_without_the_errors_text(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    broke = RuntimeError("UPDATE image_imports SET source_image='ghcr.io/a/b:v1'")
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_import.run_next", side_effect=broke),
        patch("krater.worker.app.logger") as log,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(0)
    report.assert_called_once_with("image_import", "The import task stopped on a RuntimeError.")
    assert "ghcr.io" not in str(log.mock_calls)


def test_a_ready_import_raises_no_alert(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_import.run_next", return_value=SimpleNamespace(state=IMPORT_READY)),
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(0)
    report.assert_not_called()


def test_one_failed_import_opens_the_alert(db_session) -> None:
    from datetime import UTC, datetime

    from krater.models import OpsAlert

    ops_alerts.record_failure(db_session, "image_import", "Import x failed", now=datetime(2026, 12, 21, tzinfo=UTC))
    db_session.flush()
    row = db_session.get(OpsAlert, "task:image_import") or db_session.query(OpsAlert).one()
    assert row.opened_at is not None


@pytest.mark.parametrize("guarded", [False, True])
def test_in_production_only_a_worker_behind_the_egress_proxy_builds(monkeypatch, guarded: bool) -> None:
    monkeypatch.setattr(get_settings(), "env", "production")
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    monkeypatch.setattr(get_settings(), "compute_image_egress_guarded", guarded)
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_import.run_next", return_value=None) as run_next,
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(0)
    assert run_next.called is guarded
    assert report.called is not guarded


def test_every_queue_has_a_worker_and_a_build_never_shares_the_schedulers() -> None:
    services = yaml.safe_load(Path("docker-compose.yml").read_text())["services"]
    served = {
        name: {each.removeprefix("--queues=") for each in service["command"] if each.startswith("--queues=")}
        for name, service in services.items()
        if "worker" in (service.get("command") or [])
    }
    assert served == {"worker": {"default"}, "import-worker": {"images"}}
    used = {task.queue for task in worker_app.app.tasks.values()} - {"builtin"}  # procrastinate's own, never deferred
    assert used == {"default", "images"}


def test_the_import_worker_has_no_way_out_but_the_proxy() -> None:
    compose = yaml.safe_load(Path("docker-compose.yml").read_text())
    assert compose["networks"]["imports"]["internal"] is True
    on_it = {name for name, service in compose["services"].items() if "imports" in service.get("networks", [])}
    assert on_it == {"import-worker", "egress-proxy"}
    assert compose["services"]["import-worker"]["networks"] == ["imports"]
