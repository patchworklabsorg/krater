"""The `compute_schedule` periodic task: every minute, under a lock, and only with a provider in KRATER_COMPUTE_MODE."""

from __future__ import annotations

import dataclasses
from unittest.mock import DEFAULT, patch

from krater.compute.scheduler import PassResult
from krater.config import get_settings
from krater.registry import scheduler_registry
from krater.slack import SlackError
from krater.storage import get_job_image_store
from krater.worker.app import COMPUTE_SCHEDULER_LOCK, app, compute_schedule, compute_schedule_clusters


def test_compute_schedule_runs_every_minute_under_a_lock() -> None:
    periodic_task = app.periodic_registry.periodic_tasks[("compute_schedule", "")]

    assert periodic_task.cron == "* * * * *"
    assert compute_schedule.lock == COMPUTE_SCHEDULER_LOCK
    assert compute_schedule.queueing_lock == COMPUTE_SCHEDULER_LOCK


def test_compute_schedule_does_nothing_with_compute_off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    with (
        patch("krater.vast.get_vast_client") as mock_client,
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
    ):
        compute_schedule.func(timestamp=1_791_700_000)

        mock_client.assert_not_called()
        mock_scheduler.run_pass.assert_not_called()


def test_compute_schedule_does_nothing_without_a_provider_client(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.providers.get_provider", return_value=None),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
    ):
        compute_schedule.func(timestamp=1_791_700_000)

        mock_scheduler.run_pass.assert_not_called()


def test_compute_schedule_runs_a_pass(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.providers.get_provider") as mock_client,
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker") as mock_sessionmaker,
        patch("krater.worker.app.slack_notify"),
    ):
        session = mock_sessionmaker.return_value.return_value
        mock_scheduler.run_pass.return_value = PassResult()
        compute_schedule.func(timestamp=1_791_700_000)

        args, kwargs = mock_scheduler.run_pass.call_args
        assert args[0] is session and args[1] is mock_client.return_value
        assert kwargs["registry"] is scheduler_registry()  # the one that leaves a slow registry alone
        session.close.assert_called_once()
        assert kwargs["image_store"] is None  # imports are off
        for setting in ("compute_image_imports", "compute_definition_files"):
            monkeypatch.setattr(get_settings(), setting, True)
            compute_schedule.func(timestamp=1_791_700_000)
            assert mock_scheduler.run_pass.call_args.kwargs["image_store"] is get_job_image_store()
            monkeypatch.setattr(get_settings(), setting, False)


def test_a_pass_with_provider_errors_counts_towards_the_admin_alert(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.providers.get_provider"),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.slack_notify"),
        patch("krater.worker.app._report_failure") as mock_report,
    ):
        mock_scheduler.run_pass.return_value = PassResult(
            errors=5, problems=[f"watching instance {n}: VastUnavailableError: boom" for n in range(5)]
        )
        compute_schedule.func(timestamp=1_791_700_000)

    key, message = mock_report.call_args.args
    assert key == "compute_schedule"
    # What failed and why, not "see the worker's log": the first few, and a count of the rest.
    assert message.startswith("5 provider errors in one pass: watching instance 0: VastUnavailableError: boom; ")
    assert "watching instance 2" in message and "watching instance 3" not in message
    assert message.endswith("and 2 more (see the worker's log)")


def test_a_failed_pass_reports_its_root_cause(monkeypatch) -> None:
    import socket

    from krater.vast import VastUnavailableError

    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    try:
        try:
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        except socket.gaierror as exc:
            raise VastUnavailableError("could not reach Vast for GET /api/v1/instances/: ConnectError") from exc
    except VastUnavailableError as exc:
        error = exc
    with (
        patch("krater.providers.get_provider"),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure") as mock_report,
    ):
        mock_scheduler.run_pass.side_effect = error
        compute_schedule.func(timestamp=1_791_700_000)

    _, message = mock_report.call_args.args
    assert "ConnectError (gaierror: [Errno " in message and "Temporary failure in name resolution" in message
    assert "DNS lookup failed" in message


def test_compute_schedule_posts_budget_notices_right_after_the_pass(monkeypatch) -> None:
    """A final budget warning that waited for the 10-minute Slack reconcile could arrive after the stop."""
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    calls: list[str] = []
    with (
        patch("krater.providers.get_provider"),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.slack_notify") as mock_slack_notify,
    ):
        mock_scheduler.run_pass.side_effect = lambda *a, **k: calls.append("pass") or PassResult()
        mock_slack_notify.sync_budget_notifications.side_effect = lambda *a, **k: calls.append("notices")
        compute_schedule.func(timestamp=1_791_700_000)

    assert calls == ["pass", "notices"]


def test_a_slack_failure_after_the_pass_is_logged_and_rolled_back(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.providers.get_provider"),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker") as mock_sessionmaker,
        patch("krater.worker.app.slack_notify") as mock_slack_notify,
    ):
        mock_scheduler.run_pass.return_value = PassResult()
        mock_slack_notify.sync_budget_notifications.side_effect = SlackError("slack is down")
        session = mock_sessionmaker.return_value.return_value
        compute_schedule.func(timestamp=1_791_700_000)

        session.rollback.assert_called_once()
        session.close.assert_called_once()


def test_compute_reconcile_runs_hourly_under_the_scheduler_lock(monkeypatch) -> None:
    from krater.worker.app import compute_reconcile

    periodic_task = app.periodic_registry.periodic_tasks[("compute_reconcile", "")]
    assert periodic_task.cron == "7 * * * *"
    assert compute_reconcile.lock == COMPUTE_SCHEDULER_LOCK

    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    with patch("krater.worker.app.compute_reconciler") as mock_reconciler:
        compute_reconcile.func(timestamp=1_791_700_000)
        mock_reconciler.run.assert_not_called()


def test_compute_storage_cleanup_is_hourly_and_only_with_vast(monkeypatch) -> None:
    from krater.worker.app import compute_storage_cleanup

    assert app.periodic_registry.periodic_tasks[("compute_storage_cleanup", "")].cron == "37 * * * *"
    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    with patch("krater.worker.app.compute_storage") as mock_cleanup:
        compute_storage_cleanup.func(timestamp=1_791_700_000)
        mock_cleanup.abort_abandoned_uploads.assert_not_called()


def test_the_storage_cleanup_never_overlaps_itself() -> None:
    from krater.worker.app import STORAGE_CLEANUP_LOCK, compute_storage_cleanup

    assert compute_storage_cleanup.lock == compute_storage_cleanup.queueing_lock == STORAGE_CLEANUP_LOCK


def test_unused_images_go_with_compute_off_and_an_error_still_leaves_the_storage_counted(monkeypatch) -> None:
    from krater.compute.image_cleanup import Deleted
    from krater.storage import StorageUnavailableError
    from krater.worker.app import compute_storage_cleanup

    monkeypatch.setattr(get_settings(), "compute_mode", "off")
    broken = StorageUnavailableError("could not delete")
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.get_compute_store") as compute,
        patch("krater.worker.app.get_job_image_store") as images,
        patch("krater.worker.app.compute_watch") as watch,
        patch("krater.worker.app.image_cleanup.release_builds") as release_builds,
        patch("krater.worker.app.image_cleanup.delete_unused") as delete_unused,
        patch("krater.worker.app._report_failure") as report,
    ):
        delete_unused.return_value = Deleted(objects=1)
        # The database goes first: the files of a released build go in the same run.
        delete_unused.side_effect = lambda *_: release_builds.assert_called() or DEFAULT
        compute_storage_cleanup.func(timestamp=1_791_700_000)
        report.assert_not_called()
        # The images' own store, when they have one.
        assert watch.delete_due_files.call_args.args[1:] == (compute.return_value, images.return_value)
        assert delete_unused.call_args.args[1] is images.return_value
        assert watch.record_storage.call_args.args[3] is images.return_value
        assert watch.record_storage.call_args.kwargs["job_images_apart"] is False

        delete_unused.return_value = Deleted(error=broken)
        compute_storage_cleanup.func(timestamp=1_791_700_000)
        assert (watch.record_storage.call_count, report.call_count) == (2, 1)

        delete_unused.return_value = Deleted()
        watch.delete_due_files.side_effect = broken
        compute_storage_cleanup.func(timestamp=1_791_700_000)
    assert (delete_unused.call_count, watch.record_storage.call_count, report.call_count) == (3, 3, 2)
    assert report.call_args.args[0] == "compute_storage_cleanup"


def test_any_error_of_the_storage_cleanup_or_the_checkpoint_watch_counts_towards_the_admin_alert(monkeypatch) -> None:
    from krater.services.ops_alerts import FAILURE_RULES
    from krater.worker.app import compute_checkpoint_watch, compute_storage_cleanup

    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.worker.app.get_sessionmaker") as sessions,
        patch("krater.worker.app.get_compute_store"),
        patch("krater.worker.app.get_job_image_store"),
        patch("krater.worker.app.compute_watch") as watch,
        patch("krater.worker.app.checkpoint_watch") as checkpoints,
        patch("krater.worker.app._report_failure") as report,
    ):
        watch.delete_due_files.side_effect = checkpoints.warn_overdue.side_effect = RuntimeError("boom")
        compute_storage_cleanup.func(timestamp=1_791_700_000)
        compute_checkpoint_watch.func(timestamp=1_791_700_000)
        assert sessions.return_value.return_value.rollback.call_count == 2

    reported = [call.args[0] for call in report.call_args_list]
    assert reported == ["compute_storage_cleanup", "compute_checkpoint_watch"]
    assert set(reported) <= set(FAILURE_RULES)


def test_compute_reconcile_skips_a_provider_that_reports_no_charges(monkeypatch) -> None:
    from krater import providers
    from krater.worker.app import compute_reconcile

    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    vast = providers.registered()["vast"]
    no_charges = dataclasses.replace(vast, capabilities=dataclasses.replace(vast.capabilities, charges=False))
    with (
        patch.dict(providers._REGISTRY, {"vast": no_charges}),
        patch("krater.worker.app.compute_reconciler") as mock_reconciler,
    ):
        compute_reconcile.func(timestamp=1_791_700_000)
        mock_reconciler.run.assert_not_called()


def test_compute_metrics_cleanup_is_daily_and_keeps_the_retention_setting(monkeypatch) -> None:
    from krater.worker.app import compute_metrics_cleanup

    assert app.periodic_registry.periodic_tasks[("compute_metrics_cleanup", "")].cron == "23 4 * * *"
    monkeypatch.setattr(get_settings(), "compute_mode", "off")  # rows from when compute was on still go
    monkeypatch.setattr(get_settings(), "compute_metrics_retention_days", 9)
    with (
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.compute_metrics") as mock_metrics,
    ):
        mock_metrics.delete_old.return_value = 0
        compute_metrics_cleanup.func(timestamp=1_791_700_000)
        assert mock_metrics.delete_old.call_args.kwargs["days"] == 9


def test_between_the_passes_only_clusters_that_wait_are_looked_at(monkeypatch) -> None:
    assert app.periodic_registry.periodic_tasks[("compute_schedule_clusters", "")].cron == "* * * * * 20,40"
    assert compute_schedule_clusters.lock == COMPUTE_SCHEDULER_LOCK
    monkeypatch.setattr(get_settings(), "compute_mode", "vast")
    with (
        patch("krater.providers.get_provider"),
        patch("krater.worker.app.compute_scheduler") as mock_scheduler,
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app.slack_notify"),
        patch("krater.worker.app.clusters.in_motion", return_value=False) as in_motion,
    ):
        mock_scheduler.run_pass.return_value = PassResult()
        compute_schedule_clusters.func(timestamp=1_791_700_000)
        mock_scheduler.run_pass.assert_not_called()

        in_motion.return_value = True
        compute_schedule_clusters.func(timestamp=1_791_700_000)
        assert mock_scheduler.run_pass.call_args.kwargs["only_clusters"] is True
