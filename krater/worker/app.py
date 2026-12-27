"""The procrastinate App: background jobs and periodic tasks, backed by the same Postgres database.

Run with: `uv run procrastinate --app=krater.worker.app.app worker`
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

import procrastinate

from krater import net_errors, providers
from krater.compute import (
    auto_build,
    checkpoint_watch,
    clusters,
    definition_build,
    egress_guard,
    image_cleanup,
    image_scan,
    machine_use,
    sif_upload,
)
from krater.compute import image_copy as compute_image_copy
from krater.compute import image_import as compute_image_import
from krater.compute import launch as compute_launch
from krater.compute import metrics as compute_metrics
from krater.compute import model_fetch as compute_model_fetch
from krater.compute import reconcile as compute_reconciler
from krater.compute import scheduler as compute_scheduler
from krater.compute import search_quota as compute_search_quota
from krater.compute import ssh_reach as compute_ssh_reach
from krater.compute import storage_cleanup as compute_storage
from krater.compute.image_room import room_for
from krater.compute.image_scanner import TrivyScanner
from krater.compute.search_pacing import SearchPacer
from krater.config import Settings, get_settings
from krater.db import CONNECTION_OPTIONS, get_sessionmaker
from krater.hub import get_hub
from krater.models import ComputeJob, ComputeJobKind, ImageCopy, ImageImport, Project, ProjectRevision
from krater.models.definition_file import BUILD_FAILED
from krater.models.image_import import IMPORT_FAILED
from krater.models.stored_model import MODEL_FAILED, MODEL_PENDING, MODEL_READY
from krater.ospool.accounting import get_accounting_client
from krater.partner.model_sharing import port as share_port
from krater.pricing.catalog import CatalogError, get_price_catalog
from krater.quilt import sender as quilt_sender
from krater.registry import get_registry, registry_behind_proxy, scheduler_registry
from krater.services import (
    box_access,
    compute_jobs,
    compute_watch,
    draft_reminders,
    grants,
    job_copies,
    job_history,
    job_models,
    live_prices,
    network_watch,
    ops_alerts,
    ospool_grants,
    people,
    price_history,
    result_archive,
    slack_notify,
    slack_reviews,
)
from krater.services.actor import Actor
from krater.services.pricing import refresh_prices
from krater.slack import SlackError, get_slack_client
from krater.stash import sender as stash_sender
from krater.stash.access import AccessChecker
from krater.storage import StorageError, get_compute_store, get_job_image_store, get_object_store
from krater.weave import WeaveUnavailableError, get_weave_client

logger = logging.getLogger(__name__)


def _price_client(settings: Settings) -> providers.ComputeProvider | None:
    """The client price history and live prices search: Vast's, whether or not compute runs on it."""
    return providers.client_for("vast", settings)


def _psycopg_conninfo(database_url: str) -> str:
    """Turn a SQLAlchemy-style URL (`postgresql+psycopg://...`) into a plain libpq conninfo string."""
    return database_url.replace("postgresql+psycopg://", "postgresql://", 1)


#: Seconds a stopping worker lets its tasks run before `context.should_abort` tells the long ones to stop. Until the
#: last task has ended no new worker starts, so in every deploy a long task holds up every job's start.
STOP_GRACE_SECONDS = 5.0


class KraterApp(procrastinate.App):
    async def run_worker_async(self, **kwargs) -> None:
        """One job more at a time than `--concurrency` says, where the worker serves the `images` queue: `model_fetch`
        can take that long, and must not keep a place from the scheduler."""
        if kwargs.get("concurrency") and (not kwargs.get("queues") or "images" in kwargs["queues"]):
            kwargs["concurrency"] += 1
        await super().run_worker_async(**kwargs)


app = KraterApp(
    worker_defaults={"shutdown_graceful_timeout": STOP_GRACE_SECONDS},
    # `min_size`/`max_size`: the web app also opens this same connector (see `krater.web.app`'s
    # lifespan) purely to defer jobs, which needs far fewer connections than a worker actually running
    # tasks -- kept small so `create_app()` (and every test that builds one) doesn't reserve a large
    # pool it barely uses.
    connector=procrastinate.PsycopgConnector(
        conninfo=_psycopg_conninfo(get_settings().database_url),
        min_size=1,
        max_size=5,
        kwargs=dict(CONNECTION_OPTIONS),
    ),
)


@app.periodic(cron="* * * * *")
@app.task(name="heartbeat")
def heartbeat(timestamp: int) -> None:
    """Log once a minute, and record it for `/healthz/worker`, so it's easy to see the worker and its scheduler are
    alive."""
    logger.info("krater worker heartbeat", extra={"timestamp": timestamp})
    session = get_sessionmaker()()
    try:
        ops_alerts.beat(session, now=datetime.fromtimestamp(timestamp, tz=UTC))
        session.commit()
    finally:
        session.close()


def _report_failure(key: str, message: str) -> None:
    """Count a task's failure towards an admin alert (`krater.services.ops_alerts`), in a session of its own: the
    task's was just rolled back. Never raises: an alert that can't be recorded mustn't hide the failure's own log."""
    session = get_sessionmaker()()
    try:
        ops_alerts.record_failure(session, key, message, now=datetime.now(UTC))
        session.commit()
    except Exception:
        logger.exception("krater: could not record a failure of %s for the admin alerts", key)
        session.rollback()
    finally:
        session.close()


def _failure(exc: BaseException) -> str:
    """What failed and why for an alert: the error, its root cause (a DNS lookup, a refused connection ...) and what
    that usually means (`krater.net_errors`)."""
    return net_errors.describe(exc, limit=1000)


#: Problems an alert quotes from one scheduler pass; the rest are counted.
PASS_PROBLEMS_SHOWN = 3


def _pass_errors(result: compute_scheduler.PassResult) -> str:
    """The alert text for a scheduler pass that finished with provider errors: what failed and why."""
    shown = result.problems[:PASS_PROBLEMS_SHOWN]
    text = f"{result.errors} provider error{'s' if result.errors != 1 else ''} in one pass"
    if not shown:
        return text + "; see the worker's log."
    text += ": " + "; ".join(shown)
    if result.errors > len(shown):
        text += f"; and {result.errors - len(shown)} more (see the worker's log)"
    return text if text.endswith((".", ")")) else text + "."


@app.periodic(cron="*/5 * * * *")
@app.task(name="ops_watch")
def ops_watch(timestamp: int) -> None:
    """Every five minutes: check for problems and post the admin alerts that changed (`krater.services.ops_alerts`)."""
    settings = get_settings()
    now = max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC))
    session = get_sessionmaker()()
    try:
        ops_alerts.check(session, settings, now=now)
        session.commit()
        channel = settings.slack_alerts_channel_id or None
        ops_alerts.deliver(session, get_slack_client() if channel else None, channel, now=now)
        session.commit()
    except Exception:
        logger.exception("krater.ops_watch failed")
        session.rollback()
    finally:
        session.close()


#: A running job is orphaned once its worker is gone, or hasn't sent procrastinate's heartbeat (every 10 s) for this
#: long. A worker killed mid-job (out of memory, or a restart that couldn't wait) leaves the job in `doing` for good,
#: and its lock with it: one orphaned `compute_schedule` held the scheduler's lock on local staging for almost 4 days,
#: and every scheduler pass and reconciliation queued behind it while the worker's heartbeat stayed healthy.
STALLED_WORKER_SECONDS = 120
STALLED_SWEEP_LOCK = "stalled_jobs_sweep"


async def fail_stalled_jobs(job_manager: procrastinate.manager.JobManager) -> list[str]:
    """End every orphaned job as failed, which frees its lock, and name them ("task #id")."""
    ended = []
    for job in await job_manager.get_stalled_jobs(seconds_since_heartbeat=STALLED_WORKER_SECONDS):
        try:
            await job_manager.finish_job_by_id_async(job.id, status=procrastinate.jobs.Status.FAILED, delete_job=False)
        except procrastinate.exceptions.ConnectorException:
            logger.warning("krater: job %s (%s) ended before it could be marked failed", job.id, job.task_name)
            continue
        logger.warning("krater: ended job %s (%s) as failed: its worker stopped while it ran", job.id, job.task_name)
        ended.append(f"{job.task_name} #{job.id}")
    return ended


@app.periodic(cron="* * * * *")
@app.task(name="stalled_jobs_sweep", queueing_lock=STALLED_SWEEP_LOCK, pass_context=True)
async def stalled_jobs_sweep(context: procrastinate.JobContext, timestamp: int) -> None:
    """Every minute: end the jobs whose worker died as failed (`fail_stalled_jobs`). They aren't run again, since one
    cut off halfway may not be safe to repeat: every periodic task runs again on its next tick anyway, and the Slack,
    Quilt and Stash tasks have periodic runs that catch up. Opens the "stalled_jobs" admin alert."""
    try:
        ended = await fail_stalled_jobs(context.app.job_manager)
    except Exception:
        logger.exception("krater.stalled_jobs_sweep failed")
        return
    if ended:
        message = "Ended as failed after their worker stopped: " + ", ".join(ended) + ". See the worker's log."
        await asyncio.to_thread(_report_failure, "stalled_jobs", message)


# --------------------------------------------------------------------------------------------------
# GPU pricing: a daily refresh of the aggregated Vast catalog `/pricing` and the budget estimator read.
# See `krater.services.pricing` and `docs/dev/pricing.md`. Also runnable directly for a manual refresh
# via `python -m krater.pricing.refresh_once`.
# --------------------------------------------------------------------------------------------------


@app.periodic(cron=get_settings().pricing_refresh_cron)
@app.task(name="pricing_refresh")
def pricing_refresh(timestamp: int) -> None:
    """Fetch, aggregate and atomically replace `GpuPrice`. Fails soft: on a source error, this logs and
    leaves the last successfully-refreshed prices in place (see `refresh_prices`'s docstring)."""
    del timestamp
    session = get_sessionmaker()()
    try:
        count = refresh_prices(session, get_price_catalog())
        session.commit()
        logger.info("krater pricing_refresh: %d accelerator/count groups", count)
    except CatalogError:
        logger.exception("krater.pricing_refresh task failed; keeping last known prices")
        session.rollback()
    finally:
        session.close()


# --------------------------------------------------------------------------------------------------
# Krater Compute: Krater's own Vast price history. See `krater.services.price_history`. Only the worker
# holds a Vast client; without a usable one (no key, or the fake in production) this does nothing. It runs with
# compute off too, so the budget estimator has interruptible prices before launching opens; it stops at half of
# Vast's daily search quota, leaving the rest to the scheduler.
# --------------------------------------------------------------------------------------------------


def _price_history_cron() -> str:
    """The cron for `price_history_interval_minutes` (a divisor of 60, or whole hours), built at import time: a
    change takes effect when the worker restarts. Runs at 5 past, away from the hourly tasks."""
    minutes = get_settings().price_history_interval_minutes
    if minutes >= 60:
        hours = minutes // 60
        return "5 * * * *" if hours == 1 else f"5 */{hours} * * *"
    return f"*/{minutes} * * * *"


#: Seconds between price-history searches: 36 searches take about 75 s, leaving the scheduler room under Vast's
#: rate limit.
PRICE_HISTORY_SEARCH_PAUSE_SECONDS = 2.0


@app.periodic(cron=_price_history_cron())
@app.task(name="price_history_record", pass_context=True)
def price_history_record(context: procrastinate.JobContext, timestamp: int) -> None:
    """Sample Vast's prices for the tracked GPU models. Fails soft: a failed run leaves a gap in the history. A worker
    that is stopping keeps what it has, and the next worker takes the rest."""
    settings = get_settings()
    client = _price_client(settings)
    if client is None:
        return
    session = get_sessionmaker()()
    try:
        result = price_history.record(
            session,
            client,
            gpu_names=settings.price_history_gpus,
            disk_gb=settings.price_history_disk_gb,
            now=datetime.fromtimestamp(timestamp, tz=UTC),
            # Vast rate-limits about 30 searches in quick succession (staging, 2026-10-11).
            pause_seconds=PRICE_HISTORY_SEARCH_PAUSE_SECONDS,
            should_stop=context.should_abort,
        )
        compute_search_quota.record(session, client.search_quota, now=datetime.now(UTC))
        price_history.prune_observations(session, now=datetime.now(UTC))
        session.commit()
        logger.info(
            "krater price_history_record: %d samples, %d failed%s",
            result.written,
            result.failed,
            " (stopped early)" if result.stopped_early else "",
        )
        if result.cut_off:
            price_history_record.defer(timestamp=timestamp)
    except Exception as exc:
        logger.exception("krater.price_history_record failed")
        session.rollback()
        _report_failure("price_history", _failure(exc))
    finally:
        session.close()


#: The scheduler's memory of when it last searched for what (`krater.compute.search_pacing`), for this process.
SEARCH_PACER = SearchPacer()

#: Whether Krater's own network is up, asked before acting on a silent runner (`krater.services.network_watch`). One
#: for the process: it remembers whether its outbound test has ever passed here.
NETWORK_CHECK = network_watch.LiveNetworkCheck(edge_ping_expected=get_settings().edge_ping_expected)

#: Whether each box's direct SSH port takes connections (`krater.compute.ssh_reach`). One for the process: it
#: remembers each answer, so a box is tested once.
SSH_CHECK = compute_ssh_reach.LiveSshCheck()

#: Only one scheduler pass runs at a time, so a slow pass can't overlap the next minute's and rent twice.
COMPUTE_SCHEDULER_LOCK = "compute_scheduler"


@app.periodic(cron="* * * * *")
@app.task(name="compute_schedule", lock=COMPUTE_SCHEDULER_LOCK, queueing_lock=COMPUTE_SCHEDULER_LOCK)
def compute_schedule(timestamp: int) -> None:
    """One Krater Compute scheduler pass (`krater.compute.scheduler`) over every enabled provider with a usable
    client; with none, nothing is rented or destroyed. One provider runs `run_pass`, as before there could be more."""
    _schedule_compute(timestamp)


#: Only one kick waits in the queue at a time: the pass that it starts sees all that was queued until then.
COMPUTE_KICK_LOCK = "compute_schedule_now"


@app.task(name="compute_schedule_now", lock=COMPUTE_SCHEDULER_LOCK, queueing_lock=COMPUTE_KICK_LOCK)
def compute_schedule_now() -> None:
    """The same as `compute_schedule`, before its next minute. The searches of the providers that rent machines out keep
    their own pace (`SEARCH_PACER`)."""
    _schedule_compute(int(time.time()))


def kick_compute() -> None:
    """Defer `compute_schedule_now`, after a job for partner compute is queued or one there ended: its machines are
    there already, and a job shouldn't wait for the next minute. Never fails the caller: the periodic pass is the
    safety net."""
    try:
        compute_schedule_now.defer()
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer compute_schedule_now; the periodic pass starts the job", exc_info=True)


@app.periodic(cron="* * * * * 20,40")
@app.task(name="compute_schedule_clusters", lock=COMPUTE_SCHEDULER_LOCK, queueing_lock="compute_schedule_clusters")
def compute_schedule_clusters(timestamp: int) -> None:
    """Between the scheduler's passes, one that looks at clusters only, while one waits for a machine: its other
    machines do nothing until it has it (`krater.compute.clusters.in_motion`)."""
    session = get_sessionmaker()()
    try:
        if not clusters.in_motion(session):
            return
    finally:
        session.close()
    _schedule_compute(timestamp, only_clusters=True)


def _schedule_compute(timestamp: int, *, only_clusters: bool = False) -> None:
    settings = get_settings()
    several = len(settings.compute_provider_names) > 1
    client = None if several else providers.get_provider(settings)
    if not several and client is None:
        return
    session = get_sessionmaker()()
    try:
        common = {
            "now": max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC)),
            "runner_sha256": compute_launch.runner_sha256(settings.compute_runner_binary_path),
            "weave_client": get_weave_client(),
            "pacer": SEARCH_PACER,
            "network": NETWORK_CHECK,
            "ssh_check": SSH_CHECK,
            "only_clusters": only_clusters,
            "registry": scheduler_registry(),
            "image_store": get_job_image_store()
            if settings.compute_image_imports or settings.compute_definition_files
            else None,
        }
        if several:
            result = compute_scheduler.run_all(session, settings, **common)
        else:
            result = compute_scheduler.run_pass(session, client, settings, **common)
        if result.errors:
            _report_failure("compute_schedule", _pass_errors(result))
        if result.rented or result.destroyed or result.swept or result.errors:
            logger.info(
                "krater compute_schedule: rented %d, destroyed %d, swept %d, errors %d",
                len(result.rented),
                len(result.destroyed),
                len(result.swept),
                result.errors,
            )
        # Budget warnings and stops go out now, not at the next Slack reconcile: a final warning that waits up to
        # `slack_reconcile_interval_minutes` could reach the channel after the stop it warns about.
        try:
            slack_notify.sync_budget_notifications(session, get_slack_client())
            session.commit()
        except SlackError:
            logger.exception("krater.compute_schedule: budget notices failed; the Slack reconcile retries them")
            session.rollback()
    except Exception as exc:
        logger.exception("krater.compute_schedule failed")
        session.rollback()
        _report_failure("compute_schedule", _failure(exc))
    finally:
        session.close()


@app.periodic(cron="7 * * * *")
@app.task(name="compute_reconcile", lock=COMPUTE_SCHEDULER_LOCK)
def compute_reconcile(timestamp: int) -> None:
    """Hourly: replace Krater Compute's spend estimate with each provider's own charges (`krater.compute.reconcile`),
    for every enabled provider that reports them, and read each one's credit. Shares the scheduler's lock, since both
    write instance estimates."""
    del timestamp
    settings = get_settings()
    for provider in providers.enabled(settings):
        if not provider.capabilities.charges:
            continue  # without the provider's charges, Krater's estimate is the spend (no credit read, as before)
        client = provider.client(settings)
        if client is None:
            continue
        _reconcile_one(provider, client, settings)


def _reconcile_one(provider: providers.ProviderInfo, client, settings: Settings) -> None:
    session = get_sessionmaker()()
    try:
        try:
            result = compute_reconciler.run(session, client, settings, now=datetime.now(UTC), provider=provider.name)
            logger.info(
                "krater compute_reconcile %s: %d projects, %d alerts, %d unknown sources",
                provider.name,
                result.projects,
                result.alerts,
                len(result.unknown_sources),
            )
        except Exception as exc:
            logger.exception("krater.compute_reconcile failed for %s", provider.name)
            session.rollback()
            _report_failure("compute_reconcile", _failure(exc))
        try:
            # The account's credit, for the low credit alert and the admin overview. Its own step: a failure here
            # mustn't count as a failed reconciliation, and the last reading stays on the page.
            compute_watch.record_credit(session, provider.name, client.account_credit(), now=datetime.now(UTC))
            session.commit()
        except Exception:
            logger.exception("krater.compute_reconcile: reading %s's credit failed", provider.name)
            session.rollback()
    finally:
        session.close()


#: A run can take longer than an hour (a finished project with many files): two never delete, or count, together.
STORAGE_CLEANUP_LOCK = "compute_storage_cleanup"


@app.periodic(cron="37 * * * *")
@app.task(name="compute_storage_cleanup", lock=STORAGE_CLEANUP_LOCK, queueing_lock=STORAGE_CLEANUP_LOCK)
def compute_storage_cleanup(timestamp: int) -> None:
    """Hourly: delete the files of finished projects whose date has come, count what's stored per project
    (`krater.services.compute_watch`), end the definition builds that no new job can run and delete image files that no
    ready image uses (`krater.compute.image_cleanup`), and, with compute on, abort unfinished multipart uploads of jobs
    that have ended (`krater.compute.storage_cleanup`). All but the last run with compute off too: finished projects
    keep files from when it was on, and the images share the store."""
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    session = get_sessionmaker()()
    try:
        store = get_compute_store()
        images = get_job_image_store()
        # Raised after the rest is done: with the images on a service of their own, only that one may be down.
        failed: StorageError | None = None
        try:
            deleted = compute_watch.delete_due_files(session, store, images, now=now)
            if deleted:
                logger.info("krater compute_storage_cleanup: deleted the files of %d finished projects", len(deleted))
        except StorageError as exc:
            failed = exc
        image_cleanup.release_builds(session, now=now)
        unused = image_cleanup.delete_unused(session, images)
        failed = failed or unused.error
        if unused.objects:
            logger.info("krater compute_storage_cleanup: deleted %d unused image files", unused.objects)
        job_models.clean_up(session, store, now=now)
        if providers.active(get_settings()) is not None:
            aborted = compute_storage.abort_abandoned_uploads(session, store, now=now)
            if aborted:
                logger.info("krater compute_storage_cleanup: aborted %d unfinished uploads", aborted)
            pruned = compute_storage.prune_code_inputs(session, store, now=now)
            if pruned:
                logger.info("krater compute_storage_cleanup: deleted %d unused code folders", pruned)
        # Images on a service of their own take no space from this store.
        compute_watch.record_storage(
            session,
            store,
            get_object_store(),
            images if images is not store else None,
            job_images_apart=bool(get_settings().compute_image_s3_endpoint_url),
            now=now,
        )
        session.commit()
        if failed is not None:
            raise failed
    except Exception as exc:
        logger.exception("krater.compute_storage_cleanup failed")
        session.rollback()
        _report_failure("compute_storage_cleanup", _failure(exc))
    finally:
        session.close()


STORAGE_WRITES_LOCK = "storage_writes"


@app.periodic(cron="*/5 * * * *")
@app.task(name="storage_write_check", lock=STORAGE_WRITES_LOCK, queueing_lock=STORAGE_WRITES_LOCK)
def storage_write_check(timestamp: int) -> None:
    """Every five minutes: see that each bucket still takes a write (`compute_watch.failed_writes`), and count a
    failure towards the "storage_writes" admin alert. With compute off too: screenshots need the storage as well. If
    this can't run at all, the "jobs_waiting" alert or `/healthz/worker` says so, and an open alert stays open."""
    try:
        compute, images = get_compute_store(), get_job_image_store()
        stores = {"screenshots": get_object_store(), "checkpoints and outputs": compute}
        if images is not compute:
            stores["job images"] = images
        failed = compute_watch.failed_writes(stores)
    except Exception as exc:
        logger.exception("krater.storage_write_check failed")
        failed = _failure(exc)
    if failed is not None:
        _report_failure("storage_writes", failed)
        return
    session = get_sessionmaker()()
    try:
        ops_alerts.record_success(session, "storage_writes", now=datetime.now(UTC))
        session.commit()
    finally:
        session.close()


RESULT_ARCHIVE_LOCK = "result_archive"
#: A run starts no new file after this long, so it doesn't hold one of the worker's two slots all hour.
RESULT_ARCHIVE_SECONDS = 10 * 60


@app.periodic(cron="7,22,52 * * * *")
@app.task(name="result_archive", lock=RESULT_ARCHIVE_LOCK, queueing_lock=RESULT_ARCHIVE_LOCK)
def result_archive_run(timestamp: int) -> None:
    """Move the results of completed projects whose deletion date has come to the staff archive
    (`krater.services.result_archive`), before `compute_storage_cleanup` deletes the rest of their files."""
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    deadline = time.monotonic() + RESULT_ARCHIVE_SECONDS
    session = get_sessionmaker()()
    try:
        store = get_compute_store()
        done, failed = result_archive.run_due(
            session,
            store,
            now=now,
            cap_bytes=get_settings().result_archive_max_gb * 1024**3,
            stop=lambda: time.monotonic() > deadline,
        )
        failed += result_archive.purge_removed(session, store)[1]
        if done:
            logger.info("krater result_archive: archived the results of %d projects", done)
        if failed:
            _report_failure("result_archive", "; ".join(failed)[:1000])
    except Exception as exc:
        logger.exception("krater.result_archive failed")
        session.rollback()
        _report_failure("result_archive", _failure(exc))
    finally:
        session.close()


#: One at a time: each downloads and builds an image of up to tens of GB on the worker's disk.
IMAGE_IMPORT_LOCK = "image_import"


@app.periodic(cron="* * * * *")
@app.task(
    name="image_import", queue="images", lock=IMAGE_IMPORT_LOCK, queueing_lock=IMAGE_IMPORT_LOCK, pass_context=True
)
def image_import(context: procrastinate.JobContext, timestamp: int) -> None:
    """Every minute, with `KRATER_COMPUTE_IMAGE_IMPORTS` on: make the next waiting copy of a job's image
    (`krater.compute.image_copy`) and build the next waiting SIF (`krater.compute.image_import`). On its own `images`
    queue, which the import worker serves (docker-compose.yml), so long work never holds up the scheduler. In production
    it runs only there, behind the egress proxy, and each copy and build starts by proving that. A worker that is
    stopping stops its work, and the image waits for the next one."""
    del timestamp
    settings = get_settings()
    if not settings.compute_image_imports:
        return
    proxy = settings.compute_image_egress_proxy
    guarded = settings.compute_image_egress_guarded and bool(proxy)
    # Half of the two settings is a mistake anywhere; none of them is a developer's machine.
    if not guarded and (settings.env == "production" or settings.compute_image_egress_guarded or proxy):
        _report_failure(
            "image_import",
            "The `images` queue is served by a worker that isn't set up behind the egress proxy, so it builds nothing. "
            "Run the import worker, and the main worker with `--queues=default` (docs/compute/images.md, "
            '"Running the imports").',
        )
        return

    scanner = None
    if settings.compute_image_scans:
        scanner = TrivyScanner(compute_image_import.builder_for(settings, should_stop=context.should_abort))

    def prepare() -> None:
        if guarded:
            egress_guard.prove(proxy)
        if scanner is not None:
            scanner.prepare(datetime.now(UTC))

    # The job's lock alone doesn't protect a running build: it is freed when the worker only looks dead.
    work_dir = settings.compute_image_work_dir
    folder = compute_image_import.work_folder(work_dir) if work_dir else contextlib.nullcontext()
    session = get_sessionmaker()()
    try:
        with folder:
            store = get_job_image_store()
            registry = registry_behind_proxy(proxy) if guarded else get_registry()

            def clock() -> datetime:
                return datetime.now(UTC)

            try:
                compute_image_import.abort_unfinished_uploads(store)
            except StorageError as exc:
                logger.warning("krater.image_import: couldn't abort unfinished uploads (%s)", type(exc).__name__)
            scans = None
            if scanner is not None:
                scans = image_scan.ImageScans(
                    session, scanner, store, registry, settings, clock, should_stop=context.should_abort
                )

            def failed(row: ImageCopy | ImageImport | None) -> bool:
                """Whether an admin must look. A blocked image is its team's to fix."""
                return row is not None and row.state == IMPORT_FAILED and not (scans and scans.blocks(row))

            copied = compute_image_copy.run_next(
                session,
                store,
                registry,
                settings,
                clock=clock,
                prepare=prepare,
                should_stop=context.should_abort,
                scan=scans and scans.copy,
            )
            # The alert goes to Slack, so it names the row, never the image or the tool's words.
            if failed(copied):
                _report_failure(
                    "image_import",
                    f"Copy {copied.id} for project {copied.project_id} failed. Its error is in `image_copies`.",
                )
            if context.should_abort():
                return
            built = compute_image_import.run_next(
                session,
                compute_image_import.builder_for(settings, should_stop=context.should_abort),
                store,
                registry,
                settings,
                clock=clock,
                prepare=prepare,
                scan=scans and scans.source,
            )
            if failed(built):
                _report_failure(
                    "image_import",
                    f"Import {built.id} for project {built.project_id} failed. Its error is on "
                    f"{settings.base_url.rstrip('/')}/admin/images?state={IMPORT_FAILED}#imports",
                )
            if scans is None or context.should_abort():
                return
            scanned = scans.next(idle=copied is None and built is None, prepare=prepare)
            if scanned is not None and scans.is_news(scanned):
                _report_failure(
                    "image_scan",
                    f"Scan {scanned.id} for project {scanned.project_id} failed. Its error is in `image_scans`. A job "
                    "on an image that was never scanned fails too.",
                )
    except (egress_guard.Unguarded, compute_image_import.NotReady) as exc:
        logger.error("krater.image_import: %s", exc)
        session.rollback()
        _report_failure("image_import", f"{exc} It builds nothing until that is fixed (docs/compute/images.md).")
    except Exception as exc:
        # As above: a database error's text quotes the row it was writing.
        logger.error("krater.image_import failed (%s)", type(exc).__name__)
        session.rollback()
        _report_failure("image_import", f"The import task stopped on a {type(exc).__name__}.")
    finally:
        session.close()


MODEL_FETCH_LOCK = "model_fetch"


@app.periodic(cron="* * * * *")
@app.task(name="model_fetch", queue="images", lock=MODEL_FETCH_LOCK, queueing_lock=MODEL_FETCH_LOCK, pass_context=True)
def model_fetch(context: procrastinate.JobContext, timestamp: int) -> None:
    """Fetch the next model that a job waits for from Hugging Face (`krater.compute.model_fetch`). On the `images`
    queue, because it can take long: where that has a worker of its own, the scheduler never waits for a model. It runs
    nothing of what it fetches, so any worker may do it, unlike an image import."""
    del timestamp
    settings = get_settings()
    if compute_model_fetch.limit_bytes(settings) <= 0:
        return
    session = get_sessionmaker()()
    try:
        model = compute_model_fetch.run_next(
            session,
            get_compute_store(),
            get_hub(settings.compute_image_egress_proxy),
            settings,
            clock=lambda: datetime.now(UTC),
            should_stop=context.should_abort,
        )
        if model is None:
            if share_port(session) is not None and compute_model_fetch.add_sums(
                session,
                get_compute_store(),
                settings,
                clock=lambda: datetime.now(UTC),
                should_stop=context.should_abort,
            ):
                kick_model_fetch()
            return
        if model.state == MODEL_READY:
            kick_compute()
        elif model.state == MODEL_FAILED:
            _report_failure("model_fetch", f"Model {model.id} couldn't be fetched. Its error is in `stored_models`.")
        if model.state != MODEL_PENDING or model.next_try_at is None:
            kick_model_fetch()  # it, or the next one, goes on now
    except Exception as exc:
        logger.exception("krater.model_fetch failed")
        session.rollback()
        _report_failure("model_fetch", _failure(exc))
    finally:
        session.close()


def kick_model_fetch() -> None:
    """Defer `model_fetch` before its next minute. Never fails the caller."""
    try:
        model_fetch.defer(timestamp=int(time.time()))
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer model_fetch; it runs every minute anyway", exc_info=True)


DEFINITION_BUILD_LOCK = "definition_builds"


@app.periodic(cron="* * * * *")
@app.task(name="definition_builds", queue="images", lock=DEFINITION_BUILD_LOCK, queueing_lock=DEFINITION_BUILD_LOCK)
def definition_builds(timestamp: int) -> None:
    """Every minute, with `KRATER_COMPUTE_DEFINITION_FILES` on: end builds whose ticket ran out, delete what failed
    ones left, and check the next uploaded SIF (`krater.compute.definition_build`). It builds nothing itself. On the
    `images` queue, since it reads files of up to 20 GB."""
    del timestamp
    if not get_settings().compute_definition_files:
        return
    session = get_sessionmaker()()
    store, builder = get_job_image_store(), definition_build.get_builder()
    try:
        definition_build.end_expired(session, builder, now=datetime.now(UTC))
        session.commit()
        refused = definition_build.clean_up(session, store)
        if refused:
            _report_failure("definition_build", f"Storage didn't delete what {refused} failed builds left.")
        build = definition_build.check_next(session, store, builder, clock=lambda: datetime.now(UTC))
        if build is not None and build.state == BUILD_FAILED:
            _report_failure("definition_build", f"Build {build.id} failed its check. Its page says why.")
    except Exception as exc:
        # As for imports: only the kind of error, since a database error's text quotes the row.
        logger.error("krater.definition_builds failed (%s)", type(exc).__name__)
        session.rollback()
        _report_failure("definition_build", f"The definition build task stopped on a {type(exc).__name__}.")
    finally:
        session.close()


BUILD_MACHINES_LOCK = "definition_build_machines"


@app.periodic(cron="* * * * *")
@app.task(name="definition_build_machines", lock=BUILD_MACHINES_LOCK, queueing_lock=BUILD_MACHINES_LOCK)
def definition_build_machines(timestamp: int) -> None:
    """Every minute, with build machines set up: start the builds that admins want, rent their machines, and delete each
    one that no open build is on (`krater.compute.auto_build`). Also with `KRATER_COMPUTE_DEFINITION_BUILDER` switched
    back, for what is left. Not on the `images` queue: a machine that costs money can't wait for an import."""
    del timestamp
    settings = get_settings()
    session = get_sessionmaker()()
    try:
        machines = providers.build_machines(settings)
        if machines is None:
            left = auto_build.machines_left(session)
            if left:
                # Whatever the builder is set to now: nothing else deletes them.
                _report_failure(
                    "build_machines",
                    f"Krater has no usable credentials to delete {left} build machine(s), which may still cost money. "
                    "Delete them at the provider, or give the credentials back (docs/compute/azure.md).",
                )
            elif auto_build.on() and auto_build.not_set_up(session):
                _report_failure("build_machines", "No usable credentials for build machines (docs/compute/azure.md).")
            return
        result = auto_build.run(
            session,
            settings,
            machines,
            weave_client=get_weave_client(),
            store=get_job_image_store(),
            files=get_compute_store(),
            room=room_for(settings),
            clock=lambda: datetime.now(UTC),
        )
        if result.problems:
            _report_failure("build_machines", "; ".join(result.problems))
        if result.started or result.rented or result.destroyed:
            logger.info(
                "krater definition_build_machines: started %d, rented %d, destroyed %d",
                result.started,
                len(result.rented),
                len(result.destroyed),
            )
    except providers.ProviderError as exc:
        logger.warning("krater.definition_build_machines: %s", exc)
        session.rollback()
        _report_failure("build_machines", f"Krater can't see its build machines: {exc}")
    except Exception as exc:
        # Only the kind of error: a database error's text quotes the row.
        logger.error("krater.definition_build_machines failed (%s)", type(exc).__name__)
        session.rollback()
        _report_failure("build_machines", f"The task stopped on a {type(exc).__name__}.")
    finally:
        session.close()


SIF_UPLOAD_LOCK = "sif_uploads"


@app.periodic(cron="* * * * *")
@app.task(name="sif_uploads", queue="images", lock=SIF_UPLOAD_LOCK, queueing_lock=SIF_UPLOAD_LOCK)
def sif_uploads(timestamp: int) -> None:
    """Every minute: end the uploads of SIFs that nobody finished, delete what ended ones left, and check the next
    uploaded file (`krater.compute.sif_upload`). Also with uploads off, for the files from before. On the `images`
    queue, since it reads files of up to 20 GB."""
    del timestamp
    session = get_sessionmaker()()
    try:
        store, now = get_job_image_store(), datetime.now(UTC)
        sif_upload.end_expired(session, now=now)
        session.commit()
        if refused := sif_upload.clean_up(session, store):
            _report_failure("sif_upload", f"Storage didn't delete the files of {refused} uploads that ended.")
        sif_upload.check_next(session, store, now=now)
    except Exception as exc:
        # As for imports: only the kind of error, since a database error's text quotes the row.
        logger.error("krater.sif_uploads failed (%s)", type(exc).__name__)
        session.rollback()
        _report_failure("sif_upload", f"The task that checks uploaded SIFs stopped on a {type(exc).__name__}.")
    finally:
        session.close()


@app.periodic(cron="23 4 * * *")
@app.task(name="compute_metrics_cleanup")
def compute_metrics_cleanup(timestamp: int) -> None:
    """Daily: delete the machines' resource use older than `compute_metrics_retention_days`
    (`krater.compute.metrics`, and partner machines' own, `krater.compute.machine_use`). Runs with compute off too, so
    rows from when it was on still go."""
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    session = get_sessionmaker()()
    try:
        days = get_settings().compute_metrics_retention_days
        deleted = compute_metrics.delete_old(session, now=now, days=days)
        deleted += machine_use.delete_old(session, now=now, days=days)
        session.commit()
        if deleted:
            logger.info("krater compute_metrics_cleanup: deleted %d old rows", deleted)
    except Exception as exc:
        logger.exception("krater.compute_metrics_cleanup failed")
        session.rollback()
        _report_failure("compute_metrics_cleanup", _failure(exc))
    finally:
        session.close()


@app.periodic(cron="53 4 * * *")
@app.task(name="job_history_cleanup")
def job_history_cleanup(timestamp: int) -> None:
    """Daily: delete finished background jobs older than `krater.services.job_history` keeps, a batch at a time."""
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    session = get_sessionmaker()()
    total = 0
    try:
        while deleted := job_history.delete_old(session, now=now):
            session.commit()
            total += deleted
        if total:
            logger.info("krater job_history_cleanup: deleted %d finished jobs", total)
    except Exception as exc:
        logger.exception("krater.job_history_cleanup failed")
        session.rollback()
        _report_failure("job_history_cleanup", _failure(exc))
    finally:
        session.close()


@app.periodic(cron="*/15 * * * *")
@app.task(name="compute_checkpoint_watch")
def compute_checkpoint_watch(timestamp: int) -> None:
    """Every 15 minutes, with compute on: tell a running job's team once per attempt when its checkpoints have
    stopped reaching storage (`krater.compute.checkpoint_watch`)."""
    if providers.active(get_settings()) is None:
        return
    now = datetime.fromtimestamp(timestamp, tz=UTC)
    session = get_sessionmaker()()
    try:
        warned = checkpoint_watch.warn_overdue(session, get_compute_store(), now=now)
        session.commit()
        if warned:
            logger.info("krater compute_checkpoint_watch: warned about %d jobs", warned)
    except Exception as exc:
        logger.exception("krater.compute_checkpoint_watch failed")
        session.rollback()
        _report_failure("compute_checkpoint_watch", _failure(exc))
    finally:
        session.close()


# --------------------------------------------------------------------------------------------------
# Budget grants held for the team's verification in Weave (`krater.services.grants`): written to the
# ledger, and so sent to Quilt, once Weave clears every team member. Runs whether or not compute is on.
# --------------------------------------------------------------------------------------------------

GRANT_RELEASE_LOCK = "grant_release"


@app.periodic(cron="*/5 * * * *")
@app.task(name="grant_release", lock=GRANT_RELEASE_LOCK, queueing_lock=GRANT_RELEASE_LOCK)
def grant_release(timestamp: int) -> None:
    """Every five minutes: release the held budget grants whose teams Weave now clears."""
    now = max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC))
    session = get_sessionmaker()()
    try:
        released = grants.release_ready(session, get_weave_client(), now=now)
        if released:
            logger.info("krater grant_release: released %d held grants", released)
            kick_quilt_delivery()
    except Exception as exc:
        logger.exception("krater.grant_release failed")
        session.rollback()
        _report_failure("grant_release", _failure(exc))
    finally:
        session.close()


# --------------------------------------------------------------------------------------------------
# Admins' SSH access to every box (`krater.services.box_access`): Weave's admin list, copied for the heartbeat.
# --------------------------------------------------------------------------------------------------

BOX_ADMINS_LOCK = "box_admins_sync"


@app.periodic(cron="*/5 * * * *")
@app.task(name="box_admins_sync", lock=BOX_ADMINS_LOCK, queueing_lock=BOX_ADMINS_LOCK)
def box_admins_sync(timestamp: int) -> None:
    """Every five minutes: copy Weave's admin list into `BoxAdmin`, whose keys go on every box. Runs whatever
    KRATER_COMPUTE_MODE says, so the list is current when compute is turned on. On a failure the last list stands,
    but only for `box_access.ROSTER_STALE`."""
    now = max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC))
    session = get_sessionmaker()()
    try:
        box_access.sync_admins(session, get_weave_client(), now=now)
        session.commit()
    except Exception as exc:
        logger.exception("krater.box_admins_sync failed")
        session.rollback()
        _report_failure("box_admins", _failure(exc))
    finally:
        session.close()


# --------------------------------------------------------------------------------------------------
# OSPool grants (`krater.services.ospool_grants`): each grant's usage per day, from OSG's public accounting.
# --------------------------------------------------------------------------------------------------

OSPOOL_USAGE_LOCK = "ospool_usage_import"


@app.periodic(cron=get_settings().ospool_usage_import_cron)
@app.task(name="ospool_usage_import", lock=OSPOOL_USAGE_LOCK, queueing_lock=OSPOOL_USAGE_LOCK)
def ospool_usage_import(timestamp: int) -> None:
    """Daily: read every OSPool grant's usage from OSG's accounting. A grant OSG can't answer for keeps its last
    import (and its page says when that was)."""
    now = max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC))
    session = get_sessionmaker()()
    try:
        failed = ospool_grants.import_all(session, get_accounting_client(), now=now)
        if failed:
            _report_failure("ospool_accounting", f"OSG's accounting couldn't be read for {', '.join(failed)}.")
    except Exception as exc:
        logger.exception("krater.ospool_usage_import failed")
        session.rollback()
        _report_failure("ospool_accounting", _failure(exc))
    finally:
        session.close()


# --------------------------------------------------------------------------------------------------
# Slack: channel/message upkeep, deferred immediately after the web request (or Slack interaction) that
# causes it commits, plus a periodic reconcile for anything missed. See `krater.services.slack_notify`
# and `krater.services.slack_reviews` for the actual logic -- these are thin, self-guarding wrappers
# (each underlying call is a safe-to-retry no-op when it doesn't apply).
# --------------------------------------------------------------------------------------------------


@app.task(name="slack_notify_revision_submitted")
def slack_notify_revision_submitted(revision_id: str) -> None:
    """Ensure the project's channel exists, invite the team, and post the review message. Deferred
    from `krater.web.routers.projects` right after a proposal/amendment/completion submission commits.
    """
    settings = get_settings()
    session = get_sessionmaker()()
    try:
        revision = session.get(ProjectRevision, uuid.UUID(revision_id))
        if revision is None:
            return
        slack_notify.notify_revision_submitted(
            session,
            get_slack_client(),
            get_weave_client(),
            revision=revision,
            feed_channel_id=settings.slack_feed_channel_id or None,
        )
        session.commit()
    except SlackError as exc:
        logger.exception("krater.slack_notify_revision_submitted failed")
        session.rollback()
        _report_failure("slack", f"slack_notify_revision_submitted: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_post_project_update")
def slack_post_project_update(update_id: str) -> None:
    """Post a progress update (or top-up request) to its project's channel. Deferred from the project pages right
    after it commits; the periodic Slack reconcile posts any this misses (`slack_notify.sync_project_updates`)."""
    session = get_sessionmaker()()
    try:
        slack_notify.post_project_update(session, get_slack_client(), update_id=uuid.UUID(update_id))
        session.commit()
    except SlackError as exc:
        logger.exception("krater.slack_post_project_update failed")
        session.rollback()
        _report_failure("slack", f"slack_post_project_update: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_past_project")
def slack_past_project(kind: str, target_id: str) -> None:
    """Tell the admins about a submitted project from before Krater, or its owner about an invitation or a decision
    (`krater.services.slack_notify.past_project_message`). Once: the pages say the same if this fails."""
    session = get_sessionmaker()()
    try:
        slack_notify.past_project_message(
            session,
            get_slack_client(),
            get_weave_client(),
            kind=kind,
            target_id=uuid.UUID(target_id),
            admin_channel_id=get_settings().slack_alerts_channel_id or None,
        )
        session.commit()
    except SlackError as exc:
        logger.exception("krater.slack_past_project failed")
        session.rollback()
        _report_failure("slack", f"slack_past_project: {_failure(exc)}")
    finally:
        session.close()


#: How long to wait before each new try at a Slack task that nothing else does later: telling a team its decision, and
#: who is in its channel. An outage of Slack or Weave can last some hours.
SLACK_RETRIES = tuple(timedelta(minutes=m) for m in (2, 10, 60, 360))


def _try_again(task, attempt: int = 0, **arguments: str) -> None:
    """Run `task` again after a while. Never raises: the failure it follows is already reported."""
    if attempt >= len(SLACK_RETRIES):
        return
    wait = int(SLACK_RETRIES[attempt].total_seconds())
    try:
        task.configure(schedule_in={"seconds": wait}).defer(**arguments, attempt=attempt + 1)
    except Exception:
        logger.exception("krater: could not defer another try of %s", task.name)


@app.task(name="slack_notify_decision")
def slack_notify_decision(revision_id: str, attempt: int = 0) -> None:
    """Post a revision's decision to its channels, and show the outcome on its review message. A no-op if the revision
    is still pending -- see `krater.services.slack_notify.notify_decision` -- so it's safe to defer
    unconditionally after any decision (web, Slack, or admin override). Tried again later if Slack or Weave is down; the
    periodic Slack reconcile posts any decision this misses (`slack_notify.sync_missed_decisions`)."""
    session = get_sessionmaker()()
    try:
        revision = session.get(ProjectRevision, uuid.UUID(revision_id))
        if revision is None:
            return
        slack_notify.notify_decision(session, get_slack_client(), get_weave_client(), revision=revision)
        session.commit()
    except (SlackError, WeaveUnavailableError) as exc:
        logger.exception("krater.slack_notify_decision failed")
        session.rollback()
        _try_again(slack_notify_decision, attempt, revision_id=revision_id)
        _report_failure("slack", f"slack_notify_decision: {_failure(exc)}")
    finally:
        session.close()


def after_copy(job: ComputeJob, actor: Actor, *, reason: str, what: str) -> None:
    """What follows once an admin's copy of a job (`krater.services.job_copies`) is saved."""
    post_job_override(
        job.project, job.id, action=job_copies.AUDIT_COPY, actor_sub=actor.user.weave_sub, reason=reason, what=what
    )
    if job.provider == "partner":
        kick_compute()
    if job.model is not None and not job.model.ready:
        kick_model_fetch()


#: What the project's channel reads of an admin's action on a team's job. A cancelled job has a notice of its own, with
#: the reason (`krater.compute.scheduler`), but a box hasn't.
_OVERRIDES = {
    "cancel": "Ended the box {name}.",
    "end": "Ending the box {name}.",
    "stop": "Stopping the box {name}, after a save of its /workspace.",
    "resume": "Resuming the box {name}.",
    "move": "Starting the box {name} on another machine, from its saved /workspace.",
    "move_job": "Moving {name} to another machine. It saves its checkpoints first, and stays where it is if it can't.",
    "stay": "Stopped the move of {name}: it stays on its machine.",
    "limits": "Changed the limits of {name}: {changed}.",
    "priority": "Changed the priority of {name}: {changed}.",
}


def after_override(job: ComputeJob, actor: Actor, action: str, *, reason: str | None, changed: str = "") -> None:
    """Tell the team what an admin did to their job, once that is saved. Nothing for the team's own actions, which the
    channel doesn't hear of either."""
    if not compute_jobs.is_override(actor, job.project) or (action == "cancel" and job.kind is not ComputeJobKind.BOX):
        return
    post_job_override(
        job.project,
        job.id,
        action=f"compute_job_{action}",
        actor_sub=actor.user.weave_sub,
        reason=(reason or "").strip(),
        what=_OVERRIDES["move_job" if action == "move" and job.kind is ComputeJobKind.JOB else action].format(
            name=job.whole.name, changed=changed
        ),
    )


def post_job_override(
    project: Project, job_id: uuid.UUID, *, action: str, actor_sub: str, reason: str, what: str
) -> None:
    """Defer the channel's notice of what an admin did to a team's job, once that is saved. Never fails the caller, who
    would do it again: the job's history says the same."""
    link = f"{get_settings().base_url.rstrip('/')}/projects/{project.id}/compute/{job_id}"
    try:
        slack_post_admin_override.defer(
            project_id=str(project.id), action=action, actor_sub=actor_sub, reason=reason, extra=f"{what} {link}"
        )
    except Exception:
        logger.warning("krater: could not defer the notice of %s on job %s", action, job_id, exc_info=True)


@app.task(name="slack_post_admin_override")
def slack_post_admin_override(
    project_id: str, *, action: str, actor_sub: str, reason: str | None = None, extra: str | None = None
) -> None:
    """Post an admin-override notice to a project's channel. A no-op if it has none yet. The job carries the
    admin's Patchwork ID, not their name, and the name is read from Weave when the notice is posted."""
    session = get_sessionmaker()()
    try:
        project = session.get(Project, uuid.UUID(project_id))
        if project is None:
            return
        slack_notify.post_admin_override(
            session,
            get_slack_client(),
            project=project,
            action=action,
            actor_name=people.lookup(get_weave_client(), actor_sub).label,
            reason=reason,
            extra=extra,
        )
        session.commit()
    except SlackError as exc:
        logger.exception("krater.slack_post_admin_override failed")
        session.rollback()
        _report_failure("slack", f"slack_post_admin_override: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_post_application_edit")
def slack_post_application_edit(project_id: str, *, actor_sub: str, change: str, reason: str) -> None:
    """Tell a project's channel that a reviewer edited its application. A no-op if it has none. The job carries the
    reviewer's Patchwork ID, and their name is read from Weave when the notice is posted."""
    session = get_sessionmaker()()
    try:
        project = session.get(Project, uuid.UUID(project_id))
        if project is None:
            return
        slack_notify.post_application_edit(
            get_slack_client(),
            project=project,
            actor_name=people.lookup(get_weave_client(), actor_sub).label,
            change=change,
            reason=reason,
        )
    except SlackError as exc:
        logger.exception("krater.slack_post_application_edit failed")
        _report_failure("slack", f"slack_post_application_edit: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_invite_team")
def slack_invite_team(project_id: str, attempt: int = 0) -> None:
    """Invite a project's team to its channel after someone joins, and take a reviewer who joined out of its
    reviewers-only channel. A no-op while the project has no channel: submitting creates it and invites the whole
    team then. Tried again later if Slack or Weave is down."""
    session = get_sessionmaker()()
    try:
        project = session.get(Project, uuid.UUID(project_id))
        if project is None or project.slack_channel_id is None or project.slack_channel_archived:
            return
        slack_client, weave_client = get_slack_client(), get_weave_client()
        slack_notify.ensure_channel(session, slack_client, weave_client, project=project)
        # Someone who joined the team may be a reviewer: they leave its reviewers-only channel now.
        slack_notify.sync_review_channel(session, slack_client, weave_client, project=project)
        session.commit()
    except (SlackError, WeaveUnavailableError) as exc:
        logger.exception("krater.slack_invite_team failed")
        session.rollback()
        _try_again(slack_invite_team, attempt, project_id=project_id)
        _report_failure("slack", f"slack_invite_team: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_remove_from_channel")
def slack_remove_from_channel(project_id: str, user_id: str, attempt: int = 0) -> None:
    """Take someone who left a project's team out of its channel (`slack_notify.remove_from_channel`). Tried again
    later if Slack or Weave is down: until then they read the team's talk with its reviewers."""
    session = get_sessionmaker()()
    try:
        project = session.get(Project, uuid.UUID(project_id))
        if project is None:
            return
        slack_notify.remove_from_channel(
            session, get_slack_client(), get_weave_client(), project=project, user_id=uuid.UUID(user_id)
        )
        session.commit()
    except (SlackError, WeaveUnavailableError) as exc:
        logger.exception("krater.slack_remove_from_channel failed")
        session.rollback()
        _try_again(slack_remove_from_channel, attempt, project_id=project_id, user_id=user_id)
        _report_failure("slack", f"slack_remove_from_channel: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_archive_channel")
def slack_archive_channel(project_id: str) -> None:
    """Tell a just-finished project's channels when they'll be archived (`ARCHIVE_AFTER` later; the periodic
    reconcile archives them then), and archive any that are already due. A no-op unless the project is actually
    `completed`/`withdrawn`, so it's safe to defer unconditionally after every decision/withdrawal."""
    session = get_sessionmaker()()
    try:
        project = session.get(Project, uuid.UUID(project_id))
        if project is None:
            return
        slack_client = get_slack_client()
        slack_notify.announce_archive(session, slack_client, project=project)
        slack_notify.archive_project_channel(session, slack_client, project=project)
        session.commit()
    except SlackError as exc:
        logger.exception("krater.slack_archive_channel failed")
        session.rollback()
        _report_failure("slack", f"slack_archive_channel: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_process_approve")
def slack_process_approve(revision_id: str, slack_user_id: str, response_url: str) -> None:
    """Handle a Slack Approve button click. Deferred from `POST /slack/interactions` so the route
    itself can ack within Slack's 3s window."""
    session = get_sessionmaker()()
    try:
        slack_reviews.process_approve(
            session,
            get_slack_client(),
            get_weave_client(),
            revision_id=uuid.UUID(revision_id),
            slack_user_id=slack_user_id,
            response_url=response_url,
        )
        kick_quilt_delivery()
    except (SlackError, WeaveUnavailableError) as exc:
        logger.exception("krater.slack_process_approve failed")
        session.rollback()
        _try_again(slack_notify_decision, revision_id=revision_id)  # the decision may stand; a no-op if it doesn't
        _report_failure("slack", f"slack_process_approve: {_failure(exc)}")
    finally:
        session.close()


@app.task(name="slack_process_reject")
def slack_process_reject(revision_id: str, slack_user_id: str, reason: str, response_url: str) -> None:
    """Handle a Slack reject-modal submission. Deferred from `POST /slack/interactions`."""
    session = get_sessionmaker()()
    try:
        slack_reviews.process_reject(
            session,
            get_slack_client(),
            get_weave_client(),
            revision_id=uuid.UUID(revision_id),
            slack_user_id=slack_user_id,
            reason=reason,
            response_url=response_url,
        )
        kick_quilt_delivery()
    except (SlackError, WeaveUnavailableError) as exc:
        logger.exception("krater.slack_process_reject failed")
        session.rollback()
        _try_again(slack_notify_decision, revision_id=revision_id)  # the decision may stand; a no-op if it doesn't
        _report_failure("slack", f"slack_process_reject: {_failure(exc)}")
    finally:
        session.close()


def _slack_reconcile_cron() -> str:
    """`*/N * * * *` from `slack_reconcile_interval_minutes`, built at import time: a change
    takes effect when the worker restarts."""
    return f"*/{get_settings().slack_reconcile_interval_minutes} * * * *"


SLACK_RECONCILE_LOCK = "slack_reconcile"


# One at a time: two runs that overlap, as when Slack is slow, would each post the same notices.
@app.periodic(cron=_slack_reconcile_cron())
@app.task(name="slack_reconcile", lock=SLACK_RECONCILE_LOCK, queueing_lock=SLACK_RECONCILE_LOCK)
def slack_reconcile(timestamp: int) -> None:
    """Invite newly-added reviewers to open project channels, post any missed budget warning/teardown
    notifications, archive any finished project's channel that was missed, and post any missed review message or
    decision.
    Thin wrapper around `krater.services.slack_notify.reconcile`."""
    del timestamp
    session = get_sessionmaker()()
    try:
        failed = slack_notify.reconcile(
            session,
            get_slack_client(),
            get_weave_client(),
            feed_channel_id=get_settings().slack_feed_channel_id or None,
        )
        if failed:
            # Each step logged its own error. A run with a failed step counts towards the `slack` alert, so one
            # Slack or Weave hiccup stays quiet and a lasting one still reaches the admins.
            _report_failure("slack", f"slack_reconcile: {', '.join(failed)} failed; see the worker's log")
    except (SlackError, WeaveUnavailableError) as exc:
        # `reconcile` already catches each step's errors and continues; this is a last-resort net.
        logger.exception("krater.slack_reconcile task failed")
        _report_failure("slack", f"slack_reconcile: {_failure(exc)}")
    finally:
        session.close()


DRAFT_REMINDERS_LOCK = "draft_reminders"


# Late morning to early afternoon in US time zones, on weekdays. A few runs, so a backlog goes out in small batches.
@app.periodic(cron="0 15-17 * * 1-5")
@app.task(name="draft_reminders", lock=DRAFT_REMINDERS_LOCK, queueing_lock=DRAFT_REMINDERS_LOCK)
def draft_reminders_send(timestamp: int) -> None:
    """Message the teams whose draft waits (`krater.services.draft_reminders`). A no-op until an admin turns the
    reminders on."""
    now = max(datetime.now(UTC), datetime.fromtimestamp(timestamp, tz=UTC))
    weave_client = get_weave_client()
    checker = AccessChecker(get_settings(), weave_client)
    session = get_sessionmaker()()
    try:
        result = draft_reminders.run(session, weave_client, get_slack_client(), checker.result, now=now)
        if result.reminded:
            logger.info("krater draft_reminders: %d projects, %d messages", result.reminded, result.messages)
        if result.problems:
            _report_failure("draft_reminders", "; ".join(result.problems))
    except Exception as exc:
        logger.exception("krater.draft_reminders failed")
        session.rollback()
        _report_failure("draft_reminders", _failure(exc))
    finally:
        checker.close()
        session.close()


# --------------------------------------------------------------------------------------------------
# Quilt: send the `quilt_outbox` rows the services wrote. A periodic run every minute, plus a kick
# deferred right after a web action commits, so events usually reach Quilt within seconds. See
# `krater.quilt.sender` and docs/quilt-integration.md.
# --------------------------------------------------------------------------------------------------

#: Only one kick waits in the queue at a time; more kicks while one waits add nothing.
QUILT_KICK_LOCK = "quilt_deliver_now"


#: Why a delivery run stopped (`DeliveryResult.stopped`), for the admin alert.
_QUILT_STOPPED = {
    "no_token": "Weave gave Krater no `quilt` token: check that Krater's app in Weave allows the `quilt` scope.",
}
_QUILT_STOPPED_HTTP = (
    "Quilt answered {}: check KRATER_QUILT_URL, the `quilt` scope on Krater's app in Weave, and the Weave client id "
    "on the Ganymede patch in Quilt."
)


def _quilt_deliver() -> None:
    session = get_sessionmaker()()
    try:
        result = quilt_sender.run(session, get_weave_client(), get_settings())
        if result is not None and result.failed:
            _report_failure("quilt", f"Quilt refused {result.failed} events for good; see the outbox on /admin.")
        if result is not None and result.stopped:
            # Nothing gets through until someone fixes the setup, so count it towards the alert like a crash.
            _report_failure("quilt", _QUILT_STOPPED.get(result.stopped, _QUILT_STOPPED_HTTP).format(result.stopped))
        if result is not None and (result.sent or result.retried or result.failed):
            logger.info(
                "krater quilt_deliver: sent %d, retry %d, failed %d",
                result.sent,
                result.retried,
                result.failed,
            )
    except Exception as exc:
        logger.exception("krater.quilt_deliver failed")
        session.rollback()
        _report_failure("quilt", _failure(exc))
    finally:
        session.close()


@app.periodic(cron="* * * * *")
@app.task(name="quilt_deliver")
def quilt_deliver(timestamp: int) -> None:
    """Send due outbox rows to Quilt. A no-op while `KRATER_QUILT_URL` is blank."""
    del timestamp
    _quilt_deliver()


@app.task(name="quilt_deliver_now", queueing_lock=QUILT_KICK_LOCK)
def quilt_deliver_now() -> None:
    """The same as `quilt_deliver`, deferred after a web action commits."""
    _quilt_deliver()


def kick_quilt_delivery() -> None:
    """Defer `quilt_deliver_now`, if Quilt is configured. Never fails the caller: the periodic run is
    the safety net."""
    if not get_settings().quilt_url:
        return
    try:
        quilt_deliver_now.defer()
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer quilt_deliver_now; the periodic run sends the events", exc_info=True)


# --------------------------------------------------------------------------------------------------
# Stash: ask the Patchwork archive to keep a copy of each submitted URL (`stash_archives` rows the services
# wrote). A periodic run every minute, plus a kick deferred right after a web action commits. See
# `krater.stash.sender` and docs/stash-integration.md.
# --------------------------------------------------------------------------------------------------

#: Only one kick waits in the queue at a time; more kicks while one waits add nothing.
STASH_KICK_LOCK = "stash_archive_now"
#: Only one run at a time, periodic or kicked: Stash's events kick too, and a slow Stash would otherwise hold both of
#: the worker's slots, and with them the compute scheduler.
STASH_RUN_LOCK = "stash_archive"


#: Why an archive run stopped (`DeliveryResult.stopped`), for the admin alert. A rate limit is not a fault.
_STASH_STOPPED = {
    "no_token": "Weave gave Krater no `stash` token: check that Krater's app in Weave allows the `stash` scope.",
}
_STASH_STOPPED_HTTP = "Stash answered {}: check KRATER_STASH_URL and the `stash` scope on Krater's app in Weave."


def _stash_archive() -> None:
    session = get_sessionmaker()()
    try:
        result = stash_sender.run(session, get_weave_client(), get_settings())
        if result is not None and result.stopped and result.stopped != "rate_limited":
            # Nothing gets through until someone fixes the setup, so count it towards the alert like a crash.
            _report_failure("stash", _STASH_STOPPED.get(result.stopped, _STASH_STOPPED_HTTP).format(result.stopped))
        elif result is not None and result.follows_stopped and result.follows_stopped not in ("unavailable", "down"):
            # The archives went on, but the follows wait on the setup.
            _report_failure("stash", _STASH_STOPPED_HTTP.format(result.follows_stopped))
        if result is not None and (
            result.archived
            or result.retried
            or result.failed
            or result.refreshed
            or result.follows_sent
            or result.follows_retried
            or result.follows_refreshed
        ):
            logger.info(
                "krater stash_archive: archived %d, retry %d, failed %d, refreshed %d; "
                "follows sent %d, retry %d, refreshed %d",
                result.archived,
                result.retried,
                result.failed,
                result.refreshed,
                result.follows_sent,
                result.follows_retried,
                result.follows_refreshed,
            )
    except Exception as exc:
        logger.exception("krater.stash_archive failed")
        session.rollback()
        _report_failure("stash", _failure(exc))
    finally:
        session.close()


@app.periodic(cron="* * * * *")
@app.task(name="stash_archive", lock=STASH_RUN_LOCK, queueing_lock=STASH_RUN_LOCK)
def stash_archive(timestamp: int) -> None:
    """Ask Stash to archive the pending submission URLs, and refresh the unfinished archives. A no-op while
    `KRATER_STASH_URL` is blank."""
    del timestamp
    _stash_archive()


@app.task(name="stash_archive_now", lock=STASH_RUN_LOCK, queueing_lock=STASH_KICK_LOCK)
def stash_archive_now() -> None:
    """The same as `stash_archive`, deferred after a web action commits, or an event from Stash comes."""
    _stash_archive()


@app.task(name="live_quote")
def live_quote(key: str) -> None:
    """Search Vast once for a job shape a member asked to estimate (`krater.services.live_prices`). Fails soft: the
    page then says the check didn't happen."""
    client = _price_client(get_settings())
    if client is None:
        return
    session = get_sessionmaker()()
    try:
        live_prices.check(session, client, key, now=datetime.now(UTC))
        compute_search_quota.record(session, client.search_quota, now=datetime.now(UTC))
        session.commit()
    except Exception:
        logger.exception("krater.live_quote failed")
        session.rollback()
    finally:
        session.close()


def kick_live_quote(key: str) -> None:
    """Defer `live_quote` for `key`, once: a second request while one waits is the same check. Never fails the
    caller: the page then shows the hourly prices only."""
    try:
        live_quote.configure(queueing_lock=f"live_quote:{key[:32]}").defer(key=key)
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer live_quote", exc_info=True)


LIVE_TABLE_LOCK = "live_table"


@app.task(name="live_table", queueing_lock=LIVE_TABLE_LOCK)
def live_table() -> None:
    """Refresh the job form's "Cheapest now" column (`krater.services.live_prices.check_table`), committing each row
    as it's searched so the page fills in. Fails soft: the page then shows the hourly prices only."""
    client = _price_client(get_settings())
    if client is None:
        return
    session = get_sessionmaker()()
    try:
        live_prices.check_table(
            session,
            client,
            disk_gb=get_settings().price_history_disk_gb,
            clock=lambda: datetime.now(UTC),
            on_row=session.commit,
        )
        compute_search_quota.record(session, client.search_quota, now=datetime.now(UTC))
        session.commit()
    except Exception:
        logger.exception("krater.live_table failed")
        session.rollback()
    finally:
        session.close()


def kick_live_table() -> None:
    """Defer `live_table`, once. Never fails the caller."""
    try:
        live_table.defer()
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer live_table", exc_info=True)


def kick_stash_archiving() -> None:
    """Defer `stash_archive_now`, if Stash is configured. Never fails the caller: the periodic run is the
    safety net."""
    if not get_settings().stash_url:
        return
    try:
        stash_archive_now.defer()
    except procrastinate.exceptions.AlreadyEnqueued:
        pass
    except Exception:
        logger.warning("krater: could not defer stash_archive_now; the periodic run archives the links", exc_info=True)
