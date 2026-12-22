"""The draft reminders task (`krater.worker.app.draft_reminders_send`)."""

from __future__ import annotations

from unittest.mock import patch

from krater.services.draft_reminders import Result
from krater.worker.app import DRAFT_REMINDERS_LOCK, app, draft_reminders_send


def test_it_runs_on_weekdays_under_a_lock() -> None:
    periodic_task = app.periodic_registry.periodic_tasks[("draft_reminders", "")]

    assert periodic_task.cron == "0 15-17 * * 1-5"
    assert draft_reminders_send.lock == DRAFT_REMINDERS_LOCK
    assert draft_reminders_send.queueing_lock == DRAFT_REMINDERS_LOCK


def _run(**outcome):
    with (
        patch("krater.worker.app.draft_reminders") as reminders,
        patch("krater.worker.app.get_sessionmaker") as sessionmaker,
        patch("krater.worker.app.get_slack_client"),
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app._report_failure") as report,
    ):
        reminders.run.configure_mock(**outcome)
        draft_reminders_send.func(timestamp=1_797_951_600)
        sessionmaker.return_value.return_value.close.assert_called_once()
    return report


def test_a_clean_run_reports_nothing() -> None:
    _run(return_value=Result(reminded=2, messages=3)).assert_not_called()


def test_a_problem_counts_towards_the_slack_alert() -> None:
    report = _run(return_value=Result(problems=["Slack couldn't be reached"]))

    assert report.call_args.args == ("slack", "draft_reminders: Slack couldn't be reached")


def test_a_crash_counts_too_and_never_escapes() -> None:
    report = _run(side_effect=RuntimeError("boom"))

    assert report.call_args.args[0] == "slack"
