"""Thin wiring tests for the Slack procrastinate tasks (`krater/worker/app.py`): registration, the
periodic schedule, and that each task calls through to the right service function. Mirrors
the actual logic is unit-tested in `tests/services/`.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from krater.config import get_settings
from krater.slack.errors import SlackUnavailableError
from krater.weave import WeaveUnavailableError
from krater.worker.app import (
    SLACK_RETRIES,
    app,
    slack_archive_channel,
    slack_invite_team,
    slack_notify_decision,
    slack_notify_revision_submitted,
    slack_post_admin_override,
    slack_process_approve,
    slack_process_reject,
    slack_reconcile,
    slack_remove_from_channel,
)


def test_slack_reconcile_is_registered_as_a_periodic_task() -> None:
    assert "slack_reconcile" in app.tasks
    periodic_task = app.periodic_registry.periodic_tasks[("slack_reconcile", "")]
    # `KRATER_SLACK_RECONCILE_INTERVAL_MINUTES` defaults to 10 (`krater/config.py`).
    assert periodic_task.cron == "*/10 * * * *"


def test_slack_reconcile_calls_through_to_the_service_function() -> None:
    with (
        patch("krater.worker.app.slack_notify.reconcile") as mock_reconcile,
        patch("krater.worker.app.get_slack_client") as mock_get_slack_client,
        patch("krater.worker.app.get_weave_client") as mock_get_weave_client,
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value
        mock_reconcile.return_value = []

        slack_reconcile.func(timestamp=123)

        mock_reconcile.assert_called_once_with(
            fake_session,
            mock_get_slack_client.return_value,
            mock_get_weave_client.return_value,
            feed_channel_id=get_settings().slack_feed_channel_id or None,
        )
        fake_session.close.assert_called_once()


def test_a_slack_reconcile_run_with_a_failed_step_counts_towards_the_slack_alert() -> None:
    with (
        patch("krater.worker.app.slack_notify.reconcile", return_value=["sync_reviewer_invites"]),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure") as mock_report,
    ):
        slack_reconcile.func(timestamp=123)

        key, message = mock_report.call_args.args
        assert key == "slack" and "sync_reviewer_invites" in message


def test_a_good_slack_reconcile_run_reports_nothing() -> None:
    with (
        patch("krater.worker.app.slack_notify.reconcile", return_value=[]),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure") as mock_report,
    ):
        slack_reconcile.func(timestamp=123)

        mock_report.assert_not_called()


def test_slack_notify_revision_submitted_looks_up_and_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_notify.notify_revision_submitted") as mock_notify,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value
        fake_revision = fake_session.get.return_value

        slack_notify_revision_submitted.func(revision_id="00000000-0000-0000-0000-000000000001")

        fake_session.get.assert_called_once()
        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["revision"] is fake_revision
        fake_session.commit.assert_called_once()


def test_slack_notify_revision_submitted_is_a_no_op_when_the_revision_is_gone() -> None:
    with (
        patch("krater.worker.app.slack_notify.notify_revision_submitted") as mock_notify,
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value
        fake_session.get.return_value = None

        slack_notify_revision_submitted.func(revision_id="00000000-0000-0000-0000-000000000001")

        mock_notify.assert_not_called()
        fake_session.close.assert_called_once()


def test_slack_notify_decision_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_notify.notify_decision") as mock_notify,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value

        slack_notify_decision.func(revision_id="00000000-0000-0000-0000-000000000001")

        mock_notify.assert_called_once()
        fake_session.commit.assert_called_once()


@pytest.mark.parametrize("down", [SlackUnavailableError("down"), WeaveUnavailableError("down")])
def test_a_decision_notice_that_fails_is_tried_again_later_and_not_for_ever(down: Exception) -> None:
    revision_id = "00000000-0000-0000-0000-000000000001"
    with (
        patch("krater.worker.app.slack_notify.notify_decision", side_effect=down),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure") as mock_report,
        patch.object(slack_notify_decision, "configure") as mock_configure,
    ):
        for attempt, wait in enumerate(SLACK_RETRIES):
            slack_notify_decision.func(revision_id=revision_id, attempt=attempt)
            mock_configure.assert_called_with(schedule_in={"seconds": wait.total_seconds()})
            mock_configure.return_value.defer.assert_called_with(revision_id=revision_id, attempt=attempt + 1)
        slack_notify_decision.func(revision_id=revision_id, attempt=len(SLACK_RETRIES))

    assert mock_configure.call_count == len(SLACK_RETRIES)
    assert mock_report.call_count == len(SLACK_RETRIES) + 1


@pytest.mark.parametrize("down", [SlackUnavailableError("down"), WeaveUnavailableError("down")])
@pytest.mark.parametrize("task, who", [(slack_invite_team, {}), (slack_remove_from_channel, {"user_id": f"{2:032d}"})])
def test_who_is_in_a_teams_channel_is_put_right_after_an_outage(task, who: dict, down: Exception) -> None:
    arguments = {"project_id": f"{1:032d}", **who}
    with (
        patch("krater.worker.app.slack_notify.ensure_channel", side_effect=down),
        patch("krater.worker.app.slack_notify.remove_from_channel", side_effect=down),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_sessionmaker,
        patch("krater.worker.app._report_failure") as mock_report,
        patch.object(task, "configure") as mock_configure,
    ):
        mock_sessionmaker.return_value.return_value.get.return_value.slack_channel_archived = False
        task.func(**arguments)
        task.func(**arguments, attempt=len(SLACK_RETRIES))

    mock_configure.assert_called_once_with(schedule_in={"seconds": SLACK_RETRIES[0].total_seconds()})
    mock_configure.return_value.defer.assert_called_once_with(**arguments, attempt=1)
    assert mock_report.call_count == 2


@pytest.mark.parametrize("task, extra", [(slack_process_approve, {}), (slack_process_reject, {"reason": "Too vague"})])
def test_a_decision_made_in_slack_is_told_later_when_telling_it_fails(task, extra: dict) -> None:
    revision_id = "00000000-0000-0000-0000-000000000001"
    with (
        patch("krater.worker.app.slack_reviews.process_approve", side_effect=SlackUnavailableError("down")),
        patch("krater.worker.app.slack_reviews.process_reject", side_effect=SlackUnavailableError("down")),
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker"),
        patch("krater.worker.app._report_failure"),
        patch.object(slack_notify_decision, "configure") as mock_configure,
    ):
        task.func(revision_id=revision_id, slack_user_id="U1", response_url="https://hooks.slack.test/r", **extra)

    mock_configure.return_value.defer.assert_called_once_with(revision_id=revision_id, attempt=1)


def test_slack_post_admin_override_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_notify.post_admin_override") as mock_notify,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client") as mock_weave,
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value
        mock_weave.return_value.get_user.return_value.name = "Ana"

        slack_post_admin_override.func(
            project_id="00000000-0000-0000-0000-000000000001", action="admin_approve", actor_sub="PWL1", reason="why"
        )

        mock_notify.assert_called_once()
        assert mock_notify.call_args.kwargs["action"] == "admin_approve"
        # The job carries the Patchwork ID; the name comes from Weave when the notice is posted.
        mock_weave.return_value.get_user.assert_called_once_with("PWL1", fresh=False)
        assert mock_notify.call_args.kwargs["actor_name"] == "Ana"
        fake_session.commit.assert_called_once()


def test_slack_archive_channel_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_notify.archive_project_channel") as mock_archive,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value

        slack_archive_channel.func(project_id="00000000-0000-0000-0000-000000000001")

        mock_archive.assert_called_once()
        fake_session.commit.assert_called_once()


def test_slack_process_approve_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_reviews.process_approve") as mock_process,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value

        slack_process_approve.func(
            revision_id="00000000-0000-0000-0000-000000000001",
            slack_user_id="U1",
            response_url="https://hooks.example/1",
        )

        mock_process.assert_called_once()
        assert mock_process.call_args.args[0] is fake_session
        fake_session.close.assert_called_once()


def test_slack_process_reject_calls_through() -> None:
    with (
        patch("krater.worker.app.slack_reviews.process_reject") as mock_process,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app.get_sessionmaker") as mock_get_sessionmaker,
    ):
        fake_session = mock_get_sessionmaker.return_value.return_value

        slack_process_reject.func(
            revision_id="00000000-0000-0000-0000-000000000001",
            slack_user_id="U1",
            reason="no",
            response_url="https://hooks.example/1",
        )

        mock_process.assert_called_once()
        fake_session.close.assert_called_once()
