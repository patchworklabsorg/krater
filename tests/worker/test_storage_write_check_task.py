"""The `storage_write_check` periodic task: which buckets it writes to, and what it tells the admin alerts."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from krater.services import ops_alerts
from krater.storage import FakeObjectStore
from krater.worker.app import STORAGE_WRITES_LOCK, app, storage_write_check


@pytest.fixture
def seams():
    with (
        patch("krater.worker.app.get_object_store") as screenshots,
        patch("krater.worker.app.get_compute_store") as compute,
        patch("krater.worker.app.get_job_image_store") as images,
        patch("krater.worker.app.compute_watch.failed_writes", return_value=None) as failed_writes,
        patch("krater.worker.app.ops_alerts.record_success") as success,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure") as report,
    ):
        for factory in (screenshots, compute, images):
            factory.return_value = FakeObjectStore()
        yield {"compute": compute, "images": images, "writes": failed_writes, "success": success, "report": report}


def test_it_runs_every_five_minutes_under_a_lock() -> None:
    assert app.periodic_registry.periodic_tasks[("storage_write_check", "")].cron == "*/5 * * * *"
    assert storage_write_check.lock == storage_write_check.queueing_lock == STORAGE_WRITES_LOCK
    assert ops_alerts.FAILURE_RULES["storage_writes"].clears_on_success


def test_it_checks_every_bucket_and_a_shared_one_once(seams) -> None:
    storage_write_check.func(timestamp=0)
    assert set(seams["writes"].call_args.args[0]) == {"screenshots", "checkpoints and outputs", "job images"}

    seams["images"].return_value = seams["compute"].return_value
    storage_write_check.func(timestamp=0)
    assert set(seams["writes"].call_args.args[0]) == {"screenshots", "checkpoints and outputs"}
    assert seams["success"].call_count == 2 and seams["success"].call_args.args[1] == "storage_writes"
    seams["report"].assert_not_called()


def test_a_refused_write_counts_towards_the_alert(seams) -> None:
    seams["writes"].return_value = "job images: refused"
    storage_write_check.func(timestamp=0)
    seams["report"].assert_called_once_with("storage_writes", "job images: refused")
    seams["success"].assert_not_called()


def test_a_check_that_cannot_start_counts_too(seams) -> None:
    seams["compute"].side_effect = ValueError("Invalid endpoint")
    storage_write_check.func(timestamp=0)
    assert seams["report"].call_args.args[0] == "storage_writes"
    assert "Invalid endpoint" in seams["report"].call_args.args[1]
    seams["success"].assert_not_called()
