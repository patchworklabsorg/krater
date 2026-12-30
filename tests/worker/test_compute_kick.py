"""`krater.worker.app.kick_compute`: a scheduler pass before the next minute's."""

from __future__ import annotations

from unittest.mock import patch

import procrastinate
import pytest

from krater.worker import app


def test_the_kicked_pass_never_overlaps_another_and_only_one_waits() -> None:
    assert app.compute_schedule_now.lock == app.compute_schedule.lock == app.COMPUTE_SCHEDULER_LOCK
    assert app.compute_schedule_now.queueing_lock not in (None, app.compute_schedule.queueing_lock)


@pytest.mark.parametrize("trouble", [procrastinate.exceptions.AlreadyEnqueued("waiting"), RuntimeError("db down")])
def test_the_kick_never_fails_its_caller(trouble) -> None:
    with patch.object(app.compute_schedule_now, "defer", side_effect=trouble) as defer:
        app.kick_compute()
    defer.assert_called_once_with()


def test_the_kicked_task_runs_a_whole_pass() -> None:
    with patch.object(app, "_schedule_compute") as schedule:
        app.compute_schedule_now.func()
    [call] = schedule.call_args_list
    assert "only_clusters" not in call.kwargs
