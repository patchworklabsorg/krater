"""The monthly reports task (`krater.worker.app.monthly_reports_send`)."""

from __future__ import annotations

from unittest.mock import patch

from krater.services.monthly_reports import Result
from krater.web import report_pdf
from krater.worker.app import MONTHLY_REPORTS_LOCK, app, monthly_reports_send


def _run(**outcome):
    with (
        patch("krater.worker.app.monthly_reports") as reports,
        patch("krater.worker.app.get_sessionmaker") as sessionmaker,
        patch("krater.worker.app.get_weave_client"),
        patch("krater.worker.app._report_failure") as report,
    ):
        reports.run.configure_mock(**outcome)
        monthly_reports_send.func(timestamp=1_801_494_000)
        assert reports.run.call_args.kwargs["make_pdf"] is report_pdf.to_pdf
        sessionmaker.return_value.return_value.close.assert_called_once()
    return report


def test_it_runs_every_minute_one_at_a_time() -> None:
    assert app.periodic_registry.periodic_tasks[("monthly_reports", "")].cron == "* * * * *"
    assert monthly_reports_send.lock == monthly_reports_send.queueing_lock == MONTHLY_REPORTS_LOCK


def test_a_clean_run_reports_nothing() -> None:
    _run(return_value=Result(written=2, sent=2)).assert_not_called()


def test_a_problem_and_a_crash_count_towards_the_alert() -> None:
    assert _run(return_value=Result(problems=["Weave is down"])).call_args.args == ("monthly_reports", "Weave is down")
    assert _run(side_effect=RuntimeError("boom")).call_args.args[0] == "monthly_reports"
