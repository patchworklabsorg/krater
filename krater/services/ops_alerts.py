"""Telling admins when something behind the portal keeps failing: a Slack message in the alerts channel
(`KRATER_SLACK_ALERTS_CHANNEL_ID`), another while it goes on, and one when it clears.

The worker's tasks catch their errors and log them, so before this a broken Quilt delivery, Slack app or compute
scheduler went unseen until someone read the logs. Two kinds of problem open an alert (`OpsAlert`, one row per key):

- **A task that keeps failing**: the worker counts each failure (`record_failure`). An alert opens once a task has
  failed `threshold` times with no gap longer than its `window`, and clears after a whole window without a failure.
  One with `clears_on_success` also needs a run that worked (`record_success`): silence isn't health.
- **A condition** the periodic `ops_watch` task checks (`check`): Quilt's outbox backing up, prices not refreshed,
  background jobs ending in error, compute stopped (by the switch or a spending cap), charges for machines Krater
  never rented, the provider's credit running low or out, storage nearly full. It opens while the condition holds and
  clears when it doesn't.
- **A partner's machine that stopped polling** (`krater.services.partner_silence`): one alert for each machine, posted
  together.

Each failure, and each condition opening, is also kept for `HISTORY_KEEP` (`OpsAlertFailure`) for the admin
compute page: the alert row holds only the last message.

`deliver` posts what changed, and a cleared alert says how long it lasted. A dead worker can't report itself:
`/healthz/worker` answers 503 when its heartbeat is stale, for an uptime check outside Krater to watch
(`docs/dev/production.md`).

Framework-free; `krater.worker.app` calls it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import net_errors
from krater.config import Settings, get_settings
from krater.models import (
    AuditEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobState,
    ComputeSettings,
    GpuPrice,
    ImageCopy,
    ImageImport,
    ImageScan,
    OpsAlert,
    OpsAlertFailure,
    Project,
    QuiltOutbox,
    QuiltOutboxState,
    ResultArchive,
    ResultArchiveState,
    StashArchive,
    StashArchiveState,
    StashLastArchive,
    StashOutputArchive,
    WorkerHeartbeat,
)
from krater.models.image_import import IMPORT_FAILED, IMPORT_PENDING
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.slack import SlackClient, SlackError
from krater.storage import places

logger = logging.getLogger(__name__)

#: An open alert is posted again this often while it lasts.
RENOTIFY = timedelta(hours=6)
#: The worker counts as down when its heartbeat (every minute) is older than this.
HEARTBEAT_STALE = timedelta(minutes=5)
#: Quilt's outbox is backed up when Krater has kept trying to send an event this long.
QUILT_BACKLOG_AGE = timedelta(minutes=30)
#: The failed tries of one result archive's record that take about as long, with the sender's backoff.
STASH_RESULT_ATTEMPTS = 7
#: The price catalog is refreshed daily; past this it's stale.
PRICES_STALE = timedelta(hours=48)
#: Background jobs that ended in an error (an exception a task didn't catch) within this window open an alert.
FAILED_JOBS_WINDOW = timedelta(hours=1)
#: A due background job waiting longer than this is stuck: a healthy worker starts one within seconds, so it's
#: behind a lock some other job never let go of (a hung task, or one whose worker died), or the worker isn't taking
#: jobs. The compute scheduler's lock stuck like this stops all of Krater Compute without anything failing.
JOBS_WAITING_AGE = timedelta(minutes=15)
#: The longest one `image_import` run can take: a copy and a build of up to 3 hours each
#: (`krater.compute.image_import`), and their uploads. A longer one has hung, and holds up every project's images.
IMAGE_IMPORT_LONGEST = timedelta(hours=7)
#: The next `model_fetch` waits while one runs, for as long as that takes, but not when nothing came for this long. A
#: download that stalls ends by itself before (`krater.compute.model_fetch.STALL_SECONDS`).
MODEL_FETCH_SILENT = timedelta(minutes=15)
#: What the scans add to it (`krater.compute.image_scan`): the layers of the SIF's image, for up to 3 hours, and three
#: scans.
IMAGE_SCANS_LONGEST = timedelta(hours=6)
#: A scan that waits for disk space is tried again within this time, however many others there are
#: (`krater.compute.image_scan`).
NO_ROOM_WINDOW = timedelta(days=7)
#: A stored image that a later scan blocked keeps its alert open this long, unless an admin allows it.
BLOCKED_LATER_WINDOW = timedelta(days=7)
#: Charges for machines Krater never rented (`krater.compute.reconcile`) keep their alert open this long.
UNKNOWN_CHARGES_WINDOW = timedelta(hours=24)
#: The audit action the reconciliation writes for them (`krater.compute.reconcile.AUDIT_UNKNOWN_CHARGES`).
AUDIT_UNKNOWN_CHARGES = "compute_unknown_charges"
#: alastor's every-minute ping (`krater.services.network_watch`) missing this long opens an alert: longer than a
#: deploy's restart.
EDGE_PING_ALERT = timedelta(minutes=10)
#: Failures (`OpsAlertFailure`) are kept this long, then pruned by `check`.
HISTORY_KEEP = timedelta(days=14)
#: The failures `recent` lists under each problem, newest first.
HISTORY_SHOWN = 20


@dataclass(frozen=True)
class FailureRule:
    title: str
    threshold: int
    window: timedelta
    #: Stay open until a run after the window works (`record_success`), not just until failures stop coming in.
    clears_on_success: bool = False


#: How long a destroy may go unconfirmed, and a rented machine unseen, before admins are told.
DESTROY_ALERT = timedelta(minutes=10)
UNWATCHED_ALERT = timedelta(minutes=10)
MACHINES_SHOWN = 5
#: Rented, and not confirmed gone.
WATCHED_STATES = (
    ComputeInstanceState.PROVISIONING,
    ComputeInstanceState.RUNNING,
    ComputeInstanceState.PAUSED,
    ComputeInstanceState.STOPPED,
)

#: The tasks whose failures the worker reports, by key.
FAILURE_RULES = {
    "compute_schedule": FailureRule("The compute scheduler keeps failing", 5, timedelta(minutes=15)),
    "compute_reconcile": FailureRule("Spend reconciliation keeps failing", 2, timedelta(hours=3)),
    "compute_storage_cleanup": FailureRule("Cleaning up unfinished uploads keeps failing", 2, timedelta(hours=3)),
    # Every 15 minutes: while it fails, no team hears that its checkpoints stopped arriving.
    "compute_checkpoint_watch": FailureRule("Watching jobs' checkpoint uploads keeps failing", 3, timedelta(hours=1)),
    # Daily, so two failures in a row.
    "compute_metrics_cleanup": FailureRule("Deleting old machine metrics keeps failing", 2, timedelta(hours=49)),
    # Daily, so two failures in a row.
    "job_history_cleanup": FailureRule("Deleting old background jobs keeps failing", 2, timedelta(hours=49)),
    "price_history": FailureRule("Recording Vast's prices keeps failing", 3, timedelta(hours=4)),
    "grant_release": FailureRule("Releasing held budget grants keeps failing", 3, timedelta(hours=1)),
    # Admins' keys leave every box an hour after the last good sync (`box_access.ROSTER_STALE`), so alert well before.
    "box_admins": FailureRule("Syncing admins' box SSH access from Weave keeps failing", 3, timedelta(minutes=30)),
    # Daily, so two failures in a row.
    "ospool_accounting": FailureRule("Importing OSPool usage from OSG keeps failing", 2, timedelta(hours=49)),
    "quilt": FailureRule("Sending events to Quilt keeps failing", 5, timedelta(minutes=15)),
    # Every five minutes, so about ten minutes of failures: a restart of the storage or a short network fault is less.
    # A run that works in between doesn't start the count again, so storage that comes and goes alerts too.
    "storage_writes": FailureRule(
        "Krater's storage doesn't take writes", 3, timedelta(minutes=15), clears_on_success=True
    ),
    "result_archive": FailureRule("Archiving a completed project's results keeps failing", 2, timedelta(hours=3)),
    "stash": FailureRule("Archiving submission links in Stash keeps failing", 5, timedelta(minutes=15)),
    # One is enough: it isn't sent again (`krater.stash.results`).
    "stash_result_refused": FailureRule(
        "Stash refused the record of a completed project's results", 1, timedelta(hours=24)
    ),
    "slack": FailureRule("Slack tasks keep failing", 3, timedelta(minutes=30)),
    # Three hourly runs a weekday, so two in trouble may have a weekend between them.
    "draft_reminders": FailureRule("Draft reminders keep failing", 2, timedelta(hours=73)),
    # The worker's `stalled_jobs_sweep`: one is enough, since a job cut off mid-run may have left work half done.
    "stalled_jobs": FailureRule("A worker stopped in the middle of a background job", 1, timedelta(hours=1)),
    # One is enough: a failed import has already failed its jobs (`krater.compute.image_import`).
    "image_import": FailureRule("Building a job's image for its provider failed", 1, timedelta(hours=24)),
    # One is enough: it was tried for over an hour, and its jobs fail (`krater.compute.model_fetch`).
    "model_fetch": FailureRule("Fetching a model that jobs wait for failed", 1, timedelta(hours=24)),
    # One is enough: it has already failed five times, and its jobs with it if it was never scanned.
    "image_scan": FailureRule("Scanning a stored job image failed", 1, timedelta(hours=24)),
    "definition_build": FailureRule("Checking a SIF built from a definition file failed", 1, timedelta(hours=24)),
    # Azure doesn't answer, or refuses a machine for another reason than having none (`krater.compute.auto_build`).
    "build_machines": FailureRule("Krater can't run machines that build definition files", 3, timedelta(minutes=30)),
    # One is enough: somebody has to look at the file and revoke its approval.
    "build_machine_unsafe": FailureRule("A definition file's build machine wasn't safe", 1, timedelta(hours=24)),
    # Never for a file that is no good: its team sees that. The task runs each minute.
    "sif_upload": FailureRule("Checking the SIFs that teams upload keeps failing", 5, timedelta(minutes=30)),
}
#: The conditions `check` watches, by key.
CONDITION_TITLES = {
    "quilt_backlog": "Quilt's outbox is backing up",
    "stash_backlog": "Archive requests to Stash are backing up",
    "prices_stale": "GPU prices aren't being refreshed",
    "failed_jobs": "Background jobs are ending in errors",
    "jobs_waiting": "Background jobs are stuck waiting",
    "compute_halted": "Krater Compute is stopped",
    "unknown_charges": "Vast charged for machines Krater never rented",
    "destroy_stuck": "A machine Krater ended is still there",
    "machines_unwatched": "Krater can't see some of its machines",
    "low_credit": "The Vast account's credit is low",
    "credit_out": "The Vast account is out of credit",
    "store_full": "Krater's storage is nearly full",
    "result_archive_waiting": "A completed project's results wait for an admin's decision",
    "images_no_room": "Job images wait for room in the storage",
    "images_blocked": "Stored job images have new findings that block jobs",
    "image_registry": "Machines can't get their images from Krater",
    "edge_ping_stale": "alastor's ping stopped reaching Krater",
    "network_outage": "This server's network or DNS looks down",
}
#: The alert that stands for several whose failures all say this server's own network or DNS is down
#: (`net_errors.OWN_NETWORK_DOWN`): it opens and clears once, and the alerts it covers stay quiet meanwhile.
OUTAGE = "network_outage"


def _row(session: Session, key: str) -> OpsAlert:
    row = session.get(OpsAlert, key, with_for_update=True)
    if row is None:
        row = OpsAlert(key=key, failures=0, message="")
        session.add(row)
    return row


def record_failure(session: Session, key: str, message: str, *, now: datetime) -> None:
    """Count one failure of the task `key` (one of `FAILURE_RULES`). The caller commits."""
    rule = FAILURE_RULES[key]
    row = _row(session, key)
    # An alert that stays open through a silence (`clears_on_success`) keeps its count and its start.
    still_open = rule.clears_on_success and row.opened_at is not None
    if row.last_failed_at is None or (now - row.last_failed_at > rule.window and not still_open):
        row.failures, row.first_failed_at = 0, now
    row.failures += 1
    row.last_failed_at = now
    row.message = message[:2000]
    if row.failures >= rule.threshold and row.opened_at is None:
        row.opened_at = now
    session.add(OpsAlertFailure(key=key, at=now, message=row.message))
    session.flush()


def record_success(session: Session, key: str, *, now: datetime) -> None:
    """A run of the task `key` worked: clear its alert once a whole window has passed since the last failure, so a
    problem that comes and goes stays one alert. For rules with `clears_on_success`. The caller commits."""
    row = session.get(OpsAlert, key, with_for_update=True)
    if row is not None and row.last_failed_at is not None and now - row.last_failed_at > FAILURE_RULES[key].window:
        row.opened_at = None
    session.flush()


def _set_condition(session: Session, key: str, message: str | None, *, now: datetime) -> None:
    """Open `key` with `message` while the condition holds; `None` clears it."""
    row = session.get(OpsAlert, key, with_for_update=True)
    if message is None:
        if row is not None and row.opened_at is not None:
            row.opened_at = None
        return
    row = row or _row(session, key)
    row.message = message
    row.last_failed_at = now
    if row.opened_at is None:
        row.opened_at, row.first_failed_at = now, now
        session.add(OpsAlertFailure(key=key, at=now, message=message[:2000]))


def _stash_backlog(session: Session, settings: Settings, now: datetime) -> str | None:
    if not settings.stash_url:
        return None  # not archiving yet: the rows keep every link until it's set
    # As `_quilt_backlog`: measured from the first attempt. A run that never gets to try opens the "stash" task alert.
    waiting = (
        session.scalar(sa.select(sa.func.min(table.first_attempted_at)).where(table.state == StashArchiveState.PENDING))
        for table in (StashArchive, StashLastArchive, StashOutputArchive)
    )
    oldest = min((at for at in waiting if at is not None), default=None)
    parts = []
    if oldest is not None and now - oldest >= QUILT_BACKLOG_AGE:
        parts.append(f"Krater has been trying to archive a project's link in Stash since {oldest:%Y-%m-%d %H:%M} UTC.")
    results = session.scalar(
        sa.select(sa.func.count())
        .select_from(ResultArchive)
        .where(ResultArchive.stash_attempts >= STASH_RESULT_ATTEMPTS)
    )
    if results:
        parts.append(
            f"Stash hasn't taken the record, or the removal, of {results} result archive{'s' if results != 1 else ''} "
            "after many tries: see `stash_last_error` in `result_archives`."
        )
    return " ".join(parts) or None


def _quilt_backlog(session: Session, settings: Settings, now: datetime) -> str | None:
    if not settings.quilt_url:
        return None  # not sending yet: the outbox keeps everything until it's set
    failed = session.scalar(
        sa.select(sa.func.count()).select_from(QuiltOutbox).where(QuiltOutbox.state == QuiltOutboxState.FAILED)
    )
    # Measured from the first attempt, not `occurred_at`: events queued before sending was switched on are old the
    # moment it is, and go out within minutes. One Krater has kept trying for half an hour is stuck. A run that
    # never gets to try (no token, Quilt refusing every request) opens the "quilt" task alert instead.
    oldest = session.scalar(
        sa.select(sa.func.min(QuiltOutbox.first_attempted_at)).where(QuiltOutbox.state == QuiltOutboxState.PENDING)
    )
    waiting = oldest is not None and now - oldest >= QUILT_BACKLOG_AGE
    if not failed and not waiting:
        return None
    parts = []
    if failed:
        parts.append(f"{failed} event{'s' if failed != 1 else ''} Quilt refused for good (an admin must look)")
    if waiting:
        parts.append(f"Krater has been trying to send an event since {oldest:%Y-%m-%d %H:%M} UTC")
    return "; ".join(parts) + "."


def _prices_stale(session: Session, now: datetime) -> str | None:
    newest = session.scalar(sa.select(sa.func.max(GpuPrice.refreshed_at)))
    if newest is not None and now - newest < PRICES_STALE:
        return None
    since = f"since {newest:%Y-%m-%d %H:%M} UTC" if newest is not None else "ever"
    return f"The price catalog behind /pricing and the budget estimator hasn't refreshed {since}."


def _failed_jobs(session: Session, now: datetime) -> str | None:
    rows = session.execute(
        sa.text(
            "SELECT j.task_name, count(*) FROM procrastinate_events e "
            "JOIN procrastinate_jobs j ON j.id = e.job_id "
            "WHERE e.type = 'failed' AND e.at >= :since GROUP BY j.task_name ORDER BY j.task_name"
        ),
        {"since": now - FAILED_JOBS_WINDOW},
    ).all()
    if not rows:
        return None
    return "In the last hour: " + ", ".join(f"{name} ×{count}" for name, count in rows) + ". See the worker's log."


def _jobs_waiting(session: Session, settings: Settings, now: datetime) -> str | None:
    """The tasks with a job that has been due for over `JOBS_WAITING_AGE` and still hasn't started, oldest first."""
    longest = IMAGE_IMPORT_LONGEST + (IMAGE_SCANS_LONGEST if settings.compute_image_scans else timedelta())
    rows = session.execute(
        sa.text(
            "SELECT j.task_name, min(greatest(e.at, coalesce(j.scheduled_at, e.at))) AS due "
            "FROM procrastinate_jobs j JOIN procrastinate_events e ON e.job_id = j.id AND e.type = 'deferred' "
            "WHERE j.status = 'todo' "
            # The next image import waits while one runs, which can take hours, but not longer than its own limits.
            # The checks of SIFs from outside wait for it too, on the same queue.
            "AND NOT (j.task_name IN ('image_import', 'definition_builds', 'sif_uploads') "
            "AND EXISTS (SELECT 1 FROM procrastinate_jobs running "
            "JOIN procrastinate_events begun ON begun.job_id = running.id AND begun.type = 'started' "
            "WHERE running.task_name = 'image_import' AND running.status = 'doing' AND begun.at >= :hung)) "
            "AND NOT (j.task_name = 'model_fetch' AND EXISTS (SELECT 1 FROM procrastinate_jobs running "
            "WHERE running.task_name = 'model_fetch' AND running.status = 'doing') "
            "AND EXISTS (SELECT 1 FROM stored_models WHERE state = 'pending' AND progress_at >= :model_silent)) "
            "GROUP BY j.task_name "
            "HAVING min(greatest(e.at, coalesce(j.scheduled_at, e.at))) < :cutoff ORDER BY due"
        ),
        {"cutoff": now - JOBS_WAITING_AGE, "hung": now - longest, "model_silent": now - MODEL_FETCH_SILENT},
    ).all()
    if not rows:
        return None
    waiting = ", ".join(f"{name} since {due:%Y-%m-%d %H:%M}" for name, due in rows)
    return (
        f"Waiting to start: {waiting} UTC. A job holding their lock may have hung, or the worker isn't taking jobs. "
        "See the worker's log and the runbook's \"Stuck background jobs\"."
    )


def _compute_halted(session: Session) -> str | None:
    row = session.get(ComputeSettings, 1)
    if row is None:
        return None
    if row.paused_at is not None:
        return (
            f"An admin stopped all compute at {row.paused_at:%Y-%m-%d %H:%M} UTC: {row.paused_reason}. Turn it back on "
            "from /admin/compute."
        )
    if row.halt_reason is not None:
        return f"{row.halt_reason[:1].upper()}{row.halt_reason[1:]}. See /admin/compute/overview."
    return None


def _machine_names(rows: list[ComputeInstance]) -> str:
    shown = ", ".join(f"{row.provider_instance_id} ({_account_name(row.provider)})" for row in rows[:MACHINES_SHOWN])
    more = len(rows) - MACHINES_SHOWN
    return shown + (f" and {more} more" if more > 0 else "")


def _destroy_stuck(session: Session, now: datetime) -> str | None:
    """Machines Krater has been trying to destroy for over `DESTROY_ALERT`: each one bills until it's really gone."""
    rows = session.scalars(
        sa.select(ComputeInstance)
        .where(
            ComputeInstance.state.in_(WATCHED_STATES),
            ComputeInstance.destroy_requested_at <= now - DESTROY_ALERT,
        )
        .order_by(ComputeInstance.destroy_requested_at)
    ).all()
    if not rows:
        return None
    return (
        f"Still there, and billing, since {rows[0].destroy_requested_at:%Y-%m-%d %H:%M} UTC: {_machine_names(rows)}. "
        "Krater tries again every minute. If it lasts, destroy it on the provider's own site."
    )


def _machines_unwatched(session: Session, now: datetime) -> str | None:
    """Rented machines no scheduler pass has seen for over `UNWATCHED_ALERT`: they bill, and nothing ends them at
    their runtime or spend cap (no usable account key, a provider that doesn't answer, or no passes at all)."""
    seen = sa.func.coalesce(ComputeInstance.last_seen_at, ComputeInstance.created_at)
    rows = session.scalars(
        sa.select(ComputeInstance)
        .where(ComputeInstance.state.in_(WATCHED_STATES), seen <= now - UNWATCHED_ALERT)
        .order_by(seen)
    ).all()
    if not rows:
        return None
    since = rows[0].last_seen_at or rows[0].created_at
    return (
        f"Not seen since {since:%Y-%m-%d %H:%M} UTC: {_machine_names(rows)}. They may still be billing, and Krater "
        "can't end them at their limits. Check the worker's log, the account's key and the provider's status page."
    )


def _unknown_charges(session: Session, now: datetime) -> str | None:
    events = session.scalars(
        sa.select(AuditEvent).where(
            AuditEvent.action == AUDIT_UNKNOWN_CHARGES, AuditEvent.created_at >= now - UNKNOWN_CHARGES_WINDOW
        )
    ).all()
    sources = sorted({source for event in events for source in (event.payload or {}).get("sources", [])})
    if not sources:
        return None
    return (
        f"Vast billed {', '.join(sources[:10])}{' and more' if len(sources) > 10 else ''}, labelled as Krater's, "
        "which Krater has no record of renting. The scheduler destroys any it still sees; check the Vast account for "
        "a leaked key or someone renting by hand. See the runbook on /admin/compute."
    )


def _credit_rows(session: Session) -> list:
    """Each provider's latest credit reading (`ProviderAccount`), by provider name: every provider's account is its
    own (one running out holds only its own queue)."""
    from krater.models import ProviderAccount

    return list(session.scalars(sa.select(ProviderAccount).order_by(ProviderAccount.provider)))


def _account_name(provider: str) -> str:
    """How the alert names a provider's account: "Vast" for Vast, as admins call it, else the provider's title."""
    from krater import providers

    if provider == "vast":
        return "Vast"
    info = providers.info(provider)
    return info.title if info is not None else provider


def _low_credit(session: Session) -> str | None:
    from krater.services import compute_settings

    threshold = compute_settings.org_limits(session).credit_alert_cents
    if threshold <= 0:
        return None
    lines = []
    for latest in _credit_rows(session):
        if latest.credit_microusd >= threshold * 10_000 or latest.credit_microusd <= 0:
            continue  # enough, or out (`credit_out` says so)
        name = _account_name(latest.provider)
        lines.append(
            f"${latest.credit_microusd / 1_000_000:,.2f} left as of {latest.observed_at:%Y-%m-%d %H:%M} UTC, under the "
            f"${threshold / 100:,.2f} alert. {name} stops every machine when the credit runs out. Add credit on {name}."
        )
    return " ".join(lines) or None


def _credit_out(session: Session) -> str | None:
    """A provider account has no credit left: the provider has stopped every machine and rents nothing. Always on,
    with or without a low credit alert."""
    lines = []
    for latest in _credit_rows(session):
        if latest.credit_microusd > 0:
            continue
        name = _account_name(latest.provider)
        lines.append(
            f"${latest.credit_microusd / 1_000_000:,.2f} left as of {latest.observed_at:%Y-%m-%d %H:%M} UTC. {name} "
            "has stopped every machine and rents nothing. Krater keeps the stopped machines, with their disks, starts "
            f"them again once there is credit, and holds the queue until then. Add credit on {name}."
        )
    return " ".join(lines) or None


def _edge_ping_stale(session: Session, settings: Settings, now: datetime) -> str | None:
    """alastor's ping, expected here, is missing or has stopped: runners can't reach Krater, or alastor's timer
    stopped. Only `edge_ping_expected` turns this on: the endpoint is open, so a ping seen proves nothing."""
    from krater.services import network_watch

    if not settings.edge_ping_expected:
        return None
    last = network_watch.last_edge_ping(session)
    if last is not None and now - last < EDGE_PING_ALERT:
        return None  # arriving
    arrived = "None has arrived yet" if last is None else f"The last one arrived at {last:%Y-%m-%d %H:%M} UTC"
    return (
        f"{arrived}. It comes over the path runners report on (Cloudflare, "
        "alastor, the tailnet to weft), so they likely can't reach Krater either; or alastor's krater-edge-ping timer "
        "stopped. Meanwhile Krater does nothing about machines whose runners go silent, for up to "
        f"{network_watch.HOLD_LIMIT.total_seconds() / 3600:.0f} hours."
    )


def _store_full(session: Session, settings: Settings) -> str | None:
    from krater.services import compute_watch

    capacity_gb = places.written(settings, places.COMPUTE).capacity_gb
    capacity = capacity_gb * 1024**3
    if capacity <= 0:
        return None
    used, _, observed = compute_watch.storage_totals(session, settings)
    if observed is None or used * 100 < capacity * compute_watch.STORE_ALERT_PERCENT:
        return None
    return (
        f"{used / 1024**3:,.1f} GB stored of {capacity_gb} GB, as of {observed:%H:%M} UTC. "
        "Uploads fail for every project once it's full. See which projects use most on /admin/compute/overview."
    )


def _result_archive_waiting(session: Session) -> str | None:
    waiting = session.scalar(
        sa.select(sa.func.count())
        .select_from(ResultArchive)
        .where(ResultArchive.state == ResultArchiveState.NEEDS_DECISION)
    )
    if not waiting:
        return None
    return (
        f"{waiting} project{'s have' if waiting != 1 else ' has'} more results than the archive takes. Nothing is "
        "deleted until an admin decides on /admin/archives."
    )


def _images_no_room(session: Session, settings: Settings, now: datetime) -> str | None:
    """Job images that wait for space in the storage (`krater.compute.image_room`), and that a queued job needs, and
    stored ones that the import worker's disk has no space to scan."""
    if not settings.compute_image_imports:
        return None
    waiting = sum(
        session.scalar(
            sa.select(sa.func.count())
            .select_from(model)
            .where(
                model.no_room,
                model.state == IMPORT_PENDING,
                sa.exists().where(column == model.id, ComputeJob.state == ComputeJobState.QUEUED),
            )
        )
        for model, column in ((ImageImport, ComputeJob.image_import_id), (ImageCopy, ComputeJob.image_copy_id))
    )
    unscanned = 0
    if settings.compute_image_scans:
        unscanned = session.scalar(
            sa.select(sa.func.count())
            .select_from(ImageScan)
            .join(Project, Project.id == ImageScan.project_id)
            # A try sets it again each time, so an old one is of an image that is gone.
            .where(
                ImageScan.no_room,
                ImageScan.tried_at >= now - NO_ROOM_WINDOW,
                Project.status.in_(LAUNCHABLE_STATUSES),
            )
        )
    said = [_waiting_for_room(waiting)] if waiting else []
    if unscanned:
        said.append(
            f"{unscanned} stored job image(s) aren't scanned, or not again: the import worker's disk has too little "
            "space for them. Others are still scanned. The sizes are in `image_scans.error`."
        )
    return " ".join(said) or None


def _waiting_for_room(waiting: int) -> str:
    return (
        f"{waiting} job image(s) wait for room, and so do their jobs. Images stop before the storage is full, so "
        "running jobs still save their work. Make the storage (or the import worker's disk) bigger or delete files, "
        "and check that Krater knows its size (KRATER_COMPUTE_STORE_CAPACITY_GB). The sizes are in "
        "`image_imports.error` and `image_copies.error`."
    )


def _images_blocked(session: Session, settings: Settings, now: datetime) -> str | None:
    """Images that jobs could run or had run, until a scan found something in them (`krater.compute.image_scan`)."""
    from krater.compute import image_scan

    if not settings.compute_image_scans:
        return None
    later = session.scalars(
        sa.select(ImageScan)
        .join(Project, Project.id == ImageScan.project_id)
        .where(
            ImageScan.blocked_later_at >= now - BLOCKED_LATER_WINDOW,
            Project.status.in_(LAUNCHABLE_STATUSES),
        )
    )
    blocked = sum(image_scan.why_blocked(scan) is not None for scan in later)
    if not blocked:
        return None
    return (
        f"{blocked} image(s) that jobs ran, or could run, before. Running jobs go on, and new ones fail. What was "
        f"found: {settings.base_url.rstrip('/')}/admin/images#scans"
    )


def _image_registry(session: Session, settings: Settings, now: datetime) -> str | None:
    """Machines that can't get their image from Krater's own registry."""
    from krater.compute import image_copy

    if not settings.compute_image_imports:
        return None
    last = image_copy.registry_fault(session, now=now)
    if last is None:
        broken = session.scalar(
            sa.select(sa.func.count()).where(
                ImageCopy.state == IMPORT_FAILED,
                ImageCopy.error == image_copy.NOT_PULLED,
                ImageCopy.finished_at >= now - image_copy.FAULT_WINDOW,
            )
        )
        if not broken:
            return None
        return (
            f"{broken} job image(s) of the last day couldn't be pulled from Krater by {image_copy.MAX_REFUSALS} "
            "machines in a row, so their jobs failed. Other images work. The events `image_registry_failed` of those "
            "jobs say what the machines saw."
        )
    return (
        f"Machines can't pull job images from Krater, the last at {last:%Y-%m-%d %H:%M} UTC, and none has since. Jobs "
        f"that need a new machine wait, and Krater tries one every {image_copy.FAULT_PAUSE.seconds // 60} minutes. "
        "Check that the registry's host name reaches the portal, that storage's public address answers, and the "
        "portal's log."
    )


def check(session: Session, settings: Settings, *, now: datetime, up_since: datetime | None = None) -> None:
    """Open or clear every condition, and clear task alerts that have gone a whole window without a failure, except
    those that only a run that works clears (`record_success`). `up_since`: since when machines could reach Krater
    (`network_watch.SteadyNetwork`); without it nothing is said of silent ones. The caller commits."""
    from krater.services import partner_silence

    _set_condition(session, "quilt_backlog", _quilt_backlog(session, settings, now), now=now)
    _set_condition(session, "stash_backlog", _stash_backlog(session, settings, now), now=now)
    _set_condition(session, "prices_stale", _prices_stale(session, now), now=now)
    _set_condition(session, "failed_jobs", _failed_jobs(session, now), now=now)
    _set_condition(session, "jobs_waiting", _jobs_waiting(session, settings, now), now=now)
    _set_condition(session, "compute_halted", _compute_halted(session), now=now)
    _set_condition(session, "unknown_charges", _unknown_charges(session, now), now=now)
    _set_condition(session, "destroy_stuck", _destroy_stuck(session, now), now=now)
    _set_condition(session, "machines_unwatched", _machines_unwatched(session, now), now=now)
    _set_condition(session, "low_credit", _low_credit(session), now=now)
    _set_condition(session, "credit_out", _credit_out(session), now=now)
    _set_condition(session, "store_full", _store_full(session, settings), now=now)
    _set_condition(session, "result_archive_waiting", _result_archive_waiting(session), now=now)
    _set_condition(session, "images_no_room", _images_no_room(session, settings, now), now=now)
    _set_condition(session, "images_blocked", _images_blocked(session, settings, now), now=now)
    _set_condition(session, "image_registry", _image_registry(session, settings, now), now=now)
    _set_condition(session, "edge_ping_stale", _edge_ping_stale(session, settings, now), now=now)
    partner_silence.check(session, settings, now=now, up_since=up_since)
    for key, rule in FAILURE_RULES.items():
        if rule.clears_on_success:
            continue
        row = session.get(OpsAlert, key, with_for_update=True)
        if row is not None and row.last_failed_at is not None and now - row.last_failed_at > rule.window:
            # `failures` and `first_failed_at` stay, for the cleared message and the admin page; the next failure,
            # a whole window later, starts the count again (`record_failure`).
            row.opened_at = None
    session.execute(sa.delete(OpsAlertFailure).where(OpsAlertFailure.at < now - HISTORY_KEEP))
    session.flush()


#: How far back `recent` lists problems that never reached their alert's threshold or have cleared.
RECENT_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class Failure:
    at: datetime
    message: str


@dataclass(frozen=True)
class RecentProblem:
    key: str
    title: str
    open: bool
    failures: int
    first_failed_at: datetime | None
    last_failed_at: datetime | None
    message: str
    #: The latest failures (`HISTORY_SHOWN`) within `RECENT_WINDOW`, newest first.
    history: tuple[Failure, ...] = ()
    #: All the failures within `RECENT_WINDOW`, of which `history` is the newest.
    history_count: int = 0


def recent(session: Session, *, now: datetime) -> list[RecentProblem]:
    """Every alert that is open, and every problem seen in the last `RECENT_WINDOW`, newest first, for the admin
    compute page: Slack is otherwise the only place admins see them, and a failure under its alert's threshold
    (four failed scheduler passes, say) is posted nowhere."""
    rows = session.scalars(
        sa.select(OpsAlert)
        .where(sa.or_(OpsAlert.opened_at.is_not(None), OpsAlert.last_failed_at >= now - RECENT_WINDOW))
        .order_by(OpsAlert.last_failed_at.desc().nulls_last())
    ).all()
    since = now - RECENT_WINDOW
    counts = dict(
        session.execute(
            sa.select(OpsAlertFailure.key, sa.func.count())
            .where(OpsAlertFailure.at >= since)
            .group_by(OpsAlertFailure.key)
        ).all()
    )
    problems = []
    for row in rows:
        history = session.execute(
            sa.select(OpsAlertFailure.at, OpsAlertFailure.message)
            .where(OpsAlertFailure.key == row.key, OpsAlertFailure.at >= since)
            .order_by(OpsAlertFailure.at.desc())
            .limit(HISTORY_SHOWN)
        ).all()
        problems.append(
            RecentProblem(
                key=row.key,
                title=_title(row.key),
                open=row.opened_at is not None,
                failures=row.failures,
                first_failed_at=row.first_failed_at,
                last_failed_at=row.last_failed_at,
                message=row.message,
                history=tuple(Failure(at=at, message=message) for at, message in history),
                history_count=counts.get(row.key, 0),
            )
        )
    return _machines_as_one(problems)


def _machines_as_one(problems: list[RecentProblem]) -> list[RecentProblem]:
    """`problems` with those of silent partner machines as one, in the place of the newest."""
    from krater.services import partner_silence

    machines = [each for each in problems if partner_silence.is_key(each.key)]
    if not machines:
        return problems
    # Those that are silent now, or else the last ones that were.
    shown = [each for each in machines if each.open] or machines
    lines = [each.message for each in shown[:HISTORY_SHOWN]]
    if len(shown) > HISTORY_SHOWN:
        lines.append(f"And {len(shown) - HISTORY_SHOWN} more.")
    history = sorted((failure for each in machines for failure in each.history), key=lambda each: each.at, reverse=True)
    one = RecentProblem(
        key=partner_silence.KEY,
        title=partner_silence.TITLE,
        open=any(each.open for each in machines),
        failures=0,
        first_failed_at=min(each.first_failed_at for each in shown),
        last_failed_at=max(each.last_failed_at for each in shown),
        message="\n".join(lines),
        history=tuple(history[:HISTORY_SHOWN]),
        history_count=sum(each.history_count for each in machines),
    )
    place = problems.index(machines[0])
    rest = [each for each in problems if each not in machines]
    return [*rest[:place], one, *rest[place:]]


def _span(delta: timedelta) -> str:
    """ "4 minutes", "1 h 20 min", "2 days 3 h"."""
    minutes = max(0, round(delta.total_seconds() / 60))
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} day{'s' if days != 1 else ''} {hours} h" if hours else f"{days} day{'s' if days != 1 else ''}"


def _cleared_text(row: OpsAlert) -> str:
    """The cleared message: the alert's title, then how long the problem lasted, from its first failure (or the
    condition first seen) to its last."""
    text = f":white_check_mark: *Krater: cleared:* {_title(row.key)}"
    if row.first_failed_at is None or row.last_failed_at is None:
        return text
    first, last = row.first_failed_at, row.last_failed_at
    end = f"{last:%H:%M}" if last.date() == first.date() else f"{last:%Y-%m-%d %H:%M}"
    span = f"{first:%Y-%m-%d %H:%M}–{end} UTC"
    if last - first < timedelta(minutes=1):
        return f"{text}\nSeen once, at {first:%Y-%m-%d %H:%M} UTC."
    if row.key in FAILURE_RULES:
        return f"{text}\n{row.failures} failures over {_span(last - first)} ({span})."
    return f"{text}\nSeen for {_span(last - first)} ({span})."


def _title(key: str) -> str:
    rule = FAILURE_RULES.get(key)
    return rule.title if rule is not None else CONDITION_TITLES.get(key, key)


def _open_text(row: OpsAlert, *, again: bool) -> str:
    title = _title(row.key)
    lines = [f":rotating_light: *Krater: {title}*" + (" (still)" if again else "")]
    if row.key in FAILURE_RULES:
        lines.append(f"{row.failures} failures since {row.first_failed_at:%Y-%m-%d %H:%M} UTC. The last one:")
    if row.message:
        lines.append(f"> {row.message}")
    return "\n".join(lines)


def deliver(
    session: Session,
    slack_client: SlackClient | None,
    channel_id: str | None,
    *,
    now: datetime,
    settings: Settings | None = None,
) -> list[str]:
    """Post each alert that opened, is due a reminder or cleared, and return their keys. Without a channel the
    alerts go to the log instead. A Slack error leaves them for the next run. The caller commits."""
    from krater.services import partner_silence

    rows = session.scalars(
        sa.select(OpsAlert)
        .where(
            ~OpsAlert.key.startswith(f"{partner_silence.KEY}:", autoescape=True),
            sa.or_(
                sa.and_(
                    OpsAlert.opened_at.is_not(None),
                    sa.or_(OpsAlert.notified_at.is_(None), OpsAlert.notified_at <= now - RENOTIFY),
                ),
                sa.and_(OpsAlert.opened_at.is_(None), OpsAlert.notified_at.is_not(None)),
            ),
        )
        .order_by(OpsAlert.key)
        .with_for_update()
    ).all()
    posted = []
    rows, covering = _deliver_outage(session, slack_client, channel_id, rows, posted, now=now)
    for row in rows:
        if covering and row.opened_at is None and _says_outage(row):
            row.notified_at = None  # cleared under the outage alert, which says so once
            continue
        cleared = row.opened_at is None
        text = _cleared_text(row) if cleared else _open_text(row, again=row.notified_at is not None)
        if not _post(slack_client, channel_id, text, cleared=cleared, key=row.key):
            continue
        row.notified_at = None if cleared else now
        posted.append(row.key)
    for post in partner_silence.posts(session, settings or get_settings(), now=now):
        if not _post(slack_client, channel_id, post.text, cleared=post.cleared, key=partner_silence.KEY):
            continue
        for row in post.rows:
            row.notified_at = None if post.cleared else now
        posted.append(partner_silence.KEY)
    session.flush()
    return posted


def _post(slack_client: SlackClient | None, channel_id: str | None, text: str, *, cleared: bool, key: str) -> bool:
    """Post one alert's text (to the log without a channel). False when Slack refused it: try again next run."""
    if slack_client is None or not channel_id:
        (logger.info if cleared else logger.error)("krater ops alert: %s", text)
        return True
    try:
        slack_client.post_message(
            channel_id, blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}], text=text
        )
    except SlackError:
        logger.exception("krater: could not post the ops alert %s; trying again next run", key)
        return False
    return True


def _says_outage(row: OpsAlert) -> bool:
    return any(hint in (row.message or "") for hint in net_errors.OWN_NETWORK_DOWN)


def _deliver_outage(
    session: Session,
    slack_client: SlackClient | None,
    channel_id: str | None,
    rows: list[OpsAlert],
    posted: list[str],
    *,
    now: datetime,
) -> tuple[list[OpsAlert], bool]:
    """Open, remind or clear the `OUTAGE` alert. Returns the rows still to post one by one, and whether the outage
    alert covers this run (its alerts' own posts are then left out)."""
    net = session.get(OpsAlert, OUTAGE, with_for_update=True)
    members = [
        row
        for row in session.scalars(
            sa.select(OpsAlert).where(OpsAlert.opened_at.is_not(None), OpsAlert.key != OUTAGE).with_for_update()
        ).all()
        if _says_outage(row)
    ]
    open_before = net is not None and net.opened_at is not None
    rows = [row for row in rows if row.key != OUTAGE]
    if len(members) >= 2 or (open_before and members):
        net = net or _row(session, OUTAGE)
        if net.opened_at is None:
            net.opened_at, net.first_failed_at, net.notified_at = now, now, None
        net.last_failed_at, net.message = now, members[0].message
        if net.notified_at is None or net.notified_at <= now - RENOTIFY:
            text = _outage_text(members, again=net.notified_at is not None)
            if _post(slack_client, channel_id, text, cleared=False, key=OUTAGE):
                net.notified_at = now
                posted.append(OUTAGE)
        for row in members:
            row.notified_at = now  # quiet while the outage alert covers it
        covered = {row.key for row in members}
        return [row for row in rows if row.key not in covered], True
    if open_before or (net is not None and net.notified_at is not None):
        # Every alert it covered has cleared (or none is left open): one cleared post for all of them. Slack may have
        # refused it in an earlier run.
        net.opened_at = None
        if net.notified_at is not None and _post(
            slack_client, channel_id, _cleared_text(net), cleared=True, key=OUTAGE
        ):
            net.notified_at = None
            posted.append(OUTAGE)
        return rows, True
    return rows, False


def _outage_text(rows: list[OpsAlert], *, again: bool = False) -> str:
    lines = [
        ":rotating_light: *Krater: this server's network or DNS looks down*" + (" (still)" if again else ""),
        f"{len(rows)} alerts failed the same way, so the services are probably fine:",
    ]
    lines += [f"• {_title(row.key)}" for row in rows]
    lines.append(f"> {rows[0].message}")
    return "\n".join(lines)


def beat(session: Session, *, now: datetime) -> None:
    """Record the worker's heartbeat. The caller commits."""
    row = session.get(WorkerHeartbeat, 1)
    if row is None:
        session.add(WorkerHeartbeat(id=1, at=now))
    else:
        row.at = max(row.at, now)
    session.flush()


def worker_alive(session: Session, *, now: datetime) -> tuple[bool, datetime | None]:
    """Whether the worker's heartbeat is fresh, and when it last beat."""
    row = session.get(WorkerHeartbeat, 1)
    if row is None:
        return False, None
    return now - row.at <= HEARTBEAT_STALE, row.at
