"""Admin alerts: a task that keeps failing, conditions the watch checks, and what reaches the alerts channel."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.config import Settings
from krater.models import (
    ComputeInstance,
    ComputeInstanceState,
    ComputeJobState,
    EdgePing,
    GpuPrice,
    OpsAlert,
    OpsAlertFailure,
    ProjectUpdate,
    QuiltOutbox,
    QuiltOutboxState,
    StashArchive,
    StashArchiveState,
    StashLastArchive,
    StashOutputArchive,
    StoredModel,
)
from krater.services import ops_alerts
from krater.slack import SlackError
from krater.slack.errors import SlackRequestFailedError
from krater.slack.fake import FakeSlackClient
from tests.factories import compute_job, new_project

NOW = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)
CHANNEL = "C_ALERTS"


def _texts(slack: FakeSlackClient) -> list[str]:
    return [
        m["text"] for (channel, _), m in sorted(slack.messages.items(), key=lambda kv: kv[0][1]) if channel == CHANNEL
    ]


def _fresh_prices(db_session: Session) -> None:
    db_session.add(
        GpuPrice(
            accelerator_name="RTX 3060",
            accelerator_count=1,
            on_demand_min_cents=10,
            on_demand_median_cents=12,
            offer_count=3,
            refreshed_at=NOW - timedelta(hours=1),
        )
    )
    db_session.flush()


def _watch(db_session: Session, slack: FakeSlackClient, now: datetime, settings: Settings | None = None) -> list[str]:
    ops_alerts.check(db_session, settings or Settings(), now=now)
    return ops_alerts.deliver(db_session, slack, CHANNEL, now=now)


def test_a_task_alert_opens_at_its_threshold_reminds_and_clears(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    rule = ops_alerts.FAILURE_RULES["slack"]
    for n in range(rule.threshold - 1):
        ops_alerts.record_failure(db_session, "slack", "SlackRequestFailedError: boom", now=NOW + timedelta(minutes=n))
    assert _watch(db_session, slack, NOW + timedelta(minutes=5)) == []

    ops_alerts.record_failure(db_session, "slack", "slack_invite_team: not_in_channel", now=NOW + timedelta(minutes=6))
    assert _watch(db_session, slack, NOW + timedelta(minutes=7)) == ["slack"]
    (opened,) = _texts(slack)
    assert "Slack tasks keep failing" in opened and "3 failures" in opened and "not_in_channel" in opened

    # Nothing new within the reminder interval, even while it keeps failing.
    ops_alerts.record_failure(db_session, "slack", "again", now=NOW + timedelta(minutes=10))
    assert _watch(db_session, slack, NOW + timedelta(minutes=12)) == []
    ops_alerts.record_failure(db_session, "slack", "again", now=NOW + ops_alerts.RENOTIFY)
    assert _watch(db_session, slack, NOW + ops_alerts.RENOTIFY + timedelta(minutes=8)) == ["slack"]
    assert "(still)" in _texts(slack)[-1]

    # A whole window without a failure clears it, once.
    later = NOW + ops_alerts.RENOTIFY + rule.window + timedelta(minutes=1)
    assert _watch(db_session, slack, later) == ["slack"]
    assert "cleared" in _texts(slack)[-1]
    assert _watch(db_session, slack, later + timedelta(minutes=5)) == []


def test_failures_spread_wider_than_the_window_never_open_an_alert(db_session: Session) -> None:
    rule = ops_alerts.FAILURE_RULES["slack"]
    for n in range(rule.threshold * 2):
        ops_alerts.record_failure(db_session, "slack", "boom", now=NOW + n * (rule.window + timedelta(minutes=1)))

    assert db_session.get(OpsAlert, "slack").opened_at is None


def test_an_alert_that_clears_on_success_ignores_silence(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    for minutes in (0, 5, 10):
        ops_alerts.record_failure(db_session, "storage_writes", "refused", now=NOW + timedelta(minutes=minutes))
    assert _watch(db_session, slack, NOW + timedelta(minutes=11)) == ["storage_writes"]

    # The check stopped running: no news isn't good news.
    assert _watch(db_session, slack, NOW + timedelta(hours=2)) == []
    # Failing again after the silence is the same problem, not a new count.
    ops_alerts.record_failure(db_session, "storage_writes", "refused", now=NOW + timedelta(hours=2))
    row = db_session.get(OpsAlert, "storage_writes")
    assert (row.failures, row.first_failed_at) == (4, NOW)
    # It works, but failed minutes ago: still open.
    ops_alerts.record_success(db_session, "storage_writes", now=NOW + timedelta(hours=2, minutes=5))
    assert _watch(db_session, slack, NOW + timedelta(hours=2, minutes=5)) == []

    ops_alerts.record_success(db_session, "storage_writes", now=NOW + timedelta(hours=2, minutes=20))
    assert _watch(db_session, slack, NOW + timedelta(hours=2, minutes=20)) == ["storage_writes"]
    assert "cleared" in _texts(slack)[-1]


def test_storage_that_comes_and_goes_opens_the_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    for minutes in (0, 10, 20):
        assert _watch(db_session, slack, NOW + timedelta(minutes=minutes)) == []
        ops_alerts.record_failure(db_session, "storage_writes", "refused", now=NOW + timedelta(minutes=minutes))
        ops_alerts.record_success(db_session, "storage_writes", now=NOW + timedelta(minutes=minutes + 5))

    assert _watch(db_session, slack, NOW + timedelta(minutes=25)) == ["storage_writes"]


def test_quilts_backlog_and_refused_events_open_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    settings = Settings(quilt_url="https://quilt.example")
    db_session.add(
        QuiltOutbox(
            id=uuid.uuid4(),
            type="project.updated",
            external_id="p1",
            payload={},
            occurred_at=NOW - timedelta(days=30),
        )
    )
    db_session.flush()
    row = db_session.scalars(sa.select(QuiltOutbox)).one()

    # Without a Quilt URL nothing is sent yet, so waiting events are expected.
    assert _watch(db_session, slack, NOW) == []
    # Old, but never tried: sending was just switched on, and it goes out within minutes.
    assert _watch(db_session, slack, NOW, settings) == []
    row.first_attempted_at = NOW - ops_alerts.QUILT_BACKLOG_AGE + timedelta(minutes=1)
    db_session.flush()
    assert _watch(db_session, slack, NOW, settings) == []
    row.first_attempted_at = NOW - ops_alerts.QUILT_BACKLOG_AGE - timedelta(minutes=1)
    db_session.flush()
    assert _watch(db_session, slack, NOW, settings) == ["quilt_backlog"]
    assert "trying to send an event since" in _texts(slack)[-1]
    db_session.execute(sa.update(QuiltOutbox).values(state=QuiltOutboxState.SENT))
    assert _watch(db_session, slack, NOW + timedelta(minutes=5), settings) == ["quilt_backlog"]
    assert "cleared" in _texts(slack)[-1]


def test_stashs_backlog_opens_an_alert(db_session: Session, member) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    settings = Settings(stash_url="https://stash.example")
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=1_000)
    row = StashArchive(project_id=project.id, url="https://example.com/repo", source="repo_url")
    db_session.add(row)
    db_session.flush()

    # Without a Stash URL nothing is sent yet, so waiting rows are expected.
    assert _watch(db_session, slack, NOW) == []
    # Never tried: archiving was just switched on, and it goes out within minutes.
    assert _watch(db_session, slack, NOW, settings) == []
    row.first_attempted_at = NOW - ops_alerts.QUILT_BACKLOG_AGE + timedelta(minutes=1)
    db_session.flush()
    assert _watch(db_session, slack, NOW, settings) == []
    row.first_attempted_at = NOW - ops_alerts.QUILT_BACKLOG_AGE - timedelta(minutes=1)
    db_session.flush()
    assert _watch(db_session, slack, NOW, settings) == ["stash_backlog"]
    assert "trying to archive a project's link" in _texts(slack)[-1]
    row.state = StashArchiveState.ARCHIVED
    db_session.flush()
    assert _watch(db_session, slack, NOW + timedelta(minutes=5), settings) == ["stash_backlog"]
    assert "cleared" in _texts(slack)[-1]


def test_a_last_archive_that_waits_counts_for_stashs_backlog(db_session: Session, member) -> None:
    _fresh_prices(db_session)
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=1_000)
    at = NOW - ops_alerts.QUILT_BACKLOG_AGE - timedelta(minutes=1)
    db_session.add(StashLastArchive(project_id=project.id, url="https://example.com/repo", first_attempted_at=at))
    db_session.flush()

    assert _watch(db_session, FakeSlackClient(), NOW, Settings(stash_url="https://stash.example")) == ["stash_backlog"]


def test_published_work_that_waits_counts_for_stashs_backlog(db_session: Session, member) -> None:
    _fresh_prices(db_session)
    project = new_project(db_session, member, title="Rover", write_up="A rover.", budget_requested_cents=1_000)
    update = ProjectUpdate(
        project_id=project.id, author_id=member.user.id, ceiling_cents=0, spent_cents=0, jobs_since=0
    )
    db_session.add(update)
    db_session.flush()
    at = NOW - ops_alerts.QUILT_BACKLOG_AGE - timedelta(minutes=1)
    url = "https://example.com/data"
    db_session.add(StashOutputArchive(project_id=project.id, update_id=update.id, url=url, first_attempted_at=at))
    db_session.flush()

    assert _watch(db_session, FakeSlackClient(), NOW, Settings(stash_url="https://stash.example")) == ["stash_backlog"]


def test_stale_prices_open_an_alert(db_session: Session) -> None:
    slack = FakeSlackClient()

    assert _watch(db_session, slack, NOW) == ["prices_stale"]
    assert "hasn't refreshed ever" in _texts(slack)[-1]


def test_background_jobs_that_end_in_errors_open_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    job_id = db_session.scalar(
        sa.text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status) "
            "VALUES ('default', 'slack_invite_team', 'doing') RETURNING id"
        )
    )
    db_session.execute(
        sa.text("INSERT INTO procrastinate_events (job_id, type, at) VALUES (:id, 'failed', :at)"),
        {"id": job_id, "at": NOW - timedelta(minutes=10)},
    )

    assert _watch(db_session, slack, NOW) == ["failed_jobs"]
    assert "slack_invite_team ×1" in _texts(slack)[-1]
    assert _watch(db_session, slack, NOW + ops_alerts.FAILED_JOBS_WINDOW) == ["failed_jobs"]
    assert "cleared" in _texts(slack)[-1]


def _job(db_session: Session, task: str, status: str, deferred_at: datetime, scheduled_at: datetime | None = None):
    job_id = db_session.scalar(
        sa.text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, lock, scheduled_at) "
            "VALUES ('default', :task, :status, 'compute_scheduler', :scheduled_at) RETURNING id"
        ),
        {"task": task, "status": status, "scheduled_at": scheduled_at},
    )
    db_session.execute(
        sa.text("INSERT INTO procrastinate_events (job_id, type, at) VALUES (:id, 'deferred', :at)"),
        {"id": job_id, "at": deferred_at},
    )
    return job_id


def test_jobs_stuck_behind_a_lock_open_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    # The job holding the lock is running; ones waiting behind it a short while, or due later, are normal.
    _job(db_session, "compute_schedule", "doing", NOW - timedelta(hours=3))
    _job(db_session, "compute_reconcile", "todo", NOW - timedelta(minutes=5))
    _job(db_session, "compute_storage_cleanup", "todo", NOW - timedelta(hours=1), scheduled_at=NOW + timedelta(hours=1))
    assert _watch(db_session, slack, NOW) == []

    _job(db_session, "compute_schedule", "todo", NOW - timedelta(hours=2, minutes=59))
    _job(db_session, "compute_schedule", "todo", NOW - timedelta(minutes=20))

    assert _watch(db_session, slack, NOW) == ["jobs_waiting"]
    text = _texts(slack)[-1]
    assert "Background jobs are stuck waiting" in text and "compute_schedule since 2026-10-22 09:01" in text
    assert "compute_reconcile" not in text

    db_session.execute(sa.text("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE status != 'succeeded'"))
    assert _watch(db_session, slack, NOW + timedelta(minutes=5)) == ["jobs_waiting"]
    assert "cleared" in _texts(slack)[-1]


def _started(db_session: Session, job_id: int, at: datetime) -> None:
    event = sa.text("INSERT INTO procrastinate_events (job_id, type, at) VALUES (:id, 'started', :at)")
    db_session.execute(event, {"id": job_id, "at": at})


def test_an_image_import_that_runs_past_its_limits_opens_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    _job(db_session, "image_import", "todo", NOW - timedelta(hours=1))
    running = _job(db_session, "image_import", "doing", NOW - timedelta(hours=8))
    _started(db_session, running, NOW - timedelta(hours=8))
    assert _watch(db_session, FakeSlackClient(), NOW) == ["jobs_waiting"]


def test_an_image_import_waiting_behind_a_long_build_is_normal(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    _job(db_session, "image_import", "todo", NOW - timedelta(hours=1))
    running = _job(db_session, "image_import", "doing", NOW - timedelta(hours=2))
    _started(db_session, running, NOW - timedelta(hours=2))
    assert _watch(db_session, slack, NOW) == []

    # With none running, no worker takes the `images` queue.
    db_session.execute(sa.text("UPDATE procrastinate_jobs SET status = 'succeeded' WHERE id = :id"), {"id": running})
    assert _watch(db_session, slack, NOW) == ["jobs_waiting"]


def test_a_model_waiting_behind_a_large_one_is_normal(db_session: Session) -> None:
    _fresh_prices(db_session)
    _job(db_session, "model_fetch", "todo", NOW - timedelta(hours=1))
    running = _job(db_session, "model_fetch", "doing", NOW - timedelta(hours=5))
    _started(db_session, running, NOW - timedelta(hours=5))
    model = StoredModel(
        source="hf:acme/large@c", name="acme/large", repo="acme/large", total_bytes=9, created_at=NOW, used_at=NOW
    )
    model.progress_at = NOW - timedelta(minutes=1)
    db_session.add(model)
    db_session.flush()
    assert _watch(db_session, FakeSlackClient(), NOW) == []  # however long it takes, while something comes
    assert _watch(db_session, FakeSlackClient(), NOW + timedelta(minutes=20)) == ["jobs_waiting"]  # it hangs


def test_a_model_fetch_that_never_got_anything_opens_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    _job(db_session, "model_fetch", "todo", NOW - timedelta(minutes=20))
    running = _job(db_session, "model_fetch", "doing", NOW - timedelta(minutes=21))
    _started(db_session, running, NOW - timedelta(minutes=21))
    assert _watch(db_session, FakeSlackClient(), NOW) == ["jobs_waiting"]


def test_one_job_cut_off_by_its_worker_opens_an_alert(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    ops_alerts.record_failure(
        db_session, "stalled_jobs", "Ended as failed after their worker stopped: compute_schedule #1.", now=NOW
    )

    assert _watch(db_session, slack, NOW) == ["stalled_jobs"]
    assert "A worker stopped in the middle of a background job" in _texts(slack)[-1]
    assert _watch(db_session, slack, NOW + timedelta(hours=1, minutes=1)) == ["stalled_jobs"]
    assert "cleared" in _texts(slack)[-1]


def test_without_a_channel_alerts_go_to_the_log(db_session: Session, monkeypatch) -> None:
    logged = []
    monkeypatch.setattr(ops_alerts.logger, "error", lambda msg, *args: logged.append(msg % args))
    ops_alerts.check(db_session, Settings(), now=NOW)

    assert ops_alerts.deliver(db_session, None, None, now=NOW) == ["prices_stale"]
    assert any("GPU prices aren't being refreshed" in line for line in logged)


def test_a_slack_error_leaves_the_alert_for_the_next_run(db_session: Session) -> None:
    class BrokenSlack(FakeSlackClient):
        def post_message(self, channel_id, *, blocks, text):
            raise SlackRequestFailedError("chat.postMessage", "channel_not_found")

    ops_alerts.check(db_session, Settings(), now=NOW)
    assert ops_alerts.deliver(db_session, BrokenSlack(), CHANNEL, now=NOW) == []
    assert ops_alerts.deliver(db_session, FakeSlackClient(), CHANNEL, now=NOW + timedelta(minutes=5)) == [
        "prices_stale"
    ]


def test_the_worker_heartbeat(db_session: Session) -> None:
    assert ops_alerts.worker_alive(db_session, now=NOW) == (False, None)
    ops_alerts.beat(db_session, now=NOW)

    assert ops_alerts.worker_alive(db_session, now=NOW + ops_alerts.HEARTBEAT_STALE) == (True, NOW)
    assert ops_alerts.worker_alive(db_session, now=NOW + ops_alerts.HEARTBEAT_STALE + timedelta(seconds=1))[0] is False


def test_recent_lists_open_alerts_and_failures_under_the_threshold(db_session: Session) -> None:
    ops_alerts.record_failure(db_session, "compute_schedule", "VastError: 401 bad key", now=NOW)
    ops_alerts.record_failure(db_session, "slack", "old", now=NOW - ops_alerts.RECENT_WINDOW - timedelta(minutes=1))
    db_session.flush()

    (problem,) = ops_alerts.recent(db_session, now=NOW + timedelta(minutes=1))
    assert problem.key == "compute_schedule" and not problem.open and problem.failures == 1
    assert problem.title == "The compute scheduler keeps failing" and "401 bad key" in problem.message

    for n in range(1, 5):
        ops_alerts.record_failure(
            db_session, "compute_schedule", "VastError: 401 bad key", now=NOW + timedelta(minutes=n)
        )
    (problem,) = ops_alerts.recent(db_session, now=NOW + timedelta(minutes=5))
    assert problem.open and problem.failures == 5

    # An open alert stays listed however old its last failure.
    assert [p.key for p in ops_alerts.recent(db_session, now=NOW + timedelta(days=3))] == ["compute_schedule"]


def test_each_failure_is_kept_for_the_admin_page_and_pruned_later(db_session: Session) -> None:
    for n in range(3):
        ops_alerts.record_failure(db_session, "compute_schedule", f"failure {n}", now=NOW + timedelta(minutes=n))
    ops_alerts.record_failure(db_session, "box_admins", "WeaveUnavailableError: x", now=NOW + timedelta(minutes=1))

    problems = {p.key: p for p in ops_alerts.recent(db_session, now=NOW + timedelta(minutes=5))}
    schedule = problems["compute_schedule"]
    assert schedule.history_count == 3
    assert [f.message for f in schedule.history] == ["failure 2", "failure 1", "failure 0"]
    assert [f.message for f in problems["box_admins"].history] == ["WeaveUnavailableError: x"]

    ops_alerts.check(db_session, Settings(), now=NOW + ops_alerts.HISTORY_KEEP + timedelta(minutes=2))
    left = db_session.scalars(
        sa.select(OpsAlertFailure.message)
        .where(OpsAlertFailure.key.in_(["compute_schedule", "box_admins"]))
        .order_by(OpsAlertFailure.at)
    ).all()
    assert left == ["failure 2"]


def test_a_condition_keeps_one_history_row_per_opening(db_session: Session) -> None:
    slack = FakeSlackClient()
    for minutes in (0, 5, 10):  # never refreshed: open the whole time
        _watch(db_session, slack, NOW + timedelta(minutes=minutes))

    rows = db_session.scalars(sa.select(OpsAlertFailure).where(OpsAlertFailure.key == "prices_stale")).all()
    assert len(rows) == 1 and "hasn't refreshed" in rows[0].message

    _fresh_prices(db_session)
    _watch(db_session, slack, NOW + timedelta(minutes=15))
    assert "Seen for 10 minutes (2026-10-22 12:00–12:10 UTC)." in _texts(slack)[-1]


def test_a_cleared_alert_says_how_long_it_lasted(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    rule = ops_alerts.FAILURE_RULES["compute_schedule"]
    for n in range(rule.threshold + 3):  # a pass a minute, all failing: a network blip
        ops_alerts.record_failure(
            db_session, "compute_schedule", "VastUnavailableError: x", now=NOW + timedelta(minutes=n)
        )
    _watch(db_session, slack, NOW + timedelta(minutes=10))

    _watch(db_session, slack, NOW + timedelta(minutes=7) + rule.window + timedelta(minutes=1))

    assert _texts(slack)[-1] == (
        ":white_check_mark: *Krater: cleared:* The compute scheduler keeps failing\n"
        "8 failures over 7 minutes (2026-10-22 12:00–12:07 UTC)."
    )
    # The counts stay for the admin page until the next failure starts them again.
    assert db_session.get(OpsAlert, "compute_schedule").failures == 8
    ops_alerts.record_failure(db_session, "compute_schedule", "again", now=NOW + timedelta(hours=2))
    assert db_session.get(OpsAlert, "compute_schedule").failures == 1


def test_a_one_off_cleared_alert_says_when(db_session: Session) -> None:
    _fresh_prices(db_session)
    slack = FakeSlackClient()
    ops_alerts.record_failure(db_session, "stalled_jobs", "job 7 cut off", now=NOW)
    _watch(db_session, slack, NOW + timedelta(minutes=1))

    _watch(db_session, slack, NOW + timedelta(hours=2))

    assert _texts(slack)[-1].endswith("\nSeen once, at 2026-10-22 12:00 UTC.")


def test_alastors_ping_stopping_opens_an_alert(db_session: Session) -> None:
    from krater.services import network_watch

    _fresh_prices(db_session)
    slack = FakeSlackClient()
    expected = Settings(edge_ping_expected=True)

    network_watch.record_edge_ping(db_session, now=NOW)
    assert _watch(db_session, slack, NOW + timedelta(minutes=5), expected) == []
    assert _watch(db_session, slack, NOW + ops_alerts.EDGE_PING_ALERT, expected) == ["edge_ping_stale"]
    assert "alastor's ping stopped reaching Krater" in _texts(slack)[-1]

    network_watch.record_edge_ping(db_session, now=NOW + timedelta(minutes=12))
    assert _watch(db_session, slack, NOW + timedelta(minutes=13), expected) == ["edge_ping_stale"]
    assert "cleared" in _texts(slack)[-1]


def test_alastors_ping_alerts_only_where_it_is_expected(db_session: Session) -> None:
    """Off, a ping from anyone (the endpoint is open) going stale says nothing; on, one that never came does."""
    from krater.services import network_watch

    _fresh_prices(db_session)
    slack = FakeSlackClient()
    network_watch.record_edge_ping(db_session, now=NOW)
    assert _watch(db_session, slack, NOW + timedelta(hours=1)) == []

    db_session.execute(sa.delete(EdgePing))
    assert _watch(db_session, slack, NOW + timedelta(hours=2), Settings(edge_ping_expected=True)) == ["edge_ping_stale"]
    assert "None has arrived yet" in _texts(slack)[-1]


def test_alerts_that_all_say_the_network_is_down_are_posted_as_one(db_session: Session) -> None:
    from krater import net_errors

    _fresh_prices(db_session)
    slack = FakeSlackClient()
    message = f"ConnectError: [Errno -3] Temporary failure in name resolution. {net_errors.DNS_FAILED}"
    for key in ("quilt", "stash"):
        for n in range(ops_alerts.FAILURE_RULES[key].threshold):
            ops_alerts.record_failure(db_session, key, message, now=NOW + timedelta(minutes=n))

    assert _watch(db_session, slack, NOW + timedelta(minutes=6)) == ["network_outage"]
    (text,) = _texts(slack)
    assert "network or DNS looks down" in text
    assert "Sending events to Quilt" in text and "Archiving submission links" in text
    assert _watch(db_session, slack, NOW + timedelta(minutes=11)) == []

    # Both windows pass without a failure: one cleared post, not one per alert.
    later = NOW + timedelta(minutes=40)
    assert _watch(db_session, slack, later) == ["network_outage"]
    assert len(_texts(slack)) == 2 and "cleared" in _texts(slack)[-1] and "network or DNS" in _texts(slack)[-1]
    assert _watch(db_session, slack, later + timedelta(minutes=5)) == []
    assert len(_texts(slack)) == 2


def test_the_outages_cleared_post_is_tried_again_when_slack_refuses_it(db_session: Session, monkeypatch) -> None:
    from krater import net_errors

    _fresh_prices(db_session)
    slack = FakeSlackClient()
    for key in ("quilt", "stash"):
        for n in range(ops_alerts.FAILURE_RULES[key].threshold):
            ops_alerts.record_failure(db_session, key, net_errors.DNS_FAILED, now=NOW + timedelta(minutes=n))
    assert _watch(db_session, slack, NOW + timedelta(minutes=6)) == ["network_outage"]

    def refuse(*args, **kwargs):
        raise SlackError("down")

    later = NOW + timedelta(minutes=40)
    with monkeypatch.context() as patch:
        patch.setattr(slack, "post_message", refuse)
        assert _watch(db_session, slack, later) == []

    assert _watch(db_session, slack, later + timedelta(minutes=5)) == ["network_outage"]
    assert "cleared" in _texts(slack)[-1] and len(_texts(slack)) == 2
    assert _watch(db_session, slack, later + timedelta(minutes=10)) == []


def _machine(db_session: Session, member, **fields) -> ComputeInstance:
    job = compute_job(db_session, new_project(db_session, member), member, state=ComputeJobState.RUNNING, queued_at=NOW)
    fields = {"state": ComputeInstanceState.RUNNING, "provider_instance_id": "77", "created_at": NOW} | fields
    row = ComputeInstance(
        job_id=job.id,
        attempt=1,
        label=f"krater-job-{job.id.hex[:12]}-1",
        provider_offer_id="1",
        gpu_name="RTX 3060",
        interruptible=True,
        gpu_microusd=50_000,
        disk_microusd=1_000,
        runner_token_hash=job.id.hex,
        **fields,
    )
    db_session.add(row)
    db_session.flush()
    return row


def test_a_machine_that_wont_be_destroyed_opens_an_alert(db_session: Session, member) -> None:
    row = _machine(db_session, member, destroy_requested_at=NOW, last_seen_at=NOW)
    ops_alerts.check(db_session, Settings(), now=NOW + timedelta(minutes=9))
    assert db_session.get(OpsAlert, "destroy_stuck") is None

    row.last_seen_at = NOW + timedelta(minutes=10)
    db_session.flush()
    ops_alerts.check(db_session, Settings(), now=NOW + timedelta(minutes=10))
    alert = db_session.get(OpsAlert, "destroy_stuck")
    assert alert.opened_at is not None and "77 (Vast)" in alert.message

    row.state = ComputeInstanceState.DESTROYED
    db_session.flush()
    ops_alerts.check(db_session, Settings(), now=NOW + timedelta(minutes=11))
    assert alert.opened_at is None and db_session.get(OpsAlert, "machines_unwatched") is None


def test_machines_no_pass_has_seen_open_an_alert(db_session: Session, member) -> None:
    row = _machine(db_session, member, last_seen_at=None)
    ops_alerts.check(db_session, Settings(), now=NOW + timedelta(minutes=10))
    alert = db_session.get(OpsAlert, "machines_unwatched")
    assert alert.opened_at is not None and "77 (Vast)" in alert.message

    row.last_seen_at = NOW + timedelta(minutes=15)
    db_session.flush()
    ops_alerts.check(db_session, Settings(), now=NOW + timedelta(minutes=16))
    assert alert.opened_at is None
