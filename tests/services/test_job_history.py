"""Finished background jobs are deleted once old; ones that wait, run or failed lately stay."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.services import job_history

NOW = datetime(2026, 12, 21, 5, 0, tzinfo=UTC)


def _job(session: Session, status: str, age: timedelta) -> int:
    job_id = session.scalar(
        sa.text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status) "
            "VALUES ('default', 'cleanup_test', :status) RETURNING id"
        ),
        {"status": status},
    )
    # The database adds its own events with the current time: this test sets the times itself.
    session.execute(sa.text("DELETE FROM procrastinate_events WHERE job_id = :id"), {"id": job_id})
    for kind, at in (("deferred", NOW - age - timedelta(days=90)), ("succeeded", NOW - age)):
        session.execute(
            sa.text("INSERT INTO procrastinate_events (job_id, type, at) VALUES (:id, :kind, :at)"),
            {"id": job_id, "kind": kind, "at": at},
        )
    return job_id


def _left(session: Session) -> set[int]:
    return set(session.scalars(sa.text("SELECT id FROM procrastinate_jobs WHERE task_name = 'cleanup_test'")))


def test_only_old_finished_jobs_go(db_session: Session) -> None:
    old_ok = _job(db_session, "succeeded", timedelta(days=8))
    old_failure = _job(db_session, "failed", timedelta(days=31))
    kept = {
        _job(db_session, "succeeded", timedelta(days=6)),
        _job(db_session, "failed", timedelta(days=8)),
        _job(db_session, "todo", timedelta(days=400)),
        _job(db_session, "doing", timedelta(days=400)),
    }

    assert job_history.delete_old(db_session, now=NOW) >= 2

    assert _left(db_session) == kept
    events = db_session.scalar(
        sa.text("SELECT count(*) FROM procrastinate_events WHERE job_id = ANY(:ids)"), {"ids": [old_ok, old_failure]}
    )
    assert events == 0


def test_it_deletes_a_batch_at_a_time(db_session: Session, monkeypatch) -> None:
    monkeypatch.setattr(job_history, "BATCH", 2)
    for _ in range(3):
        _job(db_session, "succeeded", timedelta(days=8))

    assert [job_history.delete_old(db_session, now=NOW) for _ in range(3)] == [2, 1, 0]


def test_the_task_runs_daily_until_nothing_is_left(monkeypatch) -> None:
    from unittest.mock import patch

    from krater.worker.app import app, job_history_cleanup

    assert app.periodic_registry.periodic_tasks[("job_history_cleanup", "")].cron == "53 4 * * *"
    with patch("krater.worker.app.get_sessionmaker"), patch("krater.worker.app.job_history") as history:
        history.delete_old.side_effect = [5, 3, 0]
        job_history_cleanup.func(timestamp=1_791_700_000)
        assert history.delete_old.call_count == 3
