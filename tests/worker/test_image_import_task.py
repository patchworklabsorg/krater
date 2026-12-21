"""The worker's `image_import` task (`krater.compute.image_import`)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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


def test_a_failed_import_tells_admins_why(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_image_imports", True)
    failed = SimpleNamespace(state=IMPORT_FAILED, source_image="ghcr.io/a/b:v1", source_digest="sha256:x", error="nope")
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_registry"),
        patch("krater.worker.app.compute_image_import.run_next", return_value=failed),
        patch("krater.worker.app._report_failure") as report,
    ):
        worker_app.image_import(0)
    report.assert_called_once_with("image_import", "Importing ghcr.io/a/b:v1 (sha256:x) failed: nope")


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

    ops_alerts.record_failure(db_session, "image_import", "Importing x failed", now=datetime(2026, 12, 21, tzinfo=UTC))
    db_session.flush()
    row = db_session.get(OpsAlert, "task:image_import") or db_session.query(OpsAlert).one()
    assert row.opened_at is not None
