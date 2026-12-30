"""The Krater Compute scheduler: one pass a minute, from the worker. It is the only code that rents or destroys.

Each pass, in order:

1. **List** every instance on the Vast account once.
2. **Settle lost creates.** A create whose response was lost (a timeout) may still have rented a machine. Its
   instance row was committed *before* the call, with a unique label, so the listing finds it by label. Not found
   after `CREATE_SETTLE`, it's marked failed and the job goes back to the queue.
3. **Sweep.** Any instance carrying Krater's label prefix that Krater has no live row for is destroyed. That covers
   a create that appeared too late, a destroy that didn't take, and a member restarting their own machine with the
   container's key.
4. **Watch** each live instance: pulling -> running, running -> paused (outbid), and the pause policy (wait the
   grace, raise the bid in steps up to the job's max, then move the job to another machine). It enforces the
   max runtime and destroys the instances of finished jobs.
While compute is halted (an admin's stop switch, or an organization spending cap: `krater.services.compute_halt`),
step 4 stops every machine instead (a batch job's is destroyed and the job requeued; a running box saves /workspace
and stops) and step 5 starts and searches for nothing.

5. **Start** queued jobs, oldest first: search offers for the job's shape, choose the cheapest at or under its
   target (or its max, after `max_wait_minutes`, as the member chose), hold its budget under the project's row
   lock, then rent. Searches are paced (`krater.compute.search_pacing`): Vast's daily quota of search rows is small,
   and a job that keeps finding nothing is searched for less and less often. A job whose team Weave hasn't cleared
   (`krater.services.clearance`: ID verification, with a guardian on the call for a member under 18) waits in the
   queue without searching. A machine that is already running isn't stopped for that, and a self-stopped one is
   started again: both were rented while the team was cleared.

Every destroy is confirmed with `show_instance(...) is None`; until then the row keeps `destroy_requested_at` and
the next pass tries again. The pass commits as it goes (a rental's row must be durable before Vast is called), so
call it with a session of its own. The worker runs it under a procrastinate lock, so passes never overlap.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import ROUND_FLOOR, Decimal

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import net_errors, providers
from krater.compute import (
    cluster_plan,
    cluster_schedule,
    clusters,
    image_copy,
    image_import,
    image_scan,
    image_signing,
    interruptions,
    launch,
    limits,
    market,
    model_fetch,
    moves,
    offers,
    preparing,
    pull_login,
    runner_api,
    search_quota,
    sif,
    sif_upload,
    spend,
    ssh_reach,
)
from krater.compute.search_pacing import SearchPacer
from krater.compute.spend import MICROUSD_PER_CENT
from krater.compute.storage_wait import within
from krater.config import Settings
from krater.models import (
    ComputeCluster,
    ComputeClusterState,
    ComputeEscalation,
    ComputeEvent,
    ComputeInstance,
    ComputeInstanceState,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    ComputeOutbid,
    DefinitionBuild,
    ImageCopy,
    PartnerMachine,
    Project,
)
from krater.models.compute_job import ACTIVE_JOB_STATES, FINISHED_JOB_STATES, cores_text
from krater.models.image_import import IMPORT_FAILED, ImageImport
from krater.models.stored_model import MODEL_FAILED, MODEL_PENDING, MODEL_REMOVED, StoredModel
from krater.providers import (
    ComputeProvider,
    Phase,
    ProviderError,
    ProviderRequestFailedError,
    ProviderSearchQuotaError,
    ProviderUnavailableError,
    pricing,
)
from krater.providers.labels import owns
from krater.providers.money import microusd_to_usd, usd_to_microusd
from krater.providers.types import NOT_TAKEN_UP, Instance, Offer, OfferQuery, RentalType
from krater.registry import ImageUnavailable, Registry, RegistryError, parse_reference
from krater.services import (
    audit,
    boxes,
    budget,
    budget_alerts,
    clearance,
    compute_halt,
    compute_jobs,
    compute_settings,
    compute_watch,
    funding_holds,
    image_checks,
    job_costs,
    job_models,
    network_watch,
    provider_settings,
    queue_priority,
    saved_files,
    smoke,
    workspaces,
)
from krater.services.compute_settings import ComputePolicy
from krater.services.launch_rules import LAUNCHABLE_STATUSES, hourly_cap_cents
from krater.storage import ObjectStore, StorageError
from krater.weave import WeaveClient, WeaveUnavailableError

logger = logging.getLogger(__name__)

#: How long a create with no Vast id may stay unresolved before Krater decides it never happened.
CREATE_SETTLE = timedelta(minutes=5)
#: The same after an answer that said no, though a machine may exist (Vast's `success: false`). Each pass in between
#: looked for it, and one that turns up later is swept.
REFUSED_SETTLE = timedelta(minutes=2)
#: Offers a pass tries for one job when the provider says each is gone. On staging (2026-12-22) Vast turned down 3 of 10
#: rentals this way, and each cost the job a wait of minutes with other good offers already in hand.
RENT_TRIES = 4
#: How long a machine may take from create to running (the image pull bills disk) before Krater gives up on it.
PROVISION_TIMEOUT = timedelta(minutes=30)
#: A machine the provider doesn't show must stay missing this long before Krater believes it's gone and starts its job
#: elsewhere: one wrong answer (an empty list during an outage) must not throw a running job's machine away.
MISSING_GRACE = timedelta(minutes=2)
#: While its runner still reports, a missing machine is kept for up to this long: the provider is wrong, not the runner.
MISSING_MAX = timedelta(minutes=15)
#: With the machine list unavailable, a pass stops asking for machines one by one after this many unanswered calls.
UNANSWERED_MAX = 3
#: How often a destroy that isn't confirmed is written to the job's history again (it's tried on every pass).
DESTROY_REMINDER = timedelta(hours=1)
#: A machine whose container never ran, and that its provider has stopped or interrupted, gets this long to come back
#: before Krater tries another machine. On staging (2026-10-15) a V100 host couldn't give the container its GPU (a CDI
#: error): Vast stopped it at once, and Krater waited out PROVISION_TIMEOUT, then failed the job and blamed the image.
HOST_START_GRACE = timedelta(minutes=5)
#: The least a job waits for a registry that doesn't answer, when Krater needs the image's digest before it can rent.
DIGEST_WAIT_MINUTES = 60
DIGEST_LOOKUPS = 10
COPY_REFUSED_WAIT = (
    "The machine couldn't get the image from Krater. The image itself is fine. Waiting for another machine."
)
#: The longest a pass waits to hear whether an image is still stored.
STORED_CHECK_SECONDS = 5.0
#: `destroy_reason` of such a machine. The job doesn't go back to it.
HOST_FAILED = "container never started"
#: Machines a job may lose this way before it fails: by then the fault is more likely the job's own.
MAX_HOST_FAILURES = 3
#: `destroy_reason` of a machine whose Docker daemon was refused the job's image by its registry. In production
#: (2026-11-12) a box's image was the guide's example `ghcr.io/you/train:v1` with a full stop after it: Vast said
#: `Error response from daemon: Head "https://ghcr.io/v2/you/train/manifests/v1.": denied` within a minute, but Krater
#: read only the stopped status, waited out HOST_START_GRACE and rented three A100s, one after another, before failing
#: the box. Images are pulled anonymously (docs/guides/compute-jobs.md), so the registry's answer is the same on every
#: machine: the job fails at once, and the machine isn't counted against its host.
IMAGE_PULL_FAILED = "image couldn't be pulled"
#: `destroy_reason` of a machine that refused the job's SIF, whose signature or checksum is wrong
#: (`Instance.unverified`). The file in Krater's storage is not the one that Krater stored, and every machine would get
#: the same one: the job fails at once, and an admin is told.
IMAGE_UNVERIFIED = "image failed verification"
#: An import that needs another build so soon after the last one is in a loop, and its tries count on.
REBUILD_LOOP = timedelta(hours=1)
#: What Docker says when a registry refuses an image, rather than failing to reach it: the image or tag doesn't exist,
#: is private, or isn't a valid name. Once an earlier machine of the job ran the image, a refusal is taken for a
#: registry's passing fault (a token service failing for a moment answers `unauthorized`), and the machine goes the
#: way of HOST_START_GRACE instead. Matched lowercase in a status message that starts with Docker's
#: `Error response from daemon`. A host's own faults (a missing GPU runtime: `executable file not found`) and passing
#: ones (`toomanyrequests`, timeouts, DNS) aren't here, so they still go to another machine.
PULL_REFUSALS = (
    "manifest unknown",
    "pull access denied",
    "repository does not exist",
    "name unknown",
    "invalid reference format",
    '": denied',
    '": unauthorized',
    "denied: requested access",
)


def pull_refused(status_msg: str | None) -> bool:
    """Whether a provider's status message says the image's registry refused it (PULL_REFUSALS)."""
    message = (status_msg or "").lower()
    return "error response from daemon" in message and any(marker in message for marker in PULL_REFUSALS)


#: `destroy_reason` of a machine whose container ran but whose runner didn't report within the runner start deadline.
#: On staging (2026-11-12) a host's first download of the runner was cut short and the next hung for ten minutes: the
#: machine's fault, not the job's. So the job is tried on another machine, and this counts towards MAX_HOST_FAILURES
#: with HOST_FAILED. It isn't kept from other jobs (BAD_HOST_WINDOW): an image without a POSIX shell, or without curl,
#: wget and Python, fails this way on every machine, and says nothing about the host.
RUNNER_NOT_STARTED = "runner never started"
#: `destroy_reason` of a machine the provider created but never started: Vast answered the rental with `success: false`
#: and an instance id, and left the instance stopped. On staging (2026-11-12) the first seven came from three offers,
#: again and again, while other bids at the same price ran; later ones came from new offers, bid at the job's limit. The
#: cause is unknown (the host, or a bid Vast won't start), but it isn't the image. It's dropped at once, and doesn't
#: count towards MAX_HOST_FAILURES. Kept from every job for BAD_HOST_WINDOW, which may keep a job with a higher limit
#: off a machine it could have had: cautious, and there are other machines.
NOT_STARTED = "never started by the provider"
#: How long a machine that failed one job is kept from every job (a host_failed one is kept from its own job for good).
BAD_HOST_WINDOW = timedelta(hours=6)
#: `destroy_reason` of a rental the provider refused because the machine couldn't start it at once (Vast's 410
#: `no_such_ask`, which a bid sent with `cancel_unavail` gets instead of a stopped instance). Nothing was made. The same
#: answer comes when someone else rented the offer first, so the machine is kept from every job for less time.
UNAVAILABLE = "the provider couldn't start it"
UNAVAILABLE_WINDOW = timedelta(hours=1)
#: A box is idle while its GPU use stays under this (percent), and its CPU use, when reported, under that.
IDLE_GPU_PERCENT = 5
IDLE_CPU_PERCENT = 10
#: Idle is judged from the runner's last heartbeat only while it's this fresh. An older one is a silent runner (or
#: Krater's network down): what it last said about the GPU is no longer true, and the heartbeat timeout, which
#: knows about the network, decides about the silence.
IDLE_BEAT_STALE = timedelta(minutes=5)
#: How long the warning about a cluster's idle GPUs waits for its other machines that became idle a little later.
IDLE_TOGETHER = timedelta(minutes=5)
#: A live instance Krater hasn't looked at for this long (Krater itself was down) restarts its runner deadlines.
WATCH_GAP = timedelta(minutes=5)
#: While a network hold lasts, its event is written again this often (`Scheduler._hold_for_network`).
NETWORK_HOLD_REMINDER = timedelta(hours=1)
#: `destroy_reason` of a box the member asked to start again elsewhere.
MOVED_BY_MEMBER = "moved by member"
#: `destroy_reason` of a machine Krater destroyed because compute was halted. Its job goes back in the queue.
HALTED = interruptions.STOPPED_ALL
#: `destroy_reason` of a machine the provider ended for good (`Phase.GONE`). Its job goes back in the queue.
ENDED_BY_PROVIDER = interruptions.TAKEN_BACK
#: How long before a provider takes a machine back (`Instance.ends_at`) a job saves and moves, at most.
ENDING_LEAD_MAX = timedelta(minutes=30)
#: `destroy_reason` of a machine whose price rose over its job's max (`Instance.current_hourly`). Its job goes back in
#: the queue.
PRICE_OVER_MAX = "price over the job's max"
#: `destroy_reason` of a machine that was still downloading the job's image at `ProviderInfo.fetch_limit`. Its job goes
#: back in the queue, for another machine if there is one, and fails at MAX_SLOW_FETCHES.
FETCH_TOO_SLOW = "image download too slow"
MAX_SLOW_FETCHES = 2
#: Where machines download the job's image themselves (`Scheduler.downloads`): the attempts in a row that may end after
#: the machine took the job up but before the runner started. Then the job fails: its image may be damaged, or take
#: longer to download than the machines are free, and each attempt downloads it again.
MAX_UNSTARTED_ENDS = 4
#: The `destroy_reason`s that count towards it (not the ones that Krater or the member chose).
_UNSTARTED_REASONS = (ENDED_BY_PROVIDER, FETCH_TOO_SLOW, HOST_FAILED, RUNNER_NOT_STARTED)
#: `destroy_reason` of a machine whose job made room for a cluster (`krater.compute.cluster_schedule`). It isn't a
#: failure of the job's, which keeps its place in the queue.
MADE_ROOM = "made room for a cluster"
#: `destroy_reason` of a machine that an admin released to another Krater (`Instance.leave`): not the job's failure.
NEEDED_ELSEWHERE = "needed elsewhere"
MODEL_LATE = "The rest of its model took too long to come from Hugging Face"
#: A machine that got no whole model in this time leaves (`model_fetch.START_AHEAD` is how long it should take).
MODEL_WAIT = timedelta(minutes=30)
#: The reasons whose job goes back in the queue once the machine is confirmed gone.
_REQUEUE_REASONS = (
    MOVED_BY_MEMBER,
    HALTED,
    ENDED_BY_PROVIDER,
    PRICE_OVER_MAX,
    FETCH_TOO_SLOW,
    UNAVAILABLE,
    MADE_ROOM,
    NEEDED_ELSEWHERE,
    moves.MOVED,
    clusters.MACHINE_LOST,
    clusters.SITE_QUIET,
)
#: A batch job that ended longer ago than this when the scheduler first sees it gets no channel notice (a worker
#: that was down for a day shouldn't post a backlog).
END_NOTICE_WINDOW = timedelta(hours=1)
#: Rows a scheduler search asks for, cheapest first: plenty to choose from, and each row counts against Vast's daily
#: search quota.
SEARCH_LIMIT = 64


def not_cleared_since(provider: providers.ProviderInfo, failed_at) -> sa.ColumnElement[bool]:
    """Whether no admin has let jobs use the rental's machine again since `failed_at`. Only partner compute has machines
    that an admin can clear (`krater.services.partner_usage.clear`)."""
    if provider.name != "partner":
        return sa.true()
    cleared = sa.select(PartnerMachine.id).where(
        PartnerMachine.site_code + "/" + PartnerMachine.machine_key == ComputeInstance.provider_machine_id,
        PartnerMachine.cluster_cleared_at >= failed_at,
    )
    return ~cleared.correlate(ComputeInstance).exists()


def bad_machines(session: Session, provider: providers.ProviderInfo, *, now: datetime) -> dict[str, datetime]:
    """The machines of `provider` that get no job now because one failed on them (`Scheduler._bad_machines`), and until
    when."""
    rules = [(ComputeInstance.created_at, [UNAVAILABLE], UNAVAILABLE_WINDOW)]
    if provider.machine_is_host:
        rules.append((ComputeInstance.destroy_requested_at, [HOST_FAILED, NOT_STARTED], BAD_HOST_WINDOW))
    found: dict[str, datetime] = {}
    for at, reasons, window in rules:
        stmt = (
            sa.select(ComputeInstance.provider_machine_id, sa.func.max(at))
            .where(
                ComputeInstance.provider == provider.name,
                ComputeInstance.provider_machine_id.is_not(None),
                ComputeInstance.destroy_reason.in_(reasons),
                at >= now - window,
                not_cleared_since(provider, at),
            )
            .group_by(ComputeInstance.provider_machine_id)
        )
        for machine, last in session.execute(stmt):
            found[machine] = max(found.get(machine, last + window), last + window)
    return found


@dataclass
class PassResult:
    rented: list[str] = field(default_factory=list)  # labels
    destroyed: list[str] = field(default_factory=list)  # provider instance ids
    swept: list[str] = field(default_factory=list)  # provider instance ids destroyed without a Krater record
    errors: int = 0
    #: What failed and why, one line per error (`Scheduler._note_error`), for the admin alert: "1 provider error"
    #: alone sent admins to a log they may not be able to read.
    problems: list[str] = field(default_factory=list)

    def add(self, other: PassResult) -> None:
        self.rented += other.rented
        self.destroyed += other.destroyed
        self.swept += other.swept
        self.errors += other.errors
        self.problems += other.problems


def _event(session: Session, job: ComputeJob, kind: str, message: str, *, now: datetime, instance=None, **payload):
    session.add(
        ComputeEvent(
            job_id=job.id,
            instance_id=instance.id if instance is not None else None,
            kind=kind,
            message=message,
            payload=payload,
            at=now,
        )
    )


def _pause_detail(seen: Instance, row: ComputeInstance) -> dict:
    """What the provider said about a machine that stopped without Krater stopping it, kept on the "paused" event.

    Vast reports an outbid machine, one its host stopped and one stopped by hand on Vast's site the same way, so
    Krater calls every interruptible pause "outbid" (`docs/compute/vast-api.md`). These fields are the evidence for
    telling them apart later: if the machine's going price (Vast's lowest winning bid, `min_bid`) is still at or under
    Krater's own bid, nobody outbid it, and `status_msg` may say what did happen. Recorded only; nothing decides on
    them yet.
    """
    min_bid = usd_to_microusd(seen.going_price) if seen.going_price is not None else None
    our_bid = row.gpu_microusd if row.interruptible else None
    return {
        **seen.status_detail(),
        "min_bid_microusd": min_bid,
        "our_bid_microusd": our_bid,
        # True: the going price is above what Krater bid (outbid); False: it isn't (something else stopped it).
        "min_bid_above_ours": (min_bid > our_bid) if min_bid is not None and our_bid is not None else None,
    }


def _stopped(row: ComputeInstance) -> dict:
    """What the "Box stopped" notice tells its owner: what the box costs while stopped (its disk) and from when."""
    return {"disk_microusd": row.disk_microusd, "stopped_at": row.stopped_at.isoformat() if row.stopped_at else None}


def _cents(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _several_models(job: ComputeJob) -> bool:
    """Whether offers rank by performance per dollar (several GPU models) rather than by cost. A CPU-only job has no
    GPU score to rank by, so it takes the cheapest."""
    return job.num_gpus > 0 and len(job.gpu_names) != 1


def _machine_words(job: ComputeJob, offer: Offer) -> str:
    """Says "2 × RTX 4090", or "8 cores" for a CPU-only job (the offer's own count when it says, else the job's)."""
    if job.cpu_only:
        return cores_text(offer.cpu_cores or job.cpu_cores or 0)
    return f"{job.num_gpus} × {offer.gpu_name}"


def _dollars(microusd: int) -> str:
    return f"${microusd_to_usd(microusd).quantize(Decimal('0.0001'))}/h"


def _transfer(job: ComputeJob, image_bytes: int | None = None) -> offers.Transfer:
    """The data the member expects `job` to move and its image's size, spread over its max runtime, for ranking
    hosts and holding budget."""
    return offers.Transfer(
        in_gb=job.data_in_gb or 0,
        out_gb=job.data_out_gb or 0,
        runtime_hours=Decimal(smoke.runtime_cap_minutes(job)) / 60,
        image_bytes=image_bytes or 0,
        inputs_bytes=job.inputs_bytes or 0,
    )


#: A credit reading older than this doesn't hold anything back.
CREDIT_FRESH = timedelta(hours=2)


def _cost_parts(job: ComputeJob) -> dict[str, int] | None:
    """GPU, disk and data in cents for the job-ended notice, Vast's figures where it has them; `None` when the split
    isn't known (machines rented before it was kept)."""
    costs = job_costs.breakdown(job)
    if not costs.split_known:
        return None
    return costs.notice_cents(job.spend_cents or 0)


def _mbps(value: float | None) -> int | None:
    return int(value) if value and value > 0 else None


def _span(minutes: int) -> str:
    """`minutes` as members read it: "30 minutes", "1.5 hours", "3 hours"."""
    if minutes < 90:
        return f"{minutes} minutes"
    return f"{minutes / 60:g} hours"


def _site(machine_id: str | None) -> str:
    """The site of a machine id `<site>/<machine>` (partner compute); any other id is its own site."""
    return (machine_id or "").partition("/")[0]


def _requeue(session: Session, job: ComputeJob, reason: str, *, now: datetime) -> None:
    job.state = ComputeJobState.QUEUED
    job.state_reason = reason
    job.queued_at = now
    job.wait_started_at = now
    job.hold_cents = 0


def _requeue_in_place(session: Session, job: ComputeJob, reason: str, *, now: datetime) -> None:
    """`_requeue`, for what is neither the job's fault nor its machine's: it keeps its place in the queue."""
    queued_at, wait_started_at = job.queued_at, job.wait_started_at
    _requeue(session, job, reason, now=now)
    job.queued_at, job.wait_started_at = queued_at, wait_started_at


def _quota_reason(reset_at: datetime, provider: str) -> str:
    return (
        f"Waiting: {provider}'s daily search quota is used up until {reset_at:%H:%M} UTC. Krater searches again then."
    )


def _finish(job: ComputeJob, state: ComputeJobState, reason: str, *, now: datetime) -> None:
    if state is ComputeJobState.FAILED:
        job.saved_files = saved_files.of_unreported_end(job)
    job.state = state
    job.state_reason = reason
    job.ended_at = now
    job.hold_cents = 0


class Scheduler:
    def __init__(
        self,
        session: Session,
        client: ComputeProvider,
        settings: Settings,
        *,
        now: datetime,
        runner_sha256: str | None,
        weave_client: WeaveClient,
        pacer: SearchPacer | None = None,
        registry: Registry | None = None,
        network: network_watch.NetworkCheck | None = None,
        ssh_check: ssh_reach.SshCheck | None = None,
        image_store: ObjectStore | None = None,
        provider: providers.ProviderInfo | None = None,
        only_clusters: bool = False,
    ) -> None:
        self.session = session
        # A pass between the regular ones, while a cluster waits for a machine: it looks at nothing else.
        self.only_clusters = only_clusters
        # The machines held for a cluster this pass, and when it can start at the latest (`cluster_schedule`).
        self.held_machines: dict[str, datetime | None] = {}
        # A job of this pass waits for nothing but a machine, and the GPUs it gets on one that is lent now.
        self.lacks_machines = False
        self.promised: dict[str, int] = {}
        # The machines held for a job that moves, and which job (`moves`). No other job gets one, however short.
        self.moving_to: dict[str, uuid.UUID] = {}
        self.attempt: moves.Attempt | None = None
        # The offers rented in this pass, which the searches it keeps still show.
        self.taken: set[str] = set()
        # Asked whether a box's direct SSH port takes connections (`_record_ssh`). Without one (tests, one-off
        # passes), the direct port is trusted, as Vast lists it.
        self.ssh_check = ssh_check
        # Asked before acting on a silent runner (`_hold_for_network`). Without one (tests, one-off passes), the
        # network counts as up.
        self.network = network
        self._network_problem: str | None | bool = False  # False: not asked yet this pass
        # Asked for each image's digest when renting (`_image_for`); None asks nothing and launches by tag.
        self.registry = registry
        self._digests: dict[str, str | None] = {}
        #: Why, for the ones of those whose registry refused for good.
        self._unavailable: dict[str, str] = {}
        # Asked whether a ready image is still stored, before a machine is rented for it (`_check_stored`). None: not
        # asked.
        self.image_store = image_store
        self._stored: set[uuid.UUID] = set()
        self.client = client
        self.weave_client = weave_client
        # Each project's clearance, asked of Weave once per pass: a reason string while it is held, else `None`.
        self._held: dict = {}
        self.settings = settings
        provider = provider or providers.active(settings)
        if provider is None:
            raise ValueError("Krater Compute is off: no provider to schedule on")
        self.provider = provider
        # The other providers' passes this run (`run_all`), for destroying their machines at a budget stop.
        self.peers: dict[str, Scheduler] = {}
        # What an admin set for this provider (`krater.services.provider_settings`): its price multiplier and its own
        # transfer cap, read once a pass.
        self.provider_settings = provider_settings.get(session, provider.name)
        self.now = now
        # `None` when the runner binary isn't there to serve: nothing new is rented (it couldn't start).
        self.runner_sha256 = runner_sha256
        self.runner_url = settings.compute_runner_url or settings.base_url
        self.prefix = settings.compute_label_prefix
        self.result = PassResult()
        self._policies: dict = {}
        self._ssh_keys_on_account: bool | None = None
        # Without the worker's pacer (tests, one-off passes), every queued job is searched for.
        self.pacer = pacer if pacer is not None else SearchPacer()
        self._searched: set[str] = set()
        self._rented_from: set[str] = set()
        # One search per query per pass, shared by held jobs looking for a way out and queued jobs starting.
        self._searches: dict[str, list[Offer]] = {}
        # Why compute is halted this pass (`krater.services.compute_halt`), as members read it; `None` while it runs.
        self.halt: str | None = None
        # Whether that halt lets running machines save first (every halt but an emergency stop).
        self.save_first = True
        self._org: compute_settings.OrgLimits | None = None
        # Whether the provider listed its machines this pass: nothing new is rented without that (`start_step`).
        self.listed = True
        # Whether the provider account is out of credit, once asked this pass (`_credit_out`).
        self._credit_out_now: bool | None = None

    # -- Entry point -----------------------------------------------------------------------------------

    def run(self) -> PassResult:
        """One pass for this provider alone: the shared steps, then its own (`run_all` runs several)."""
        self.begin()
        self.read_halt()
        compute_halt.record(self.session, compute_halt.halt_reason(self.session, self.now), now=self.now)
        self.session.commit()
        self.watch_step()
        self.shared_after()
        self.start_step()
        return self.result

    def begin(self) -> None:
        """The steps every provider shares, once a run: spend first, at the states instances were in since the last
        pass, then stop anything over budget."""
        changed = spend.accrue(self.session, now=self.now)
        spend.record_snapshots(self.session, changed, now=self.now)
        self.session.commit()
        self._enforce_budgets()
        self._give_boxes_workspaces()

    def read_halt(self) -> None:
        """Why this provider is halted this pass: the global stop switch and caps, or its own stop switch."""
        self.halt = compute_halt.halt_reason(self.session, self.now, provider=self.provider)
        self.save_first = compute_halt.saves_first(self.session, provider=self.provider.name)
        if self.halt is not None:
            self._take_back_destroy_warnings()

    def _take_back_destroy_warnings(self) -> None:
        """No box can be resumed during a halt, so a stopped box that was warned gets a new warning, and its full hour,
        after it. Here and not in the watch: a halt can come from the provider not answering."""
        stmt = sa.select(ComputeInstance).where(
            ComputeInstance.state == ComputeInstanceState.STOPPED,
            ComputeInstance.destroy_requested_at.is_(None),
            self._ours(),
        )
        for row in self.session.scalars(stmt).all():
            if row.stopped_at is not None and boxes.destroy_warned_at(self.session, row) is not None:
                self._take_back_destroy_warning(row, "compute is stopped")

    def _take_back_destroy_warning(self, row: ComputeInstance, why: str) -> None:
        _event(
            self.session,
            row.job,
            boxes.DESTROY_NOT_SOON,
            f"Not destroyed yet: {why}. Krater warns again an hour before it destroys this box.",
            now=self.now,
            instance=row,
        )
        self.session.flush()

    def watch_step(self) -> None:
        """This provider's machines: settle lost creates, sweep what Krater doesn't know, watch the rest. Without the
        list, each machine is asked for by its id: runtime, spend and budget stops can't wait for the list to work."""
        try:
            # The provider filters by prefix only; `owns` leaves out another Krater's machines whose longer prefix
            # starts with this one, which the sweep would destroy otherwise.
            listed = self.client.list_instances(label_prefix=self.prefix)
            listing = {i.id: i for i in listed if owns(i.label, self.prefix)}
        except ProviderError as exc:
            logger.exception("krater.compute: listing %s's machines failed", self.provider.name)
            self._note_error(f"{self.provider.title}: listing its machines", exc)
            self.listed = False
            self._watch({})
            return
        by_label = {i.label: i for i in listing.values() if i.label}
        self._settle_creates(by_label)
        self._sweep(listing)
        self._watch(listing)

    def shared_after(self) -> None:
        """Once a run, after every provider's watch: requeue orphaned jobs, settle clusters, post job endings."""
        self._requeue_orphans()
        self._settle_clusters()
        self._check_clusters_idle()
        self._notify_endings()

    def start_step(self) -> None:
        """Start this provider's queued jobs, unless it's halted or out of credit, and record its search quota."""
        starts = False
        moves.go_on(self)
        moves.find_machines(self, by_admin=True)
        if self.halt is not None:
            self._hold_queue(f"Waiting: {self.halt}.")
        elif self.runner_sha256 is None:
            logger.error(
                "krater.compute: no runner binary at %s; not renting anything", self.settings.compute_runner_binary_path
            )
        elif not self.listed:
            self._hold_queue(f"Waiting: {self.provider.title} isn't answering right now. Krater keeps trying.")
        elif self._credit_out():
            # The provider rents nothing on an empty account: wait without searching.
            self._hold_queue(
                f"Waiting: the {self.provider.title} account is out of credit. An admin needs to add credit."
            )
        else:
            self._start_queued()
            starts = True
        moves.find_machines(self, by_admin=False)
        if starts and not self.only_clusters:
            self._balance_loans()
        if not self.only_clusters:
            self._name_spares()
        search_quota.record(self.session, self.client.search_quota, now=self.now, provider=self.provider.name)
        self.session.commit()

    def _name_spares(self) -> None:
        """Which machines get a running cluster's image in advance. Only a help: when it fails, all else goes on."""
        try:
            cluster_schedule.name_spares(self)
            self.session.commit()
        except Exception as exc:
            self.session.rollback()
            logger.exception("krater.compute: naming the clusters' spare machines failed")
            self._note_error("naming the clusters' spare machines", exc)

    def _balance_loans(self) -> None:
        """Lend idle machines to staging, or take some back (docs/compute/partner.md "Shared with staging")."""
        if not self.provider.clusters:  # it knows its machines
            return
        own = self.provider_settings
        try:
            self.client.balance_loans(
                most=own.lend_most, keep=own.lend_keep, lend=not self.lacks_machines, held=set(self.moving_to)
            )
        except Exception as exc:
            self.session.rollback()
            logger.exception("krater.compute: lending machines failed")
            self._note_error("lending machines", exc)

    def _settle_clusters(self) -> None:
        for cluster_id in clusters.unsettled(self.session):
            try:
                self._give_back_late(cluster_id)
                clusters.settle(self.session, cluster_id, now=self.now)
                self.session.commit()
            except Exception as exc:
                self.session.rollback()
                logger.exception("krater.compute: settling cluster %s failed", cluster_id)
                self._note_error(f"settling cluster {cluster_id}", exc)

    def _give_boxes_workspaces(self) -> None:
        """A box queued by an older release (one rolled back to, say) has no workspace row: give it one at its own
        files, so its team sees it on the Files page and a later box can continue it."""
        stmt = sa.select(ComputeJob).where(ComputeJob.kind == ComputeJobKind.BOX, ComputeJob.workspace_id.is_(None))
        for job in list(self.session.scalars(stmt)):
            workspaces.start_new(self.session, job)
        self.session.commit()

    def _note_error(self, what: str, exc: BaseException) -> None:
        """Count a provider error the pass carried on past, and say what failed and why for the admin alert."""
        self.result.errors += 1
        self.result.problems.append(f"{what}: {net_errors.describe(exc, limit=400)}")

    def _ours(self) -> sa.ColumnElement[bool]:
        """Instances rented from this pass's provider: another provider's are its own scheduler's to watch."""
        return ComputeInstance.provider == self.provider.name

    def _policy(self, project: Project) -> ComputePolicy:
        if project.id not in self._policies:
            policy = compute_settings.effective_policy(self.session, project)
            own_cap = self.provider_settings.transfer_cap_microusd_per_gb
            if own_cap is not None:
                # The provider's own transfer price cap replaces the project's (an admin set it for that provider).
                policy = replace(policy, transfer_cap_microusd_per_gb=own_cap)
            self._policies[project.id] = policy
        return self._policies[project.id]

    # -- 1. Budgets ------------------------------------------------------------------------------------

    def _enforce_budgets(self) -> None:
        """Warn at the warn percentage; at the ceiling, projected one minute ahead, stop every machine the project has.
        Runs every pass, so a project that stays over budget can't start new work either (no budget to hold)."""
        # A withdrawn or completed project is left out: its unspent budget was reclaimed, so it would look over budget
        # and its jobs would fail as "reached its budget". The watch and start steps cancel them for the right reason.
        stmt = (
            sa.select(Project)
            .join(ComputeJob, ComputeJob.project_id == Project.id)
            .where(ComputeJob.state.in_(ACTIVE_JOB_STATES), Project.status.in_(LAUNCHABLE_STATUSES))
            .distinct()
        )
        for project in list(self.session.scalars(stmt)):
            ceiling = budget.ceiling_cents(self.session, project)
            spent = budget.latest_spend_cents(self.session, project)
            budget_alerts.warn_if_due(
                self.session,
                project,
                ceiling_cents=ceiling,
                spend_cents=spent,
                warn_percents=self.settings.budget_warn_percents,
            )
            projected = spent + spend.next_minute_cents(self.session, project)
            if budget_alerts.budget_percent(ceiling, projected) >= 100.0:
                self._stop_project(project, ceiling_cents=ceiling, spend_cents=spent)
            self.session.commit()

    def _stop_project(self, project: Project, *, ceiling_cents: int, spend_cents: int) -> None:
        stmt = sa.select(ComputeJob).where(ComputeJob.project_id == project.id, ComputeJob.state.in_(ACTIVE_JOB_STATES))
        free = providers.free()
        if free:
            # A provider that bills nothing spends none of the budget, so reaching it doesn't stop its jobs.
            stmt = stmt.where(ComputeJob.provider.not_in(free))
        jobs = self.session.scalars(stmt)
        stopped: list[int] = []
        for job in list(jobs):
            _finish(job, ComputeJobState.FAILED, "Stopped: the project reached its budget.", now=self.now)
            _event(self.session, job, "budget_stop", "Stopped: the project reached its budget.", now=self.now)
            for row in job.instances:
                if row.is_live and row.provider_instance_id is not None:
                    owner = self if row.provider == self.provider.name else self.peers.get(row.provider)
                    if owner is None:
                        continue  # its provider isn't running this pass: its watch destroys it for the finished job
                    try:
                        owner._destroy(row, "budget reached")
                    except ProviderError as exc:
                        # The job is finished, so the next pass's watch retries the destroy.
                        logger.exception("krater.compute: budget stop of instance %s failed", row.provider_instance_id)
                        self._note_error(f"stopping instance {row.provider_instance_id} at its budget", exc)
                    stopped.append(row.provider_instance_id)
        budget_alerts.record_teardown(
            self.session,
            project,
            ceiling_cents=ceiling_cents,
            spend_cents=spend_cents,
            details={"provider_instance_ids": stopped},
        )

    # -- 2. Lost creates -------------------------------------------------------------------------------

    def _settle_creates(self, by_label: dict[str, Instance]) -> None:
        stmt = sa.select(ComputeInstance).where(ComputeInstance.state == ComputeInstanceState.CREATING, self._ours())
        for row in self.session.scalars(stmt):
            found = by_label.get(row.label)
            job = row.job
            if found is not None and self.session.scalar(
                sa.select(ComputeInstance.id).where(ComputeInstance.provider_instance_id == found.id, self._ours())
            ):
                # Vast ids are never reused, so this is a stale label match (or a fake Vast restarted with its counter).
                # Recording it would break the unique id and with it every scheduler pass; the sweep handles the
                # instance itself.
                logger.error(
                    "krater.compute: instance %s for %s is already recorded for another attempt", found.id, row.label
                )
                found = None
            if found is not None:
                row.provider_instance_id = found.id
                job.made_room_at = None
                row.state = ComputeInstanceState.PROVISIONING
                row.provider_machine_id = found.machine_id
                _event(
                    self.session,
                    job,
                    "rented",
                    f"Found instance {found.id} after an unconfirmed create.",
                    now=self.now,
                    instance=row,
                    provider_instance_id=found.id,
                )
            elif self.now - row.created_at >= (REFUSED_SETTLE if self._create_was_refused(row) else CREATE_SETTLE):
                row.state = ComputeInstanceState.CREATE_FAILED
                _event(
                    self.session,
                    job,
                    "create_failed",
                    f"The machine never appeared on {self.provider.title}.",
                    now=self.now,
                    instance=row,
                )
                if self._still_active(job, ComputeJobState.STARTING):
                    _requeue(
                        self.session, job, "The last machine never started; waiting for another offer.", now=self.now
                    )
        self.session.commit()

    # -- 3. Sweep --------------------------------------------------------------------------------------

    def _sweep(self, listing: dict[int, Instance]) -> None:
        live = {
            label: known_id
            for label, known_id in self.session.execute(
                sa.select(ComputeInstance.label, ComputeInstance.provider_instance_id).where(
                    ComputeInstance.state.not_in([ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED])
                )
            )
        }
        for instance in listing.values():
            # A second machine under a live one's label is as unknown as any other: a provider that made two for one
            # create would bill for it until someone noticed. (No id yet: `_settle_creates` still has to match it.)
            if instance.label in live and live[instance.label] in (None, instance.id):
                continue
            logger.warning(
                "krater.compute: destroying instance %s (%s): Krater has no live record of it",
                instance.id,
                instance.label,
            )
            try:
                if self._destroy_and_confirm(instance.id):
                    self.result.swept.append(instance.id)
                    row = self.session.scalar(sa.select(ComputeInstance).where(ComputeInstance.label == instance.label))
                    if row is not None:
                        _event(
                            self.session,
                            row.job,
                            "swept",
                            f"Destroyed instance {instance.id}, which Krater no longer expected.",
                            now=self.now,
                            instance=row,
                            provider_instance_id=instance.id,
                        )
            except ProviderError as exc:
                logger.exception("krater.compute: sweeping instance %s failed", instance.id)
                self._note_error(f"destroying unknown instance {instance.id}", exc)
        self.session.commit()

    def _destroy_and_confirm(self, provider_instance_id: str) -> bool:
        """Destroy and check it's gone. `True` once Vast no longer shows it."""
        self.client.destroy_instance(provider_instance_id)
        return self.client.show_instance(provider_instance_id) is None

    # -- 4. Watch --------------------------------------------------------------------------------------

    def _watch(self, listing: dict[int, Instance]) -> None:
        stmt = sa.select(ComputeInstance).where(
            ComputeInstance.state.in_(
                [
                    ComputeInstanceState.PROVISIONING,
                    ComputeInstanceState.RUNNING,
                    ComputeInstanceState.PAUSED,
                    ComputeInstanceState.STOPPED,
                ]
            ),
            ComputeInstance.provider_instance_id.is_not(None),
            self._ours(),
        )
        if self.only_clusters:
            stmt = stmt.join(ComputeJob, ComputeJob.id == ComputeInstance.job_id).where(
                sa.or_(ComputeJob.cluster_id.is_not(None), ComputeInstance.make_room_at.is_not(None))
            )
        stmt = stmt.order_by(ComputeInstance.created_at, ComputeInstance.id)
        self.session.commit()  # so that a rollback below undoes one machine's watch and nothing before it
        unanswered = 0
        rows = [(row, row.provider_instance_id, row.job_id) for row in self.session.scalars(stmt)]
        if not self.listed and rows:
            # Start further on each minute, so that a few machines the provider can't answer for don't keep the others
            # from being watched pass after pass.
            first = int(self.now.timestamp()) // 60 * UNANSWERED_MAX % len(rows)
            rows = rows[first:] + rows[:first]
        for row, instance_id, job_id in rows:
            if not self.listed and unanswered >= UNANSWERED_MAX:
                logger.error("krater.compute: %s isn't answering; the other machines wait a pass", self.provider.name)
                return
            try:
                try:
                    self._watch_one(row, listing.get(instance_id))
                    unanswered = 0
                except ProviderError as exc:
                    unanswered = unanswered + 1 if isinstance(exc, ProviderUnavailableError) else 0
                    logger.exception("krater.compute: watching instance %s failed", instance_id)
                    self._note_error(f"watching instance {instance_id} (job {job_id})", exc)
                self.session.commit()
            except Exception as exc:
                # Something about this machine or its job. The others must still be watched: this pass is what ends
                # them at their runtime and spend caps.
                self.session.rollback()
                logger.exception("krater.compute: watching instance %s failed", instance_id)
                self._note_error(f"watching instance {instance_id} (job {job_id})", exc)

    def _destroy(self, row: ComputeInstance, reason: str) -> bool:
        if row.destroy_requested_at is None:
            row.destroy_requested_at = self.now
            row.destroy_reason = reason
        assert row.provider_instance_id is not None
        if self._destroy_and_confirm(row.provider_instance_id):
            row.state = ComputeInstanceState.DESTROYED
            row.destroyed_at = self.now
            self.result.destroyed.append(row.provider_instance_id)
            _event(
                self.session,
                row.job,
                "destroyed",
                f"Destroyed instance {row.provider_instance_id}: {reason}",
                now=self.now,
                instance=row,
                provider_instance_id=row.provider_instance_id,
                reason=reason,
            )
            return True
        said_at = self._last_event_at(row, "destroy_pending")
        if said_at is None or self.now - said_at >= DESTROY_REMINDER:
            _event(
                self.session,
                row.job,
                "destroy_pending",
                f"Instance {row.provider_instance_id} is still listed after destroy; Krater tries again every minute.",
                now=self.now,
                instance=row,
            )
        return False

    def _last_event_at(self, row: ComputeInstance, kind: str) -> datetime | None:
        return self.session.scalar(
            sa.select(sa.func.max(ComputeEvent.at)).where(ComputeEvent.instance_id == row.id, ComputeEvent.kind == kind)
        )

    @property
    def _missing_reason(self) -> str:
        return f"{self.provider.title} doesn't show this machine right now. Krater checks again before moving the job."

    def _missing(self, row: ComputeInstance, job: ComputeJob) -> bool:
        """The provider doesn't show a machine Krater hasn't destroyed. Whether to wait before believing it
        (`MISSING_GRACE`), rather than start the job again elsewhere."""
        since = self._last_event_at(row, "missing")
        if since is None or (row.last_seen_at is not None and row.last_seen_at > since):
            title = self.provider.title
            job.state_reason = job.state_reason or self._missing_reason
            _event(
                self.session,
                job,
                "missing",
                f"{title} doesn't show instance {row.provider_instance_id}; checking again before moving the job.",
                now=self.now,
                instance=row,
            )
            return True
        missing_for = self.now - since
        reporting = row.last_heartbeat_at is not None and self.now - row.last_heartbeat_at < MISSING_GRACE
        return missing_for < (MISSING_MAX if reporting else MISSING_GRACE)

    def _watch_one(self, row: ComputeInstance, seen: Instance | None) -> None:
        job = row.job
        # The pass listed its machines before it watched the others, which can take minutes: heartbeats and the job's
        # own end have come in since.
        self.session.flush()
        self.session.refresh(row)
        self.session.refresh(job)
        if seen is None:
            seen = self.client.show_instance(row.provider_instance_id)  # the list may lag; ask directly
        if seen is None and row.destroy_requested_at is None and self._still_active(job) and self._missing(row, job):
            return
        if seen is None:
            row.state = ComputeInstanceState.DESTROYED
            row.destroyed_at = self.now
            if row.destroy_requested_at is not None:
                # Destroyed on an earlier pass whose check that it was gone failed (a rate limit, staging 2026-10-11).
                _event(
                    self.session,
                    job,
                    "destroyed",
                    f"Instance {row.provider_instance_id} is gone: {row.destroy_reason or 'requested'}",
                    now=self.now,
                    instance=row,
                    provider_instance_id=row.provider_instance_id,
                )
                if job.state is ComputeJobState.PAUSED or row.destroy_reason in _REQUEUE_REASONS:
                    self._requeue_moved(job)
            elif self._still_active(job):
                _event(
                    self.session,
                    job,
                    "lost",
                    f"Instance {row.provider_instance_id} disappeared from {self.provider.title}.",
                    now=self.now,
                    instance=row,
                )
                _requeue(self.session, job, "The machine disappeared; waiting for another offer.", now=self.now)
            return

        previously_seen = row.last_seen_at
        if job.state_reason == self._missing_reason:
            job.state_reason = None  # back again
        if previously_seen is not None and self.now - previously_seen >= WATCH_GAP:
            # Krater was away (down, or its passes failing): the runner may have been reporting into the void, and its
            # heartbeats get through again within a minute. Don't fail it for Krater's own silence.
            row.watch_resumed_at = self.now
            logger.warning(
                "krater.compute: instance %s unwatched since %s; runner deadlines restart now",
                row.provider_instance_id,
                previously_seen.isoformat(),
            )
        row.last_seen_at = self.now
        row.last_provider_status = seen.status
        if self.downloads and seen.phase is Phase.PROVISIONING and row.runner_starts > 0:
            # The runner's own word wins over the machine's: a machine that says it's still starting must not hold off
            # the job's runtime and spend caps.
            seen = replace(seen, phase=Phase.RUNNING, fetching=False)
        self._record_ssh(row, seen)

        if row.destroy_requested_at is not None:
            moving = job.state is ComputeJobState.PAUSED or row.destroy_reason in _REQUEUE_REASONS
            if self._destroy(row, row.destroy_reason or "requested") and moving:
                self._requeue_moved(job)
            return
        if job.state in FINISHED_JOB_STATES:
            self._destroy(row, f"job {job.state.value}")
            return
        if job.project.status not in LAUNCHABLE_STATUSES:
            if self._ended_meanwhile(row, job):
                return
            # Withdrawn or completed: its remaining budget may already be reclaimed, so stop billing now.
            _finish(job, ComputeJobState.CANCELLED, f"The project is {job.project.status.value}.", now=self.now)
            _event(
                self.session,
                job,
                "cancelled",
                "Cancelled: the project can't launch any more.",
                now=self.now,
                instance=row,
            )
            self._destroy(row, f"project {job.project.status.value}")
            return

        if seen.phase is Phase.GONE:
            if seen.silent and clusters.heard(self.session, row, now=self.now):
                return  # it only can't reach Krater: the other machines of its cluster work with it
            self._gone(row, job, seen)
            return
        if seen.current_hourly is not None and self._price_moved(row, job, seen.current_hourly):
            return
        policy = self._policy(job.project)
        if job.kind is ComputeJobKind.BOX and job.end_requested_at is not None:
            self._end_box(row, job, policy)
            return
        if self.halt is not None:
            self._halt_one(row, job, policy)
            return
        if self._ending(row, job, seen, policy):
            return
        if self._model_never_came(row, job):
            return
        if row.make_room_at is not None:
            self._make_room(row, job, policy)
            return
        if job.kind is ComputeJobKind.JOB and row.stop_requested_at is not None and not moves.asked(row):
            row.stop_requested_at = None  # a halt ended while the job was saving: it carries on
        if row.state is ComputeInstanceState.STOPPED:
            self._watch_stopped(row, job, seen, policy, previously_seen=previously_seen)
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and seen.phase in (Phase.STOPPED, Phase.INTERRUPTED)
            and row.runner_starts == 0
            and self._create_was_refused(row)
        ):
            self._drop_unstarted(row, job, seen)
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and seen.phase is not Phase.RUNNING
            and row.runner_starts == 0
            and pull_refused(seen.status_msg)
            and row.pull_expires_at is None  # else Krater's own registry refused, which isn't the image's fault
            and not any(other.runner_starts for other in job.instances)
        ):
            self._fail_pull(row, job, seen)
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and seen.phase in (Phase.STOPPED, Phase.INTERRUPTED)
            and row.runner_starts == 0
            and self._credit_out(live=True)
        ):
            # Not the host's fault, and nothing on its disk yet: don't count it towards failing the job.
            self._drop_for_credit(row, job)
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and row.runner_starts == 0
            and self._copy_refused(row, seen)
            and self.now - row.created_at >= HOST_START_GRACE
        ):
            self._give_up_on_pull(row, job, seen)
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and seen.phase in (Phase.STOPPED, Phase.INTERRUPTED)
            and row.runner_starts == 0
            and self.now - row.created_at >= HOST_START_GRACE
        ):
            self._give_up_on_host(row, job, seen)
            return
        if row.state is ComputeInstanceState.PROVISIONING and seen.phase is not Phase.RUNNING and seen.fetching:
            if not self._still_active(job):
                self._destroy(row, f"job {job.state.value}")  # cancelled since this pass read it
            elif self.now - row.created_at >= self.provider.fetch_limit:
                self._fetch_too_slow(row, job)
            else:
                job.state_reason = "Downloading the image."
            return
        if (
            row.state is ComputeInstanceState.PROVISIONING
            and seen.phase is not Phase.RUNNING
            and self.now - row.created_at >= PROVISION_TIMEOUT
        ):
            if self._ended_meanwhile(row, job):
                return
            # Finished first: if Vast doesn't confirm the destroy, the next pass retries it for the finished job.
            _finish(
                job,
                ComputeJobState.FAILED,
                "The machine didn't start within 30 minutes. "
                + (
                    f"Its image is {job.image_bytes / 1e9:.1f} GB, which this host may have been too slow to download; "
                    "a smaller image starts faster."
                    if (job.image_bytes or 0) > image_checks.BIG_IMAGE_BYTES
                    else "Try again: the image itself was ready."
                    if row.pull_expires_at is not None
                    else "Check that the image exists and can be pulled."
                ),
                now=self.now,
            )
            self._destroy(row, "never started")
            return
        if seen.phase is Phase.RUNNING:
            if row.state is not ComputeInstanceState.RUNNING and self._ended_meanwhile(row, job):
                return
            if row.state is ComputeInstanceState.PROVISIONING:
                row.state = ComputeInstanceState.RUNNING
                row.running_since = self.now
                row.entered_running_at = self.now
                job.state = ComputeJobState.RUNNING
                job.state_reason = None
                job.started_at = job.started_at or self.now
                _event(self.session, job, "running", "The machine is running.", now=self.now, instance=row)
            elif row.state is ComputeInstanceState.PAUSED:
                row.state = ComputeInstanceState.RUNNING
                row.paused_since = None
                row.start_requested_at = None
                row.entered_running_at = self.now  # Vast restarted the container: the runner starts again
                job.state = ComputeJobState.RUNNING
                job.state_reason = None
                _event(self.session, job, "resumed", "The machine is running again.", now=self.now, instance=row)
            # Time actually running (paused and stopped time don't count), added up by the spend accrual.
            cap_minutes = smoke.runtime_cap_minutes(job)
            over_runtime = row.run_seconds >= cap_minutes * 60
            if over_runtime and job.kind is ComputeJobKind.BOX:
                # Never destroy a box's disk on its own: stop it, and the member can resume it for another run.
                if row.stop_requested_at is None:
                    self.request_stop(row, job, f"max runtime of {job.max_runtime_minutes} minutes reached")
                self._finish_stopping(row, job, policy)
                return
            over_spend = spend.over_cap(self.session, [job], job.max_spend_cents)
            if over_spend and job.kind is ComputeJobKind.BOX:
                if row.stop_requested_at is None:
                    self.request_stop(row, job, f"spend cap of {_cents(job.max_spend_cents)} reached")
                self._finish_stopping(row, job, policy)
                return
            if over_runtime and job.cluster is not None and limits.saves_at_limit(job):
                over_runtime = False  # its machines stop together, and save first (`clusters.settle`)
            if (over_spend or over_runtime) and self._ended_meanwhile(row, job):
                return
            if (
                (over_spend or over_runtime)
                and self._beat_is_fresh(row)
                and limits.may_still_save(self.session, row, now=self.now)
            ):
                # Its runner stops the command in time for the limit, and saving took longer than it thought.
                job.state_reason = "It reached its limit and is saving its files."
                return
            if over_spend:
                _finish(
                    job,
                    ComputeJobState.FAILED,
                    f"Stopped at its spend cap: it had cost {_cents(job.spend_cents or 0)} of its "
                    f"{_cents(job.max_spend_cents)}.",
                    now=self.now,
                )
                self._destroy(row, "spend cap reached")
                return
            if over_runtime:
                _finish(
                    job,
                    ComputeJobState.FAILED,
                    f"Stopped at its max runtime of {job.max_runtime_minutes} minutes."
                    if cap_minutes == job.max_runtime_minutes
                    # The runner should have stopped the command at the test's end: it didn't report back in time.
                    else f"Smoke test: the machine was stopped after {cap_minutes} minutes running without the "
                    "runner reporting the test's end.",
                    now=self.now,
                )
                self._destroy(row, "max runtime reached")
                return
            if job.kind is ComputeJobKind.BOX and row.stop_requested_at is not None:
                self._finish_stopping(row, job, policy)
                return
            self._check_runner(row, job, policy)
            if job.kind is ComputeJobKind.BOX and job.state is ComputeJobState.RUNNING:
                self._check_idle(row, job, policy)
            elif job.kind is ComputeJobKind.JOB and job.state is ComputeJobState.RUNNING:
                self._check_job_idle(row, job, policy)
            return

        if row.state is ComputeInstanceState.RUNNING and self._stopped_itself(row, seen, policy):
            self._adopt_self_stop(row, job, policy)
            return
        if row.state is ComputeInstanceState.RUNNING:
            # It was running and isn't now, without Krater stopping it. An interruptible machine was most likely
            # outbid where the provider takes bids; any other can't be, so its host went away or the provider stopped
            # it. The provider also stops every machine when the account runs out of credit, so ask before saying why.
            outbid = row.interruptible and self.provider.capabilities.bids
            out_of_credit = self._credit_out(live=True)
            if self._ended_meanwhile(row, job):
                return
            row.state = ComputeInstanceState.PAUSED
            row.paused_since = self.now
            if outbid and not out_of_credit:
                row.outbid_count += 1
            # A pause kills the container's processes and Vast restarts it on resume: the runner must start again.
            row.runner_starts_needed = row.runner_starts + 1
            job.state = ComputeJobState.PAUSED
            if out_of_credit:
                self._hold_for_credit(row, job)
                why, cause = "the account ran out of credit", "credit_out"
            elif outbid:
                job.state_reason = "Paused: Vast stopped the machine, almost always because it was outbid." + (
                    f" Krater raises the bid up to {_dollars(job.max_microusd)} and keeps the machine, with the job's "
                    "state on its disk, until it runs again."
                    if job.on_outbid is ComputeOutbid.HOLD
                    else ""
                )
                why, cause = "outbid", "outbid"
            else:
                on_demand = "It's on demand, so it wasn't outbid: its host may have gone down. "
                job.state_reason = (
                    f"{self.provider.title} stopped the machine. {'' if row.interruptible else on_demand}"
                    "Krater moves it elsewhere if it doesn't come back."
                )
                why, cause = "stopped by the provider, not outbid", "provider_stopped"
            detail = _pause_detail(seen, row)
            logger.info(
                "krater.compute: instance %s (job %s) paused, cause %s; Vast says %s",
                row.provider_instance_id,
                job.id,
                cause,
                json.dumps(detail, sort_keys=True),
            )
            _event(
                self.session,
                job,
                "paused",
                f"The machine was paused ({why}).",
                now=self.now,
                instance=row,
                vast_status=seen.status,
                cause=cause,
                provider=detail,
            )
            return
        if row.state is ComputeInstanceState.PAUSED and self._credit_out():
            # Moving it couldn't rent anything and would throw its disk away; a higher bid can't win either.
            self._hold_for_credit(row, job)
            return
        if (
            row.state is ComputeInstanceState.PAUSED
            and row.start_requested_at is not None
            and seen.phase is Phase.STOPPED
        ):
            # The start after a self-stop hasn't taken yet. Keep asking; meanwhile the pause rules below move the job
            # if the machine's GPU stays taken.
            self._start_self_stopped(row)
        if row.state is ComputeInstanceState.PAUSED and row.paused_since is not None:
            paused_for = self.now - row.paused_since
            if job.on_outbid is ComputeOutbid.HOLD:
                if paused_for >= timedelta(minutes=policy.pause_grace_minutes) and row.interruptible:
                    self._raise_bid(row, job, policy)
                if paused_for >= timedelta(minutes=policy.move_after_minutes):
                    self._move_if_free_elsewhere(row, job, policy)
                return
            if paused_for >= timedelta(minutes=policy.move_after_minutes):
                if self._destroy(row, f"paused for {policy.move_after_minutes} minutes"):
                    self._requeue_moved(job)
            elif paused_for >= timedelta(minutes=policy.pause_grace_minutes) and row.interruptible:
                self._raise_bid(row, job, policy)

    def _gone(self, row: ComputeInstance, job: ComputeJob, seen: Instance) -> None:
        """The provider ended the machine for good (an evicted spot VM, a batch slot that finished): clean up what's
        left of it and queue the job again, to carry on from its last checkpoint elsewhere."""
        detail = f": {seen.status_msg}" if seen.status_msg else ""
        _event(
            self.session,
            job,
            "gone",
            f"{self.provider.title} ended instance {row.provider_instance_id}{detail}.",
            now=self.now,
            instance=row,
        )
        if seen.unverified and self._still_active(job):
            self._fail_unverified(row, job)
            return
        if seen.no_capacity and row.runner_starts == 0:
            # It never had a machine: not the job's doing, and the same offer has none for the next job either.
            if self._destroy(row, UNAVAILABLE) and self._still_active(job):
                _requeue_in_place(
                    self.session,
                    job,
                    f"{self.provider.title} had no machine to give. Waiting for another offer.",
                    now=self.now,
                )
            return
        if self._never_starts(row, job, seen.status_msg or "the machine ended"):
            return
        # A cluster counts how often a machine drops out (`clusters.often_lost`).
        reason = ENDED_BY_PROVIDER
        if job.cluster_id is not None and seen.silent:
            reason = clusters.why_lost(self.session, job, now=self.now)
        if self._destroy(row, reason) and self._still_active(job):
            _requeue(
                self.session,
                job,
                f"{self.provider.title} ended its machine. Waiting for another offer; it resumes from its last "
                "checkpoint.",
                now=self.now,
            )

    def _ending(self, row: ComputeInstance, job: ComputeJob, seen: Instance, policy: ComputePolicy) -> bool:
        """The provider takes the machine back at `seen.ends_at` (a partner's window closing). From the box sync
        deadline before then, a running job saves its checkpoints first; then the machine is ended and the job queued
        again, to resume from them elsewhere or in the next window. Returns `True` when it acted."""
        if seen.ends_at is None or job.kind is not ComputeJobKind.JOB:
            return False
        # At most `ENDING_LEAD_MAX` ahead, below the hour a partner offer needs left (`MIN_WINDOW_LEFT`): a longer box
        # sync deadline would end each new job in the pass after it starts.
        lead = min(timedelta(minutes=policy.box_sync_deadline_minutes), ENDING_LEAD_MAX)
        if seen.ends_at - self.now > lead and not seen.leave:
            return False
        # No clock time: when a partner's machines are free is private.
        why = f"{self.provider.title_for(self.session, job.project)} takes the machine back soon"
        reason = NEEDED_ELSEWHERE if seen.leave else ENDED_BY_PROVIDER
        saved = None
        if row.state is ComputeInstanceState.RUNNING:
            saved = self._save_first(row, job, policy, why=why, reason=reason)
            if saved is None and self.now < seen.ends_at:
                return True  # still saving
        note = {True: " Its checkpoints were saved first.", False: " Its checkpoints weren't confirmed saved."}
        _event(
            self.session, job, "ending", f"Ending the machine: {why}.{note.get(saved, '')}", now=self.now, instance=row
        )
        if not seen.leave and self._never_starts(row, job, "the machine's free time ended"):
            return True
        if self._destroy(row, reason) and self._still_active(job):
            _requeue(
                self.session,
                job,
                f"{why[:1].upper()}{why[1:]}. Waiting for another machine; it resumes from its last checkpoint.",
                now=self.now,
            )
        return True

    def _model_never_came(self, row: ComputeInstance, job: ComputeJob) -> bool:
        """A job's machine starts before all of its model is there (`_starts_early`). Give it back when the rest takes
        too long: it costs budget, and the job starts again once the model is stored. Returns `True` when the job ended.
        The machines of a cluster leave together (`_give_back_late`)."""
        model = job.model
        if model is None or model.ready or row.make_room_at is not None or not self._gets_files(row):
            return False
        if model.state == MODEL_FAILED:
            if not self._ended_meanwhile(row, job):
                self._wait_for_model(job, model)  # ends it
                self._destroy(row, "its model couldn't be fetched")
            return True
        if job.cluster_id is None and self._is_late(row, model):
            row.make_room_at = self.now
            reason = f"{MODEL_LATE}, so it gave its machine back. It starts again once the model is stored."
            _event(self.session, job, "model_late", reason, now=self.now, instance=row, model_id=str(model.id))
        return False

    def _gets_files(self, row: ComputeInstance) -> bool:
        """Its command hasn't begun. One that runs has its model, whatever becomes of the stored one."""
        return (
            row.state is ComputeInstanceState.RUNNING
            and row.runner_started_at is not None
            and preparing.gets_files(row)
        )

    def _is_late(self, row: ComputeInstance, model: StoredModel) -> bool:
        return self.now - row.runner_started_at >= MODEL_WAIT and not model_fetch.all_came(self.session, model)

    def _give_back_late(self, cluster_id: uuid.UUID) -> None:
        """`_model_never_came` for a cluster."""
        cluster = clusters.lock(self.session, cluster_id)
        members = clusters.members_of(self.session, cluster)
        model = members[0].model
        if model is None or model.state != MODEL_PENDING or cluster.state is not ComputeClusterState.STARTING:
            return
        rows = [row for job in members if (row := clusters.current(job)) is not None]
        if any(row.make_room_at is not None for row in rows):
            return
        if any(self._gets_files(row) and self._is_late(row, model) for row in rows):
            reason = f"{MODEL_LATE}, so it gave its machines back. It starts again once the model is stored."
            clusters.give_back(self.session, cluster, reason, now=self.now)

    def _starts_early(self, job: ComputeJob) -> bool:
        """Whether its machines may start before all of its model is stored. Not when a machine waited in vain already,
        nor with a split model: which layers there are shows only at the end."""
        return (
            job.model.arriving
            and not job.model_split
            and job.made_room_at is None
            and model_fetch.comes_soon(job.model, self.now)
        )

    def _make_room(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """The machine is needed for a cluster, or a cluster gives its machines back: save, then queue the job again.
        It was no fault of the job's, so it keeps its wait and goes before others of its priority."""
        saved = None
        no_model = job.model is not None and not job.model.ready and preparing.gets_files(row)
        if row.state is ComputeInstanceState.RUNNING and row.runner_starts > 0 and not no_model:  # else nothing ran
            why = "its cluster waits for another machine" if job.cluster_id else "a cluster needs the machine"
            saved = self._save_first(row, job, policy, why=why, reason=MADE_ROOM)
            if saved is None:
                return  # still saving
        note = {True: " Its checkpoints were saved first.", False: " Its checkpoints weren't confirmed saved."}
        if no_model:
            note[None] = " Its command hadn't begun."
        _event(
            self.session,
            job,
            "made_room",
            f"It made room.{note.get(saved, '')}",
            now=self.now,
            instance=row,
            saved=saved,
        )
        if self._destroy(row, MADE_ROOM):
            self._requeue_moved(job)

    @property
    def downloads(self) -> bool:
        """Whether this provider's machines download a job's image themselves and say so (`Instance.fetching`)."""
        return self.provider.fetch_limit > PROVISION_TIMEOUT

    def _since_it_ran(self, row: ComputeInstance, job: ComputeJob) -> list[ComputeInstance]:
        """`job`'s attempts before `row` and after the last one whose runner started, newest first."""
        found = []
        for each in sorted(job.instances, key=lambda one: one.attempt, reverse=True):
            if each.attempt >= row.attempt:
                continue
            if each.runner_starts > 0:
                break
            found.append(each)
        return found

    def _never_starts(
        self, row: ComputeInstance, job: ComputeJob, why: str, *, reason: str = ENDED_BY_PROVIDER
    ) -> bool:
        """Fail `job`, and end `row` for `reason`, when too many attempts in a row ended before the runner started. An
        attempt that no machine took up doesn't count: nothing was downloaded, so it says nothing about the job. `why`
        is how this one ended, in words a member may read."""
        if not self.downloads or row.runner_starts > 0 or row.last_provider_status == NOT_TAKEN_UP:
            return False
        ends = 1 + sum(
            each.destroy_reason in _UNSTARTED_REASONS and each.last_provider_status != NOT_TAKEN_UP
            for each in self._since_it_ran(row, job)
        )
        if ends < MAX_UNSTARTED_ENDS or not self._still_active(job):
            return False
        # Finished first: if the destroy isn't confirmed, the next pass retries it for the finished job.
        _finish(
            job,
            ComputeJobState.FAILED,
            f"{ends} machines in a row ended before the job could start. The last time, {why}. A smaller image starts "
            "faster; if the image is small, ask an admin to check it.",
            now=self.now,
        )
        _event(self.session, job, "never_started", job.state_reason, now=self.now, instance=row)
        self._destroy(row, reason)
        return True

    def _price_moved(self, row: ComputeInstance, job: ComputeJob, hourly: Decimal) -> bool:
        """The provider's price for a running machine moved (a spot price): bill the new one, at the rental's
        multiplier. Over the job's max, destroy the machine and queue the job again; returns `True` then."""
        if self.free:
            return False  # nothing is billed, whatever the provider says its price is
        gpu = pricing.multiply_microusd(usd_to_microusd(hourly), row.price_multiplier_bp)
        if gpu == row.gpu_microusd:
            return False
        before, row.gpu_microusd = row.gpu_microusd, gpu
        _event(
            self.session,
            job,
            "price_changed",
            f"{self.provider.title}'s price for this machine moved from {_dollars(before)} to {_dollars(gpu)}.",
            now=self.now,
            instance=row,
            before_microusd=before,
            after_microusd=gpu,
        )
        if row.full_microusd <= job.max_microusd:
            return False
        if self._destroy(row, PRICE_OVER_MAX) and self._still_active(job):
            _requeue(
                self.session,
                job,
                f"The machine's price rose to {_dollars(row.full_microusd)}, over the job's max of "
                f"{_dollars(job.max_microusd)}. Waiting for another offer; it resumes from its last checkpoint.",
                now=self.now,
            )
        return True

    def _halt_one(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """Compute is halted: stop this machine. A batch job's machine is destroyed and the job requeued (it resumes
        from its last checkpoint in storage); unless it's an emergency stop, a running job first saves its checkpoints,
        until the box sync deadline. A box that has run stops, as an idle box does, after saving /workspace unless it's
        an emergency stop (its disk keeps /workspace either way); one still starting is destroyed and requeued, having
        nothing on its disk. A stopped box stays stopped, and a resume asked for before the halt is taken back."""
        reason = f"{HALTED}: {self.halt}"
        if job.kind is ComputeJobKind.BOX:
            if row.state is ComputeInstanceState.STOPPED:
                if row.start_requested_at is not None:
                    self.client.stop_instance(row.provider_instance_id)
                    row.start_requested_at = None
                    job.state_reason = f"Not resumed: {self.halt}. Resume it once compute is back on."
                    _event(self.session, job, "resume_blocked", job.state_reason, now=self.now, instance=row)
                return
            if row.state is ComputeInstanceState.RUNNING and self.save_first:
                if row.stop_requested_at is None:
                    self.request_stop(row, job, reason)
                self._finish_stopping(row, job, policy)
                return
            if row.runner_starts > 0:
                self._stop_box(row, job, reason)
                return
        saved = None
        if job.kind is ComputeJobKind.JOB and self.save_first and row.state is ComputeInstanceState.RUNNING:
            saved = self._save_before_halt(row, job, policy)
            if saved is None:
                return  # still saving
        note = {True: " Its checkpoints were saved first.", False: " Its checkpoints weren't confirmed saved."}
        _event(
            self.session,
            job,
            "halted",
            f"Stopping the machine: {self.halt}.{note.get(saved, '')}",
            now=self.now,
            instance=row,
            saved=saved,
        )
        if self._destroy(row, HALTED):
            self._requeue_moved(job)

    def _save_before_halt(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> bool | None:
        """A regular stop: the next heartbeat asks the job's runner to upload its checkpoints now. Returns `None`
        while it saves, then whether the runner confirmed the save before the box sync deadline. Without this the
        job lost whatever it had written since the last timed sync (every 10 minutes by default)."""
        return self._save_first(row, job, policy, why=self.halt, reason=HALTED)

    def _save_first(
        self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy, *, why: str, reason: str
    ) -> bool | None:
        """Ask the job's runner to upload its checkpoints before its machine stops (`why`, as members read it), as
        `_save_before_halt` says."""
        if moves.asked(row):
            row.stop_requested_at = None  # asked for a move, which would not have cost the machine: ask anew, in full
        if row.stop_requested_at is None:
            row.stop_requested_at = self.now
            row.stop_reason = f"{reason}: {why}"
            job.state_reason = f"Stopping ({why}): saving its checkpoints first."
            _event(
                self.session,
                job,
                "save_requested",
                f"Saving checkpoints before the machine stops: {why}.",
                now=self.now,
                instance=row,
            )
            return None
        if row.last_synced_at is not None and row.last_synced_at >= row.stop_requested_at:
            return True
        if self.now - row.stop_requested_at >= timedelta(minutes=policy.box_sync_deadline_minutes):
            return False
        return None

    def _hold_queue(self, reason: str) -> None:
        """Compute is halted, or the account is out of credit: queued jobs wait, without searching, and say why. Their
        max wait is for offers, so it stands still meanwhile (`may_start`); a halt of all compute gives the time back
        when it ends (`compute_halt.end_halt`)."""
        halted = compute_halt.halt_reason(self.session, self.now) is not None
        stmt = sa.select(ComputeJob).where(
            ComputeJob.state == ComputeJobState.QUEUED, ComputeJob.provider == self.provider.name
        )
        for job in list(self.session.scalars(stmt)):
            if job.state_reason != reason:
                job.state_reason = reason
            if not halted:
                job.held_since = job.held_since or self.now
            if job.cluster is not None and job.cluster.state is ComputeClusterState.QUEUED:
                job.cluster.state_reason = reason
        self.session.commit()

    def _track_job_idle(self, row: ComputeInstance, since: datetime | None) -> None:
        """Keep since when a batch job's GPU has been idle (`row.idle_since`), from the runner's own samples, and
        never from before `since`, when its command started (`preparing.command_since`)."""
        if since is None or (row.idle_since is not None and row.idle_since < since):
            row.idle_since = None
        if since is None:
            return
        if not self._beat_is_fresh(row):
            row.idle_since = None
            return
        util = (row.last_heartbeat or {}).get("gpu_util")
        if util is None:
            return  # nothing to judge by
        if util >= IDLE_GPU_PERCENT:
            row.idle_since = row.idle_warned_at = None
        elif row.idle_since is None:
            row.idle_since = self.now

    def _idle_for(self, row: ComputeInstance) -> timedelta:
        """How long its GPU has been idle by now. Nothing while the runner reports no use, as when it saves the results
        after the command ended."""
        if row.idle_since is None or "gpu_util" not in (row.last_heartbeat or {}):
            return timedelta()
        return self.now - row.idle_since

    def _check_job_idle(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """Warn a batch job's team once when its GPU has stayed under `IDLE_GPU_PERCENT` for the policy's idle warning
        time while its command ran. The job keeps running: some jobs have long stretches without the GPU. After the
        GPU is busy again, a new idle stretch can warn again. A cluster's machines are judged together
        (`_check_clusters_idle`)."""
        minutes = policy.job_idle_warn_minutes
        if job.cluster is not None or job.cpu_only or minutes <= 0:
            return  # CPU-only: no GPU to be idle, and its runner reports no GPU use
        self._track_job_idle(row, preparing.command_since(job))
        if row.idle_warned_at is None and self._idle_for(row) >= timedelta(minutes=minutes):
            self._warn_idle([(job, row)], minutes)

    def _check_clusters_idle(self) -> None:
        """`_check_job_idle` for the jobs on several machines: one warning for the job, however many are idle."""
        stmt = sa.select(ComputeCluster.id).where(ComputeCluster.state == ComputeClusterState.RUNNING)
        for cluster_id in list(self.session.scalars(stmt)):
            try:
                self._check_cluster_idle(self.session.get_one(ComputeCluster, cluster_id))
                self.session.commit()
            except Exception as exc:
                self.session.rollback()
                logger.exception("krater.compute: looking for idle GPUs of cluster %s failed", cluster_id)
                self._note_error(f"looking for idle GPUs of cluster {cluster_id}", exc)

    def _check_cluster_idle(self, cluster: ComputeCluster) -> None:
        minutes = self._policy(cluster.project).job_idle_warn_minutes
        members = clusters.members_of(self.session, cluster)
        if minutes <= 0 or members[0].cpu_only:
            return
        # What the machines say now, not what this pass read at its start.
        self.session.scalars(
            sa.select(ComputeInstance)
            .where(ComputeInstance.job_id.in_([job.id for job in members]), ComputeInstance.destroyed_at.is_(None))
            .execution_options(populate_existing=True)
        ).all()
        since = preparing.command_since(members[0])
        machines = [(job, row) for job in members if (row := clusters.current(job)) is not None]
        for _, row in machines:
            self._track_job_idle(row, since)
        limit = timedelta(minutes=minutes)
        idle = [(job, row) for job, row in machines if self._idle_for(row) >= limit]
        if not idle:
            return
        if any(row.idle_warned_at is not None for _, row in machines) and (
            len(idle) < cluster.machines or all(row.idle_warned_at is not None for _, row in idle)
        ):
            return  # its team knows; only that by now all of them are idle is news
        soon = any(row.idle_since is not None and self._idle_for(row) < limit for _, row in machines)
        if soon and max(self._idle_for(row) for _, row in idle) < limit + IDLE_TOGETHER:
            return  # others are about to be idle that long too: one message with all of them
        self._warn_idle(idle, minutes)

    def _warn_idle(self, idle: list[tuple[ComputeJob, ComputeInstance]], minutes: int) -> None:
        """An event on the page of each of these machines, and one notice for the job they belong to."""
        first, cluster = idle[0][0], idle[0][0].cluster
        whose = "The GPU has"
        if cluster is not None and len(idle) == cluster.machines:
            whose = f"The GPUs of all {cluster.machines} machines have"
        elif cluster is not None:
            numbers = ", ".join(str(job.cluster_number) for job, _ in idle)
            whose = f"The GPUs of {len(idle)} of the {cluster.machines} machines ({numbers}) have"
        message = (
            f"{whose} been under {IDLE_GPU_PERCENT}% use for {_span(minutes)}. The job keeps running and billing; "
            "check its log."
        )
        for job, row in idle:
            row.idle_warned_at = self.now
            util = (row.last_heartbeat or {}).get("gpu_util")
            _event(self.session, job, "idle_warning", message, now=self.now, instance=row, gpu_util=util)
        several = (
            {"machines": cluster.machines, "idle_machines": [job.cluster_number for job, _ in idle]} if cluster else {}
        )
        audit.record(
            self.session,
            None,
            compute_jobs.AUDIT_JOB_IDLE,
            project=first.project,
            payload={
                "job_id": str(first.id),
                "job_name": first.whole.name,
                "whole_id": str(first.whole.id),  # the same whichever machine `job_id` is
                "owner_id": str(first.submitter_id),
                "minutes": minutes,
                "gpu_util": max((row.last_heartbeat or {}).get("gpu_util") or 0 for _, row in idle),
                "hourly_microusd": sum(row.gpu_microusd + row.disk_microusd for _, row in idle),
                **several,
            },
        )

    def _notify_endings(self) -> None:
        """Write the channel notice for each batch job that ended since the last pass (`AUDIT_JOB_ENDED`; the Slack
        sync posts it, mentioning whoever submitted it). None for a member's own cancel, or for a job that ended more
        than `END_NOTICE_WINDOW` before Krater saw it."""
        stmt = sa.select(ComputeJob).where(
            ComputeJob.kind == ComputeJobKind.JOB,
            ComputeJob.state.in_(FINISHED_JOB_STATES),
            ComputeJob.end_notified_at.is_(None),
            ComputeJob.cluster_id.is_(None),
        )
        for job in list(self.session.scalars(stmt)):
            job.end_notified_at = self.now
            if job.ended_at is None or self.now - job.ended_at > END_NOTICE_WINDOW:
                continue
            if job.state_reason == compute_jobs.MEMBER_CANCEL_REASON:
                continue
            audit.record(
                self.session,
                None,
                compute_jobs.AUDIT_JOB_ENDED,
                project=job.project,
                payload={
                    "job_id": str(job.id),
                    "job_name": job.name,
                    "owner_id": str(job.submitter_id),
                    "state": job.state.value,
                    "reason": job.state_reason or "",
                    "exit_code": job.exit_code,
                    "spend_cents": job.spend_cents,
                    "cost_parts": _cost_parts(job),
                    **saved_files.notice(job),
                },
            )
        cluster_schedule.notify_endings(self.session, now=self.now, window=END_NOTICE_WINDOW)
        self.session.commit()

    def _failed_machines(self, job: ComputeJob, *reasons: str, cleared: bool = False) -> set[str]:
        """The machines `job` had that were destroyed for one of `reasons`. Only where a machine id names one physical
        host (`ProviderInfo.machine_is_host`): elsewhere the next machine with that id is another. `cleared`: without
        those that an admin has let jobs use again since."""
        if not self.provider.machine_is_host:
            return set()
        stmt = sa.select(ComputeInstance.provider_machine_id).where(
            self._ours(),
            ComputeInstance.job_id == job.id,
            ComputeInstance.destroy_reason.in_(reasons),
            ComputeInstance.provider_machine_id.is_not(None),
        )
        if cleared:
            stmt = stmt.where(not_cleared_since(self.provider, ComputeInstance.destroy_requested_at))
        return set(self.session.scalars(stmt))

    def _failures(self, job: ComputeJob, row: ComputeInstance) -> int:
        """How many machines, `row` among them, never started `job`'s container or Krater's runner in it
        (`MAX_HOST_FAILURES`). Where a machine id names no host, `_failed_machines` is empty: then each rental counts,
        in a row, so a machine whose runner did start (it may fail to start again) isn't one and starts the count
        anew."""
        if self.provider.machine_is_host:
            return len(
                self._failed_machines(job, HOST_FAILED, RUNNER_NOT_STARTED)
                | {row.provider_machine_id or row.provider_instance_id or ""}
            )
        rentals = sa.and_(self._ours(), ComputeInstance.job_id == job.id)
        started = sa.select(sa.func.max(ComputeInstance.attempt)).where(rentals, ComputeInstance.runner_starts > 0)
        earlier = sa.select(sa.func.count()).where(
            rentals,
            ComputeInstance.destroy_reason.in_([HOST_FAILED, RUNNER_NOT_STARTED]),
            ComputeInstance.attempt > (self.session.scalar(started) or 0),
            ComputeInstance.id != row.id,
        )
        return self.session.scalar(earlier) + (row.runner_starts == 0)

    def _bad_machines(self) -> set[str]:
        """The machines that failed any job in the last BAD_HOST_WINDOW: no job is rented onto them. Without this, each
        job found the same broken hosts for itself, a few minutes apiece. Host failures count only where a machine id
        names one host (`ProviderInfo.machine_is_host`); an offer the provider couldn't start is kept out a while on
        any provider, since that means "not now", not "broken"."""
        return set(bad_machines(self.session, self.provider, now=self.now))

    def _create_was_refused(self, row: ComputeInstance) -> bool:
        """Whether the provider answered `row`'s create with a refusal yet made the machine (found by its label)."""
        stmt = sa.select(ComputeEvent.id).where(
            ComputeEvent.instance_id == row.id,
            ComputeEvent.kind == "create_unconfirmed",
            ComputeEvent.payload["refused"].as_boolean().is_(True),
        )
        return self.session.scalar(stmt.limit(1)) is not None

    def _drop_unstarted(self, row: ComputeInstance, job: ComputeJob, seen: Instance) -> None:
        """The provider refused the rental, made the machine anyway and left it stopped: try another machine now,
        rather than after HOST_START_GRACE. The job keeps its place, and this doesn't count against it: its container
        never had a chance to run."""
        _event(
            self.session,
            job,
            "not_started",
            f"{self.provider.title} never started instance {row.provider_instance_id} "
            f"({seen.status or 'no status'}); trying another machine.",
            now=self.now,
            instance=row,
            provider_status=seen.status,
        )
        if self._destroy(row, NOT_STARTED) and self._still_active(job):
            queued_at, wait_started_at = job.queued_at, job.wait_started_at
            _requeue(
                self.session,
                job,
                f"{self.provider.title} didn't start the machine. Waiting for another machine.",
                now=self.now,
            )
            job.queued_at, job.wait_started_at = queued_at, wait_started_at

    def _copy_refused(self, row: ComputeInstance, seen: Instance) -> bool:
        """Whether the machine couldn't pull Patchwork's own copy of the image: refused, or neither Krater's registry
        nor the storage behind it answered."""
        if row.pull_expires_at is None:
            return False
        if self._registry_failed(row):
            return True
        if seen.phase is Phase.RUNNING:
            return False
        said = (seen.status_msg or "").lower()
        # Docker 29 says only what the registry said, without a word of `PULL_REFUSALS`.
        if pull_refused(said) or pull_login.REFUSED.lower() in said:
            return True
        return "error response from daemon" in said and any(
            f"https://{host}/" in said for host in image_copy.pull_hosts(self.settings)
        )

    @staticmethod
    def _registry_failed(row: ComputeInstance) -> bool:
        """Whether Krater's registry couldn't answer the machine (`image_registry._note`), and hasn't since."""
        return row.pull_failed_at is not None and (
            row.pull_served_at is None or row.pull_served_at < row.pull_failed_at
        )

    def _give_up_on_pull(self, row: ComputeInstance, job: ComputeJob, seen: Instance | None = None) -> None:
        """Krater's registry failed the machine. Not the host's fault, and the member's image is fine, so the job keeps
        its place. It ends only with its copy, after `image_copy.MAX_REFUSALS` machines in a row; `_pulls_short` stops
        the renting for every project when the registry itself looks broken."""
        _event(
            self.session,
            job,
            "image_registry_failed",
            f"Instance {row.provider_instance_id} couldn't get its image from Krater.",
            now=self.now,
            instance=row,
            provider_status=seen.status if seen else row.last_provider_status,
            provider_message=((seen.status_msg if seen else None) or "")[:500],
        )
        if self._destroy(row, image_copy.COPY_REFUSED) and self._still_active(job):
            _requeue_in_place(self.session, job, COPY_REFUSED_WAIT, now=self.now)
        if job.image_copy is not None:
            image_copy.give_up(self.session, job.image_copy, now=self.now)

    def _fail_pull(self, row: ComputeInstance, job: ComputeJob, seen: Instance) -> None:
        """The image's registry refused it (pull_refused): every machine would get the same answer, so the job fails
        now, saying what the registry said, rather than renting more machines."""
        if self._ended_meanwhile(row, job):
            return
        said = " ".join((seen.status_msg or "").split())[:300]
        _event(
            self.session,
            job,
            "image_pull_failed",
            f"Instance {row.provider_instance_id} couldn't pull the image: {said}",
            now=self.now,
            instance=row,
            provider_status=seen.status,
            provider_message=(seen.status_msg or "")[:500],
        )
        # Finished first: if the provider doesn't confirm the destroy, the next pass retries it for the finished job.
        _finish(
            job,
            ComputeJobState.FAILED,
            f"The image {job.image} couldn't be pulled ({said}). Check its name and tag, and that it's public: "
            "machines pull it without signing in.",
            now=self.now,
        )
        self._destroy(row, IMAGE_PULL_FAILED)

    def _fail_unverified(self, row: ComputeInstance, job: ComputeJob) -> None:
        """The machine started nothing, because the SIF it got isn't one that Krater signed, or isn't the one it named
        (IMAGE_UNVERIFIED)."""
        from krater.services import ops_alerts  # which imports this package

        reason = "Its image failed verification, so nothing of it ran. An admin has been told."
        if job.cluster is not None and not job.cluster.is_final:
            clusters.end(
                self.session,
                job.cluster,
                ComputeClusterState.FAILED,
                f"Machine {job.cluster_number}: its image failed verification.",
                now=self.now,
            )
        # Finished first: if the destroy isn't confirmed, the next pass retries it for the finished job.
        _finish(job, ComputeJobState.FAILED, reason, now=self.now)
        _event(self.session, job, "image_unverified", reason, now=self.now, instance=row)
        ops_alerts.record_failure(
            self.session,
            "image_unverified",
            f"Job {job.id}, instance {row.provider_instance_id}: the SIF has no signature of a key that the machine "
            "trusts, or it changed after Krater stored it. Somebody may have changed the storage or the database: "
            'docs/compute/images.md "When a machine refuses an image".',
            now=self.now,
        )
        self._destroy(row, IMAGE_UNVERIFIED)
        image = job.image_import
        if image is not None and sif.own(job) is None and row.sif_sha256 == image.sif_sha256:
            # Or each new job on it would end the same way. The refused file stays until the next one is built. A late
            # refusal of an older file says nothing about the one that was built since.
            self._build_again(image, "A machine refused its file.")

    def _build_again(self, image: ImageImport, why: str) -> None:
        image_import.build_again(self.session, image, why, now=self.now, fresh_after=REBUILD_LOOP)

    def _give_up_on_host(self, row: ComputeInstance, job: ComputeJob, seen: Instance) -> None:
        """The machine was rented but its container never ran: the host's fault (a pull of the same image works
        elsewhere), so try another machine, a few times, rather than fail the job."""
        if self._ended_meanwhile(row, job):
            return
        failures = self._failures(job, row)
        _event(
            self.session,
            job,
            "host_failed",
            f"Instance {row.provider_instance_id} never started its container ({seen.status or 'no status'}).",
            now=self.now,
            instance=row,
            provider_status=seen.status,
            provider_message=(seen.status_msg or "")[:500],
        )
        if failures >= MAX_HOST_FAILURES:
            _finish(
                job,
                ComputeJobState.FAILED,
                f"{failures} machines in a row couldn't start the container. Check that the image exists, can be "
                "pulled, and runs on a GPU machine.",
                now=self.now,
            )
            self._destroy(row, HOST_FAILED)
            return
        # Destroyed first, so the requeued job can't be rented back onto it in the same pass.
        if self._destroy(row, HOST_FAILED) and self._still_active(job):
            _requeue(
                self.session,
                job,
                "The machine couldn't start the container. Waiting for another machine.",
                now=self.now,
            )

    def _by_preference(self, job: ComputeJob, found: list[Offer]) -> list[list[Offer]]:
        """`found` in the order to try it. A machine that took too long to download an image, `job`'s at any time or
        any job's in the last BAD_HOST_WINDOW, comes last: it could take each new job for hours. The other machines of
        its site come before it, since they may share its link, and other sites first. Before all, where every machine
        costs the same, one that still has the job's model or large inputs."""
        stmt = sa.select(ComputeInstance.provider_machine_id).where(
            self._ours(),
            ComputeInstance.destroy_reason == FETCH_TOO_SLOW,
            ComputeInstance.provider_machine_id.is_not(None),
            sa.or_(
                ComputeInstance.job_id == job.id,
                ComputeInstance.destroy_requested_at >= self.now - BAD_HOST_WINDOW,
            ),
        )
        slow = set(self.session.scalars(stmt))
        one_price = self.provider.machine_hour_microusd is not None
        kept = job_models.machines_that_kept(self.session, job, now=self.now) - slow if one_price else set()
        warm = [[offer for offer in found if offer.machine_id in kept]] if kept else []
        if not slow:
            return [*warm, found]
        sites = {_site(machine) for machine in slow}
        return [
            *warm,
            [offer for offer in found if _site(offer.machine_id) not in sites],
            [offer for offer in found if offer.machine_id not in slow],
            found,
        ]

    def _fetch_too_slow(self, row: ComputeInstance, job: ComputeJob) -> None:
        """The machine still downloads the image at the provider's limit. That may be its link, so the job gets one
        more try; a second slow download says the image is too big for these machines."""
        limit = _span(int(self.provider.fetch_limit.total_seconds() // 60))
        tries = 1 + sum(each.destroy_reason == FETCH_TOO_SLOW for each in self._since_it_ran(row, job))
        _event(
            self.session,
            job,
            "download_too_slow",
            f"Instance {row.provider_instance_id} didn't finish downloading the image within {limit}.",
            now=self.now,
            instance=row,
        )
        if tries >= MAX_SLOW_FETCHES:
            # Finished first: if the destroy isn't confirmed, the next pass retries it for the finished job.
            _finish(
                job,
                ComputeJobState.FAILED,
                f"The image download took too long: {tries} tries didn't finish within {limit} each. A smaller image "
                "starts faster.",
                now=self.now,
            )
            self._destroy(row, FETCH_TOO_SLOW)
            return
        if self._never_starts(row, job, f"the image download took over {limit}", reason=FETCH_TOO_SLOW):
            return
        if self._destroy(row, FETCH_TOO_SLOW) and self._still_active(job):
            _requeue(self.session, job, "The image download took too long. Waiting to try it once more.", now=self.now)

    def _runner_missed_start(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """The container runs but Krater's runner never reported: try another machine, a few times, like a host that
        couldn't start the container, rather than fail the job on the first one."""
        if self._ended_meanwhile(row, job):
            return
        never_came = row.pull_served_at is None or self._registry_failed(row)
        if row.pull_expires_at is not None and row.runner_starts == 0 and never_came:
            self._give_up_on_pull(row, job)  # it runs without its image: a provider of whole machines
            return
        minutes = self._start_minutes(row, policy)
        failures = self._failures(job, row)
        _event(
            self.session,
            job,
            "runner_not_started",
            f"Krater's runner didn't start on instance {row.provider_instance_id} within {minutes} minutes.",
            now=self.now,
            instance=row,
        )
        if failures >= MAX_HOST_FAILURES:
            _finish(
                job,
                ComputeJobState.FAILED,
                f"Krater's runner didn't start within {minutes} minutes, and {failures} machines in a row have failed "
                "this job. Check that the image has a POSIX shell and one of curl, wget or Python"
                + (", and that it isn't too big to download in that time." if row.pull_expires_at else "."),
                now=self.now,
            )
            self._destroy(row, RUNNER_NOT_STARTED)
            return
        said = f"Krater's runner didn't start within {minutes} minutes"
        if self._never_starts(row, job, said, reason=RUNNER_NOT_STARTED):
            return
        # Destroyed first, so the requeued job can't be rented back onto it in the same pass.
        if self._destroy(row, RUNNER_NOT_STARTED) and self._still_active(job):
            _requeue(
                self.session,
                job,
                f"Krater's runner didn't start on the machine within {minutes} minutes. Waiting for another machine.",
                now=self.now,
            )

    def _start_minutes(self, row: ComputeInstance, policy: ComputePolicy) -> int:
        """How long the runner may take to start on a machine that says it runs. Longer on a new machine of a provider
        whose machines first set themselves up (`ProviderInfo.setup_time`)."""
        setup = int(self.provider.setup_time.total_seconds() // 60) if row.runner_starts == 0 else 0
        return policy.runner_start_minutes + setup

    def _check_runner(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """A running machine's runner must start within the start deadline of the container (re)starting, and keep
        sending heartbeats. Otherwise the machine is billing for nothing Krater can see or stop cleanly."""
        since = row.entered_running_at or row.running_since
        if since is None:
            return
        if self._silent_since_restart(row) and self._network_down(row) is not None:
            # Still held: the deadlines keep restarting until the network is back, then run in full.
            row.watch_resumed_at = self.now
        if row.watch_resumed_at is not None:
            since = max(since, row.watch_resumed_at)
        if row.runner_starts < row.runner_starts_needed and self._runner_survived(row):
            # Production, 2026-11-15: Vast reported an on-demand box not running for one pass, then running again.
            # Its container never restarted, so its runner never "started again"; Krater waited for that and stopped
            # a box mid-run. A runner reporting since the machine came back is the one from before the pause.
            row.runner_starts_needed = row.runner_starts
            _event(
                self.session,
                job,
                "runner_kept_running",
                "The runner kept running through the pause: the machine wasn't restarted.",
                now=self.now,
                instance=row,
            )
        if row.runner_starts == 0 and self._registry_failed(row) and self.now - row.pull_failed_at >= HOST_START_GRACE:
            self._give_up_on_pull(row, job)
            return
        if row.runner_starts < row.runner_starts_needed:
            if self.now - since >= timedelta(minutes=self._start_minutes(row, policy)):
                if self._hold_for_network(row, job):
                    return
                if job.kind is ComputeJobKind.BOX and row.runner_starts > 0:
                    # It ran before: its disk may hold work newer than the last sync. Stop it, don't destroy it.
                    self._stop_box(row, job, "the runner didn't start again")
                    return
                self._runner_missed_start(row, job, policy)
            return
        last = row.last_heartbeat_at or row.runner_started_at
        if row.watch_resumed_at is not None:
            last = max(last, row.watch_resumed_at)
        if self.now - last >= timedelta(minutes=policy.heartbeat_timeout_minutes):
            if moves.saving_too(row, now=self.now):
                return
            if self._hold_for_network(row, job):
                return
            if job.kind is ComputeJobKind.BOX:
                self._stop_box(row, job, "the runner stopped reporting")
                return
            if job.cluster_id is not None:
                if clusters.heard(self.session, row, now=self.now):
                    return
                if self._destroy(row, clusters.why_lost(self.session, job, now=self.now)):
                    self._requeue_moved(job)
                return
            if self._ended_meanwhile(row, job):
                return
            _finish(
                job,
                ComputeJobState.FAILED,
                f"The runner stopped reporting for {policy.heartbeat_timeout_minutes} minutes.",
                now=self.now,
            )
            self._destroy(row, "runner stopped reporting")

    def _beat_is_fresh(self, row: ComputeInstance) -> bool:
        return row.last_heartbeat_at is not None and self.now - row.last_heartbeat_at < IDLE_BEAT_STALE

    @staticmethod
    def _silent_since_restart(row: ComputeInstance) -> bool:
        """Whether the machine's deadlines were restarted (a hold, or Krater back from being away) and its runner
        hasn't reported since."""
        return row.watch_resumed_at is not None and (
            row.last_heartbeat_at is None or row.watch_resumed_at > row.last_heartbeat_at
        )

    def _network_down(self, row: ComputeInstance) -> str | None:
        """Why Krater's own network is down (`krater.services.network_watch`), asked once a pass, or `None`: up, no
        check, or this runner silent for over `HOLD_LIMIT`, too long to wait on any longer."""
        if self.network is None:
            return None
        heard = row.last_heartbeat_at or row.runner_started_at or row.entered_running_at or row.running_since
        if heard is not None and self.now - heard >= network_watch.HOLD_LIMIT:
            return None
        if self._network_problem is False:
            self._network_problem = self.network.problem(self.session, now=self.now)
        return self._network_problem

    def _hold_for_network(self, row: ComputeInstance, job: ComputeJob) -> bool:
        """Whether to hold an action on a runner's silence because Krater's own network is down: its silence says
        nothing about the machine then. A held machine's deadlines restart on every pass while the network is down
        (`_check_runner`), so once it's back Krater waits them out in full, looking at Vast's listing each pass,
        before acting. A runner silent for over `HOLD_LIMIT` is acted on anyway."""
        problem = self._network_down(row)
        if problem is None:
            return False
        row.watch_resumed_at = self.now
        # One event per hold (and an hourly reminder while it lasts), not one a pass.
        is_hold = ComputeEvent.kind == "network_hold"
        last_hold = self.session.scalar(
            sa.select(sa.func.max(ComputeEvent.at)).where(ComputeEvent.job_id == job.id, is_hold)
        )
        last_other = self.session.scalar(
            sa.select(sa.func.max(ComputeEvent.at)).where(ComputeEvent.job_id == job.id, sa.not_(is_hold))
        )
        if (
            last_hold is None
            or (last_other is not None and last_other > last_hold)
            or self.now - last_hold >= NETWORK_HOLD_REMINDER
        ):
            _event(
                self.session,
                job,
                "network_hold",
                f"The runner is silent, but so is Krater's network: {problem}. Krater does nothing about the "
                "machine until the network is back, then gives the runner its deadlines again.",
                now=self.now,
                instance=row,
            )
        logger.warning("krater.compute: holding instance %s: %s", row.provider_instance_id, problem)
        return True

    @staticmethod
    def _runner_survived(row: ComputeInstance) -> bool:
        """Whether the runner Krater is waiting on to start again never stopped: it sent a heartbeat after the
        machine came back. A restarted container's runner calls start before its first heartbeat, and a killed one
        can't report after its machine runs again, so only a runner whose container was never restarted does this.
        The provider's status said the machine stopped when it hadn't (a host's brief loss of contact)."""
        # Only `entered_running_at` (set each time the machine comes back) will do: the first start's time would make
        # every heartbeat from before the pause count.
        came_back = row.entered_running_at
        return (
            row.runner_starts > 0
            and came_back is not None
            and row.last_heartbeat_at is not None
            and row.last_heartbeat_at > came_back
        )

    def _stopped_itself(self, row: ComputeInstance, seen: Instance, policy: ComputePolicy) -> bool:
        """Whether a machine that stopped without Krater stopping it was stopped by its own runner, which does that
        after `runner_self_stop_minutes` with no answer from Krater. Vast shows an outbid machine the same way (phase
        `stopped`), so the tell is the silence: an outbid runner was reporting until moments ago."""
        last = row.last_heartbeat_at or row.runner_started_at
        return (
            seen.phase is Phase.STOPPED
            and last is not None
            and self.now - last >= timedelta(minutes=policy.runner_self_stop_minutes)
        )

    def _adopt_self_stop(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """The runner stopped its machine after losing Krater; its disk still holds the work done meanwhile. A box
        becomes stopped, for its member to resume. A job's machine is started again (its runner resumes from the
        checkpoints on its disk); if its GPU is taken, the pause rules move the job on as for an outbid machine."""
        if self._ended_meanwhile(row, job):
            return
        hours = _span(policy.runner_self_stop_minutes)
        # Vast restarts the container on a start: the runner must start again.
        row.runner_starts_needed = row.runner_starts + 1
        if job.kind is ComputeJobKind.BOX:
            row.state = ComputeInstanceState.STOPPED
            row.stopped_at = self.now
            row.stop_requested_at = None
            row.start_requested_at = None
            row.idle_since = None
            job.state = ComputeJobState.STOPPED
            synced = row.last_synced_at.strftime("%Y-%m-%d %H:%M UTC") if row.last_synced_at else "it started"
            job.state_reason = (
                f"Stopped itself after {hours} without an answer from Krater. Work since {synced} is on its disk, "
                "not in storage: resume it to carry on."
            )
            _event(self.session, job, "self_stopped", job.state_reason, now=self.now, instance=row)
            self._box_notice(
                compute_jobs.AUDIT_BOX_STOPPED, job, reason="it lost contact with Krater", synced=False, **_stopped(row)
            )
            return
        row.state = ComputeInstanceState.PAUSED
        row.paused_since = self.now
        job.state = ComputeJobState.PAUSED
        job.state_reason = (
            f"The machine stopped itself after {hours} without an answer from Krater. Starting it again; the job "
            "resumes from the checkpoints on its disk."
        )
        _event(self.session, job, "self_stopped", job.state_reason, now=self.now, instance=row)
        row.start_requested_at = self.now
        self._start_self_stopped(row)

    def _start_self_stopped(self, row: ComputeInstance) -> None:
        """Ask Vast to start a job's self-stopped machine. Vast never resumes a machine stopped on purpose by itself
        (unlike an outbid one), so a failed call is retried on every pass until it runs (`start_requested_at`)."""
        try:
            self.client.start_instance(row.provider_instance_id)
        except ProviderError as exc:
            logger.warning(
                "krater.compute: starting self-stopped instance %s failed; retrying: %s",
                row.provider_instance_id,
                net_errors.describe(exc),
            )
            self._note_error(f"starting self-stopped instance {row.provider_instance_id} (job {row.job_id})", exc)

    # -- Boxes -----------------------------------------------------------------------------------------

    def _record_ssh(self, row: ComputeInstance, seen: Instance) -> None:
        """Where the member's SSH client should connect: the direct port when Vast mapped one and it takes
        connections, else Vast's proxy (`krater.compute.ssh_reach`). While the direct port can't be tested, an
        address already moved to the proxy stays there."""
        direct = None
        mapped = (seen.ports or {}).get("22/tcp") or []
        if seen.public_ipaddr and mapped and isinstance(mapped[0], dict) and mapped[0].get("HostPort"):
            try:
                direct = (seen.public_ipaddr, int(mapped[0]["HostPort"]))
            except (TypeError, ValueError):
                direct = None
        proxy = (seen.ssh_host, seen.ssh_port) if seen.ssh_host and seen.ssh_port else None
        if direct is None:
            if proxy is not None:
                row.ssh_host, row.ssh_port = proxy
            return
        if proxy is None:
            row.ssh_host, row.ssh_port = direct
            return
        works = self._direct_ssh_works(row, seen, direct)
        if works is None:
            # Untested now: stay on the proxy only if Krater moved it there for a refused direct port.
            works = (row.ssh_host, row.ssh_port) == direct or not self._told_ssh_proxy(row)
        if works:
            row.ssh_host, row.ssh_port = direct
            return
        if not self._told_ssh_proxy(row):
            _event(
                self.session,
                row.job,
                "ssh_proxy",
                f"The machine's direct SSH port ({direct[0]}:{direct[1]}) refuses connections, so SSH goes "
                f"through {self.provider.title}'s proxy ({proxy[0]}:{proxy[1]}).",
                now=self.now,
                instance=row,
            )
        row.ssh_host, row.ssh_port = proxy

    def _direct_ssh_works(self, row: ComputeInstance, seen: Instance, direct: tuple[str, int]) -> bool | None:
        """Whether `direct` takes connections, or `None` when it can't be told now. Only a running box's port is
        tested, and only while its runner reports from the current container: sshd starts before the runner, so a
        refusal then is the host's doing. Not while Krater's own network is down, or the box is ending."""
        if self.ssh_check is None or row.job.kind is not ComputeJobKind.BOX:
            return None
        if row.state is not ComputeInstanceState.RUNNING or seen.phase is not Phase.RUNNING or seen.stopping:
            return None
        if row.destroy_requested_at is not None or row.stop_requested_at is not None:
            return None
        if row.runner_starts < row.runner_starts_needed or not self._beat_is_fresh(row):
            return None
        if self.network is not None:
            if self._network_problem is False:
                self._network_problem = self.network.problem(self.session, now=self.now)
            if self._network_problem:
                return None
        return self.ssh_check.direct_works(row.provider_instance_id or row.label, *direct, now=self.now)

    def _told_ssh_proxy(self, row: ComputeInstance) -> bool:
        stmt = sa.select(ComputeEvent.id).where(
            ComputeEvent.job_id == row.job_id, ComputeEvent.instance_id == row.id, ComputeEvent.kind == "ssh_proxy"
        )
        return self.session.scalar(stmt.limit(1)) is not None

    def _check_idle(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """A box is idle while its runner reports low GPU (and CPU) use and no open session. Idle for the box idle
        time, Krater starts stopping it."""
        beat = row.last_heartbeat or {}
        if "gpu_util" not in beat and "sessions" not in beat:
            return  # nothing to judge by; the heartbeat timeout covers a silent runner
        if not self._beat_is_fresh(row):
            row.idle_since = None  # count again from fresh reports
            return
        idle = beat.get("gpu_util", 0) < IDLE_GPU_PERCENT and beat.get("sessions", 0) == 0
        if "cpu_util" in beat:
            idle = idle and beat["cpu_util"] < IDLE_CPU_PERCENT
        if not idle:
            row.idle_since = None
            return
        if row.idle_since is None:
            row.idle_since = self.now
        elif self.now - row.idle_since >= timedelta(minutes=policy.box_idle_minutes):
            self.request_stop(row, job, f"idle for {policy.box_idle_minutes} minutes")

    def request_stop(self, row: ComputeInstance, job: ComputeJob, reason: str) -> None:
        """Step one of stopping a box: the next heartbeat asks the runner to save /workspace."""
        if row.stop_requested_at is not None:
            return
        row.stop_requested_at = self.now
        row.stop_reason = reason
        job.state_reason = f"Stopping ({reason}): saving /workspace first."
        _event(self.session, job, "stop_requested", f"Stopping the box: {reason}.", now=self.now, instance=row)

    def _finish_stopping(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """Step two: stop once the runner confirmed the sync, or the sync deadline passed."""
        synced = row.last_synced_at is not None and row.last_synced_at >= row.stop_requested_at
        if synced or self.now - row.stop_requested_at >= timedelta(minutes=policy.box_sync_deadline_minutes):
            self._stop_box(row, job, row.stop_reason or "requested", synced=synced)

    def _stop_box(self, row: ComputeInstance, job: ComputeJob, reason: str, *, synced: bool = False) -> None:
        self.client.stop_instance(row.provider_instance_id)
        if self._ended_meanwhile(row, job):
            return
        row.state = ComputeInstanceState.STOPPED
        row.stopped_at = self.now
        row.stop_requested_at = None
        row.start_requested_at = None
        row.idle_since = None
        # Vast restarts the container on resume: the runner must start again.
        row.runner_starts_needed = row.runner_starts + 1
        job.state = ComputeJobState.STOPPED
        saved = "saved" if synced else "not confirmed saved"
        job.state_reason = f"Stopped ({reason}); /workspace {saved}. Resume it to carry on."
        _event(self.session, job, "stopped", f"Stopped the box: {reason}.", now=self.now, instance=row, synced=synced)
        if not reason.startswith(compute_jobs.MEMBER_STOP_PREFIX):
            self._box_notice(compute_jobs.AUDIT_BOX_STOPPED, job, reason=reason, synced=synced, **_stopped(row))

    def _end_box(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """The team asked to end the box after a save ("End box", `compute_jobs.end_box`): a running box's runner saves
        /workspace first, then the box is cancelled and its machine destroyed, once the save is confirmed or the sync
        deadline passes. A box that can't save now (not running, or its runner never started) ends at once, as does
        any box during an emergency stop of all compute. Its workspace stays (`krater.services.workspaces`)."""
        can_save = row.state is ComputeInstanceState.RUNNING and row.runner_starts > 0
        if can_save and not (self.halt is not None and not self.save_first):
            if row.stop_requested_at is None:
                row.stop_requested_at = self.now
                row.stop_reason = "ending"
            synced = row.last_synced_at is not None and row.last_synced_at >= row.stop_requested_at
            if not synced and self.now - row.stop_requested_at < timedelta(minutes=policy.box_sync_deadline_minutes):
                return  # still saving
        else:
            synced = None
        if self._ended_meanwhile(row, job):
            return
        said = {True: "/workspace saved", False: "/workspace not confirmed saved", None: "nothing to save"}[synced]
        _finish(job, ComputeJobState.CANCELLED, f"Ended by its team; {said}.", now=self.now)
        _event(self.session, job, "ended", f"Ended the box ({said}).", now=self.now, instance=row, synced=synced)
        self._destroy(row, "box ended")

    def _box_notice(self, action: str, job: ComputeJob, **details) -> None:
        """An audit event the Slack sync posts to the project channel, mentioning the box's owner."""
        policy = self._policy(job.project)
        audit.record(
            self.session,
            None,
            action,
            project=job.project,
            payload={
                "job_id": str(job.id),
                "job_name": job.name,
                "owner_id": str(job.submitter_id),
                "destroy_after_hours": policy.box_destroy_hours,
                "workspace_name": job.workspace.name if job.workspace is not None else None,
                **details,
            },
        )

    def _watch_stopped(
        self,
        row: ComputeInstance,
        job: ComputeJob,
        seen: Instance,
        policy: ComputePolicy,
        *,
        previously_seen: datetime | None,
    ) -> None:
        if row.start_requested_at is None:
            # Stopped and not resuming: it holds only its disk, so the project's other jobs can use the rest.
            job.hold_cents = min(
                job.hold_cents,
                compute_jobs.stopped_box_hold_cents(job, row, destroy_hours=policy.box_destroy_hours),
            )
        if row.start_requested_at is not None:
            if seen.phase is Phase.RUNNING:
                if self._ended_meanwhile(row, job):
                    return
                row.state = ComputeInstanceState.RUNNING
                row.entered_running_at = self.now
                row.run_seconds = 0  # a resumed box starts a new run
                row.start_requested_at = None
                row.stopped_at = None
                job.state = ComputeJobState.RUNNING
                job.state_reason = None
                _event(self.session, job, "resumed", "The box is running again.", now=self.now, instance=row)
            elif self.now - row.start_requested_at >= timedelta(minutes=policy.box_resume_timeout_minutes):
                # Vast keeps trying while the instance's intended state is running; take that back.
                self.client.stop_instance(row.provider_instance_id)
                row.start_requested_at = None
                synced = row.last_synced_at.strftime("%Y-%m-%d %H:%M UTC") if row.last_synced_at else "never"
                job.state_reason = (
                    "Couldn't resume: the machine's GPU is taken. Start it elsewhere from the workspace saved at "
                    f"{synced}, or try again later."
                )
                _event(self.session, job, "resume_blocked", job.state_reason, now=self.now, instance=row)
            else:
                self.client.start_instance(row.provider_instance_id)
            return
        if seen.phase is Phase.RUNNING and not seen.stopping:
            # Running and meant to be, without Krater starting it: a member can start their own instance with the
            # container's key. (Right after Krater's own stop, Vast still reports `running` for a while, but it
            # reports `stopping` too: that's lag, not a restart.)
            # Bill it at the full rate for the time since Krater last looked, and stop it again.
            if previously_seen is not None:
                extra = round(row.gpu_microusd * (self.now - previously_seen).total_seconds() / 3600)
                row.accrued_microusd += extra
            self.client.stop_instance(row.provider_instance_id)
            _event(
                self.session,
                job,
                "unexpected_start",
                "The stopped box was started outside Krater; stopped it again.",
                now=self.now,
                instance=row,
            )
            return
        hours = policy.box_destroy_hours
        destroy_at = boxes.destroy_at(self.session, row, hours, now=self.now)
        if destroy_at is None:
            return
        warned = boxes.destroy_warned_at(self.session, row) is not None
        if self.now < row.stopped_at + timedelta(hours=hours) - boxes.DESTROY_WARNING:
            if warned:
                self._take_back_destroy_warning(row, "the time that a stopped box is kept is longer now")
            return
        if not warned:
            _event(
                self.session,
                job,
                boxes.DESTROY_SOON,
                "This stopped box will be destroyed in about an hour unless it's resumed.",
                now=self.now,
                instance=row,
            )
            self._box_notice(compute_jobs.AUDIT_BOX_DESTROY_SOON, job, destroy_at=destroy_at.isoformat())
        elif self.now >= destroy_at:
            if self._ended_meanwhile(row, job):
                return
            # A resume or a move that landed since this pass read the machine leaves the job's state as it was.
            self.session.refresh(row, ["start_requested_at", "destroy_requested_at"])
            if row.start_requested_at is not None or row.destroy_requested_at is not None:
                return
            stopped_hours = (self.now - row.stopped_at) // timedelta(hours=1)
            _finish(
                job,
                ComputeJobState.CANCELLED,
                f"Destroyed after {stopped_hours} hour{'' if stopped_hours == 1 else 's'} stopped: its machine and "
                "disk are gone; its saved /workspace stays in its workspace.",
                now=self.now,
            )
            self._destroy(row, "stopped too long")
            self._box_notice(compute_jobs.AUDIT_BOX_DESTROYED, job, stopped_hours=stopped_hours)

    def _account_has_ssh_keys(self) -> bool:
        """Checked once per pass: any SSH key on the Vast account may be installed in every instance, which would let
        its holder into every member's box. Krater refuses to start boxes while there are any."""
        if self._ssh_keys_on_account is None:
            try:
                self._ssh_keys_on_account = bool(self.client.list_ssh_keys())
            except ProviderError:
                # Can't tell: refuse boxes this pass, but keep starting jobs.
                logger.warning("krater.compute: could not check the Vast account's SSH keys; no boxes this pass")
                self._ssh_keys_on_account = True
        return self._ssh_keys_on_account

    def _requeue_orphans(self) -> None:
        """A starting, running or paused job none of whose machines may still exist goes back in the queue, so a
        missed step (a destroy confirmed only on a later pass, say) can't leave it holding budget with nothing
        running. A stopped box is left alone: its member chose to stop it."""
        live = sa.select(ComputeInstance.job_id).where(
            ComputeInstance.state.not_in([ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED])
        )
        stmt = sa.select(ComputeJob).where(
            ComputeJob.state.in_([ComputeJobState.STARTING, ComputeJobState.RUNNING, ComputeJobState.PAUSED]),
            ComputeJob.id.not_in(live),
        )
        for job in list(self.session.scalars(stmt)):
            if not self._still_active(job, ComputeJobState.STARTING, ComputeJobState.RUNNING, ComputeJobState.PAUSED):
                continue  # cancelled since this pass read it
            logger.warning("krater.compute: job %s was %s with no machine; requeued", job.id, job.state.value)
            last = max(job.instances, key=lambda row: row.attempt, default=None)
            if last is not None and last.destroy_reason == image_copy.COPY_REFUSED:
                # `_give_up_on_pull`, whose destroy was confirmed only now.
                _event(self.session, job, "requeued", COPY_REFUSED_WAIT, now=self.now)
                _requeue_in_place(self.session, job, COPY_REFUSED_WAIT, now=self.now)
                continue
            _event(self.session, job, "requeued", "Its machine is gone; waiting for another offer.", now=self.now)
            _requeue(
                self.session,
                job,
                "Its machine is gone. Waiting for another offer; it resumes from its last checkpoint.",
                now=self.now,
            )
        self.session.commit()

    def _why_moved(self, job: ComputeJob) -> str:
        """Why `job` lost its last machine, as members read it."""
        last = max(job.instances, key=lambda one: one.attempt, default=None)
        title = self.provider.title
        if last is not None and last.destroy_reason == MADE_ROOM and job.model is not None and not job.model.ready:
            return MODEL_LATE
        return {
            MOVED_BY_MEMBER: "Moved, as asked",
            HALTED: "Its machine was stopped with all compute",
            ENDED_BY_PROVIDER: f"{title} ended its machine",
            PRICE_OVER_MAX: "Its machine's price rose over the job's max",
            FETCH_TOO_SLOW: "The image download took too long",
            UNAVAILABLE: f"{title} had no machine to give",
            MADE_ROOM: "Its machine was needed for a cluster",
            NEEDED_ELSEWHERE: "Its machine was needed elsewhere",
            moves.MOVED: "Moving to another machine",
            clusters.MACHINE_LOST: "Its machine was lost",
            clusters.SITE_QUIET: "Krater couldn't reach its machines",
        }.get(last.destroy_reason if last is not None else None, "Moved: paused too long")

    def _requeue_moved(self, job: ComputeJob) -> None:
        # A member may have cancelled the job, or a budget stop ended it, since this pass loaded it: never revive it.
        if not self._still_active(job):
            return
        last = max(job.instances, key=lambda one: one.attempt, default=None)
        moving = last is not None and last.destroy_reason == moves.MOVED
        made_room = moving or (last is not None and last.destroy_reason == MADE_ROOM)
        hold_cents = job.hold_cents
        if made_room:
            job.made_room_at = self.now
        (_requeue_in_place if made_room else _requeue)(
            self.session,
            job,
            f"{self._why_moved(job)}. Waiting for another offer; it resumes from its last checkpoint.",
            now=self.now,
        )
        if moving:
            job.hold_cents = hold_cents  # between two machines it keeps its budget (`moves._start`)

    def _move_if_free_elsewhere(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        """A held job (a limit order) stays on its paused machine, which keeps the job's state on its disk, until
        either Vast resumes it or another machine is free at or under the job's target (its limit, for a limit order),
        which is what a requeued job starts at: only then does it move. Moving with nothing to move to would throw that
        disk away and leave the job waiting in the queue anyway."""
        rental_type: RentalType = "bid" if job.interruptible else "ondemand"
        cap = hourly_cap_cents(job.project, self.settings) * MICROUSD_PER_CENT
        limit = min(job.target_microusd, cap)
        try:
            searched = self._offers_for(job, rental_type=rental_type, limit=limit, policy=policy)
        except ProviderSearchQuotaError as exc:
            job.state_reason = _quota_reason(exc.reset_at, self.provider.title)
            return
        if searched is None:
            return
        _, found = searched
        choice = offers.choose(
            [offer for offer in found if offer.machine_id != row.provider_machine_id],
            rental_type=rental_type,
            disk_gb=job.disk_gb,
            margin_percent=self._bid_margin(policy),
            limit_microusd=limit,
            max_microusd=limit,
            several_models=_several_models(job),
            transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
            transfer=_transfer(job),
        )
        paused_minutes = int((self.now - row.paused_since).total_seconds() // 60)
        if choice is None:
            job.state_reason = (
                f"Paused for {paused_minutes} minutes (almost always outbid). Keeping this machine, with the job's "
                f"state on its disk, "
                f"until its bid of up to {_dollars(job.max_microusd)} wins again or another machine is free at or "
                f"under {_dollars(limit)}."
            )
            return
        _event(
            self.session,
            job,
            "moving",
            f"Moving: a machine is free at {_dollars(choice.full_microusd)} after {paused_minutes} minutes outbid.",
            now=self.now,
            instance=row,
        )
        if self._destroy(row, f"outbid for {paused_minutes} minutes; a machine is free elsewhere"):
            self._requeue_moved(job)

    def _raise_bid(self, row: ComputeInstance, job: ComputeJob, policy: ComputePolicy) -> None:
        if not self.provider.capabilities.bids:
            return
        max_gpu = job.max_microusd - row.disk_microusd
        if row.gpu_microusd >= max_gpu:
            return
        step = max(1, row.gpu_microusd * max(policy.bid_margin_percent, 1) // 100)
        new_gpu = min(row.gpu_microusd + step, max_gpu)
        new_bid = microusd_to_usd(new_gpu).quantize(offers.BID_QUANTUM, rounding=ROUND_FLOOR)
        if usd_to_microusd(new_bid) <= row.gpu_microusd:
            return  # rounded down to the bid it has: it is at the max already
        self.client.change_bid(row.provider_instance_id, new_bid)
        _event(
            self.session,
            job,
            "bid_raised",
            f"Raised the bid to ${new_bid}/h.",
            now=self.now,
            instance=row,
            old_gpu_microusd=row.gpu_microusd,
            new_gpu_microusd=usd_to_microusd(new_bid),
        )
        row.gpu_microusd = usd_to_microusd(new_bid)

    # -- 5. Start queued jobs --------------------------------------------------------------------------

    def _start_queued(self) -> None:
        # Only this provider's jobs: another provider's are its own pass's to start.
        stmt = (
            sa.select(ComputeJob)
            .where(ComputeJob.state == ComputeJobState.QUEUED, ComputeJob.provider == self.provider.name)
            .where(~moves.has_open())  # between two machines: `moves.go_on` starts it
            # Jobs that waited for one image import all got its end as `queued_at`; `created_at` then decides.
            .order_by(*queue_priority.order())
        )
        if self.only_clusters:
            stmt = stmt.where(ComputeJob.cluster_id.is_not(None))
        taken = self.taken
        tried: set[uuid.UUID] = set()  # a cluster has a row for each machine, and is tried at the first
        self.session.commit()  # so that a rollback below undoes one job's start and nothing before it
        try:
            for job_id, job in [(job.id, job) for job in self.session.scalars(stmt)]:
                if job.cluster_id is not None:
                    if job.cluster_id in tried:
                        continue
                    tried.add(job.cluster_id)
                try:
                    try:
                        self._check_stored(job)
                        for _ in range(RENT_TRIES):
                            if job.cluster_id is not None:
                                stop = cluster_schedule.start(self, job.cluster_id, taken)
                                break
                            stop = self._start_one(job, taken)
                            if stop or not self._offer_was_gone(job):
                                break
                    except ProviderSearchQuotaError as exc:
                        logger.warning("krater.compute: %s; not searching until then", exc)
                        job.state_reason = _quota_reason(exc.reset_at, self.provider.title)
                        stop = True
                    except ProviderError as exc:
                        logger.exception("krater.compute: starting job %s failed", job_id)
                        self._note_error(f"starting job {job_id}", exc)
                        # A refusal is about this job's request, so the jobs behind it still get their turn. Refused
                        # credentials, or no answer, would fail for every job.
                        stop = not isinstance(exc, ProviderRequestFailedError) or exc.status_code in (401, 403)
                        if not stop:
                            job.state_reason = (
                                f"Waiting: {self.provider.title} refused Krater's request for this job. Krater keeps "
                                "trying, and an admin has been told."
                            )
                    self.session.commit()
                except Exception as exc:
                    # Something about this job, so the next one gets its turn. A machine already asked for isn't lost:
                    # `_rent` commits its row first, and the next pass finds it by its label (`_settle_creates`).
                    self.session.rollback()
                    logger.exception("krater.compute: starting job %s failed", job_id)
                    self._note_error(f"starting job {job_id}", exc)
                    continue
                if stop:
                    return
        finally:
            for key in self._searched:
                self.pacer.searched(key, now=self.now, rented=key in self._rented_from)
            self.pacer.forget_old(self.now)

    def _back_in_queue(self, job: ComputeJob, reason: str) -> None:
        """Queue `job` again after a rental that made nothing, in its old place and with its wait: it never ran. Not
        when a member cancelled it while the provider was being asked."""
        if self._still_active(job, ComputeJobState.STARTING):
            _requeue_in_place(self.session, job, reason, now=self.now)

    def _offer_was_gone(self, job: ComputeJob) -> bool:
        """Whether `job`'s last rental, in this pass, was refused because the offer can't be rented now: its machine is
        out of the next choice (`_bad_machines`), and nothing was made, so the next offer can be tried at once."""
        if job.state is not ComputeJobState.QUEUED:
            return False
        self.session.flush()  # the refusal isn't written yet, and Krater's sessions don't autoflush
        stmt = (
            sa.select(ComputeInstance.destroy_reason, ComputeInstance.created_at)
            .where(ComputeInstance.job_id == job.id)
            .order_by(ComputeInstance.attempt.desc())
            .limit(1)
        )
        last = self.session.execute(stmt).first()
        return last is not None and last.destroy_reason == UNAVAILABLE and last.created_at == self.now

    def ask_weave(self, project: Project) -> None:
        """Ask now what `may_start` needs to know of Weave, before the caller locks a row that others wait for."""
        if project.status in LAUNCHABLE_STATUSES and project.funding_hold is None:
            self._held_for_verification(project)

    def _held_for_verification(self, project: Project) -> str | None:
        """Why `project`'s queued jobs can't rent yet, or `None` once Weave has cleared every team member
        (`krater.services.clearance`). Asked fresh once per project per pass, before any search: a held job spends
        none of the provider's search quota. Weave down holds it too; Krater never guesses."""
        if project.id not in self._held:
            try:
                pending = clearance.members_not_cleared(self.session, self.weave_client, project, fresh=True)
            except WeaveUnavailableError:
                self._held[project.id] = "Waiting: Krater couldn't reach Weave to check the team is verified."
            else:
                self._held[project.id] = (
                    "Waiting until every team member is verified in Weave: "
                    + "; ".join(f"{member.label}: {member.reason}" for member in pending)
                    + "."
                    if pending
                    else None
                )
        return self._held[project.id]

    def _check_stored(self, job: ComputeJob) -> None:
        """Before `job` runs a ready image, whether that image is still in the storage: if it is really gone, the
        import worker makes it again, and the job waits. Storage that doesn't answer says nothing about the image, and
        isn't asked again in this pass. No lock is held while Krater waits for the storage. Krater can't make a file
        built from a team's definition file again: a job on a lost one fails before a machine is rented."""
        row = sif.source(job) or (job.image_copy if self._runs_copy(job) else None)
        if self.image_store is None or row is None or not row.ready or row.id in self._stored:
            return
        key = row.sif_key if sif.own(job) is not None else image_copy.stored_key(row)
        self.session.commit()
        try:
            found = within(STORED_CHECK_SECONDS, lambda: self.image_store.head(key))
        except (StorageError, TimeoutError) as exc:
            logger.warning("krater.compute: couldn't check that an image is stored (%s)", type(exc).__name__)
            self.image_store = None
            return
        if found is not None:
            self._stored.add(row.id)
        elif sif.own(job) is not None:
            self._fail_lost_sif(job, row)
        else:
            image_import.rebuild_lost(self.session, row, now=self.now)

    def _fail_lost_sif(self, job: ComputeJob, own: sif.OwnSif) -> None:
        if not self._still_active(job, ComputeJobState.QUEUED):
            return  # cancelled while Krater asked the storage
        logger.warning("krater.compute: %s is gone from the storage", own)
        if isinstance(own, DefinitionBuild):
            reason = (
                f"The file built from version {own.definition.version} of the definition file is not in Krater's "
                "storage any more. Ask an admin to build that version again, then submit the job again."
            )
            self._fail_queued(job, "definition_file_lost", reason, build_id=str(own.id))
        else:
            reason = f"The uploaded SIF {own.name} is not in Krater's storage any more. Upload it again."
            self._fail_queued(job, "sif_upload_lost", reason, sif_upload_id=str(own.id))
        self.session.commit()  # `_start_one` reads the job again

    def _copy_ready(self, job: ComputeJob) -> bool:
        """Whether Patchwork's copy of the job's image is ready (`krater.compute.image_copy`): with image imports on,
        no machine pulls the member's own image. A job queued without a copy (before imports were turned on, or from a
        shell) gets one here."""
        if job.image_copy is None:
            digest = self._digest(job.image)
            if digest is None:
                self._wait_for_digest(job)
                return False
            job.image_lookup_failures = 0
            job.image_copy = image_copy.request(self.session, job.project_id, job.image, digest, now=self.now)
        if not job.image_copy.ready:
            self._wait_for_import(job, job.image_copy)
            return False
        return True

    def _wait_for_digest(self, job: ComputeJob) -> None:
        """The registry didn't say which image the job names. If it refused for good, the job fails now. If it doesn't
        answer, the job fails after its max wait (`DIGEST_WAIT_MINUTES` at least), counted from the first time, but not
        before `DIGEST_LOOKUPS` passes asked in vain: it may have been held for something else meanwhile."""
        job.image_lookup_failures += 1
        refused = self._unavailable.get(job.image)
        since = self.session.scalar(
            sa.select(sa.func.min(ComputeEvent.at)).where(
                ComputeEvent.job_id == job.id, ComputeEvent.kind == "image_lookup_failed"
            )
        )
        minutes = max(job.max_wait_minutes, DIGEST_WAIT_MINUTES)
        early = since is None or self.now - since < timedelta(minutes=minutes)
        if refused is None and (early or job.image_lookup_failures < DIGEST_LOOKUPS):
            job.state_reason = "Waiting: Krater couldn't look up its image in the registry. It tries again soon."
            if since is None:
                _event(self.session, job, "image_lookup_failed", job.state_reason, now=self.now)
            return
        reason = refused or f"The image's registry didn't answer Krater for {_span(minutes)}."
        _finish(job, ComputeJobState.FAILED, reason, now=self.now)
        _event(self.session, job, "image_import_failed", reason, now=self.now)

    def _wait_for_import(self, job: ComputeJob, row: ImageImport | ImageCopy) -> None:
        """Before any search: a job whose SIF Krater is still building waits, and one whose build failed fails, since
        its provider's machines run nothing else. The same for a job that runs Patchwork's copy (`_copy_ready`)."""
        if row.state == IMPORT_FAILED or not self.settings.compute_image_imports:
            scan = image_scan.find(self.session, row) if self.settings.compute_image_scans else None
            blocked = image_scan.refusal(scan) if scan is not None else None
            if row.state == IMPORT_FAILED and blocked is not None:
                reason = blocked
            elif row.state == IMPORT_FAILED and (row.error or "").startswith(image_scan.VULNERABLE):
                # Since then an admin allowed it, or `KRATER_COMPUTE_IMAGE_SCANS_BLOCK_FIXABLE` was turned off.
                reason = "A scan blocked the image, but it doesn't any more. Submit the job again."
            elif row.state == IMPORT_FAILED and row.no_room:
                reason = f"The image is too big for Krater. {row.error}"
            elif row.state == IMPORT_FAILED and row.error == image_copy.NOT_PULLED:
                reason = (
                    f"{image_copy.MAX_REFUSALS} machines in a row couldn't get the image from Krater. That is Krater's "
                    "fault, not the image's, and an admin has been told. Submit the job again: Krater then makes a "
                    "new copy of the image."
                )
            elif row.state == IMPORT_FAILED and isinstance(row, ImageCopy):
                reason = "Krater couldn't make its private copy of the image. An admin has been told."
            elif row.state == IMPORT_FAILED:
                # The import's own error stays with admins: a tool's output can name internal hosts.
                reason = "Krater couldn't build its image for this provider. An admin has been told."
            else:  # turned off since the job was queued: no SIF will come
                reason = f"{self.provider.title} runs only Apptainer images, and Krater doesn't build them here."
            _finish(job, ComputeJobState.FAILED, reason, now=self.now)
            _event(self.session, job, "image_import_failed", reason, now=self.now, import_id=str(row.id))
            return
        if row.no_room:
            job.state_reason = "Waiting: Krater's storage is too full for its image. An admin has been told."
        elif isinstance(row, ImageCopy):
            job.state_reason = "Waiting: Krater is making its private copy of the image."
        else:
            job.state_reason = "Waiting: Krater is building its image for this provider."

    def _wait_for_model(self, job: ComputeJob, model: StoredModel) -> None:
        """Before any search: the job's model isn't stored yet (`krater.compute.model_fetch`), or can't be."""
        if model.state == MODEL_FAILED:
            reason = job_models.failed(model)
            _finish(job, ComputeJobState.FAILED, reason, now=self.now)
            _event(self.session, job, "model_failed", reason, now=self.now, model_id=str(model.id))
            return
        if model.state == MODEL_REMOVED:  # it made room between two jobs
            model.state = MODEL_PENDING
        job.state_reason = job_models.waiting(model)

    def _plan(self, job: ComputeJob) -> tuple[RentalType, int] | None:
        """(rental type, price limit) for this pass, after any escalation. `None` cancels the job."""
        rental_type: RentalType = "bid" if job.interruptible else "ondemand"
        limit = job.target_microusd
        if job.model is not None and not job.model.ready:
            return rental_type, limit  # its max wait begins once the model is there (`model_fetch.run_next`)
        if job.made_room_at is not None:
            return rental_type, limit  # it had a machine and gave it up for Krater: its max wait can't end it
        if self.now - job.queued_at >= timedelta(minutes=job.max_wait_minutes):
            match job.on_max_wait:
                case ComputeEscalation.CANCEL:
                    return None
                case ComputeEscalation.RAISE_BID:
                    limit = job.max_microusd
                case ComputeEscalation.ON_DEMAND:
                    rental_type, limit = "ondemand", job.max_microusd
                case ComputeEscalation.KEEP_WAITING:
                    pass
        return rental_type, limit

    def _still_active(self, job: ComputeJob, *states: ComputeJobState) -> bool:
        """Re-read `job` under a row lock, and whether it is still active (in one of `states`, if given). The pass
        works from rows it loaded earlier (`expire_on_commit=False`), and a member's cancel may have landed since:
        writing to the stale row would overwrite it. The lock holds until this job's commit, so a cancel waits."""
        self.session.flush()  # Krater's sessions don't autoflush, and the re-read would drop what isn't written yet
        self.session.refresh(job, with_for_update=True)
        return job.state in states if states else job.is_active

    def _ended_meanwhile(self, row: ComputeInstance, job: ComputeJob) -> bool:
        """Whether `job` ended since this pass read it (its runner reported the end, or a member cancelled it): then
        its machine goes, and what the job says about its end stays. Asked before each write of a state."""
        if self._still_active(job):
            return False
        self._destroy(row, f"job {job.state.value}")
        return True

    def may_start(self, job: ComputeJob) -> bool:
        """Whether anything but a machine keeps `job` from starting. If so, its reason says what, or it has ended."""
        if not self._still_active(job, ComputeJobState.QUEUED):
            return False  # cancelled since this pass listed the queue
        project = job.project
        if project.status not in LAUNCHABLE_STATUSES:
            _finish(job, ComputeJobState.CANCELLED, f"The project is {project.status.value}.", now=self.now)
            _event(self.session, job, "cancelled", "Cancelled: the project can't launch any more.", now=self.now)
            return False
        if project.funding_hold is not None:
            # Queued before an admin set the hold (`krater.services.funding_holds`): it starts once the hold is cleared.
            job.state_reason = f"Waiting: the project is {funding_holds.LABELS[project.funding_hold].lower()}."
            return False
        held = self._held_for_verification(project)
        if held is not None:
            job.state_reason = held
            return False  # it stays queued and starts once Weave clears the team
        if job.image_import is not None and not job.image_import.ready:
            self._wait_for_import(job, job.image_import)
            return False
        if job.model is not None and not job.model.ready and not self._starts_early(job):
            self._wait_for_model(job, job.model)
            return False
        if self._own_sif_refused(job):
            return False
        if sif.source(job) is None and self.settings.compute_image_imports and not self._copy_ready(job):
            return False
        if self._scan_refused(job):
            return False
        # An admin limits the machines of a cluster by its provider's setting, not here.
        limit_machines = self._policy(project).max_machines
        in_use = compute_jobs.machines_in_use(self.session, project) + moves.places_kept(self.session, job)
        if job.cluster_id is None and in_use >= limit_machines:
            # Before any search: a job that can't rent spends none of the provider's search quota.
            job.state_reason = (
                f"Waiting: the project has {in_use} machines at once, its limit. It starts when one of them ends."
            )
            return False
        concurrent = self._concurrent_short(job)
        if concurrent is not None:
            job.state_reason = concurrent
            return False
        pulls = self._pulls_short(job) if self._runs_copy(job) else None
        if pulls is not None:
            job.state_reason = pulls
            job.held_since = job.held_since or self.now
            return False
        if job.held_since is not None:
            # Its max wait is for offers, and it couldn't look for one (as when a halt ends, `compute_halt.end_halt`).
            job.queued_at = min(job.queued_at + (self.now - job.held_since), self.now)
            job.held_since = None
        return True

    def _start_one(self, job: ComputeJob, taken: set[str]) -> bool:
        """Try to rent for `job`. Returns `True` when the pass should stop starting jobs (Vast unreachable)."""
        if not self.may_start(job):
            return False
        project = job.project
        fixed = provider_settings.machine_rate(self.session, self.provider.name)
        if fixed is not None:
            # An admin may have changed the price since the job was queued: at the old one it might never start.
            job.target_microusd = job.max_microusd = fixed
        plan = self._plan(job)
        if plan is None:
            market.record_wait(
                self.session,
                job,
                now=self.now,
                outcome="cancelled",
                rental_type="bid" if job.interruptible else "ondemand",
                limit_microusd=job.max_microusd,
            )
            _finish(
                job,
                ComputeJobState.CANCELLED,
                f"No machine was free within {_span(job.max_wait_minutes)}."
                if fixed is not None
                else f"No offer met the {'limit' if job.is_limit_order else 'target'} within "
                f"{_span(job.max_wait_minutes)}.",
                now=self.now,
            )
            _event(self.session, job, "cancelled", "Cancelled after its max wait, as chosen.", now=self.now)
            return False
        rental_type, limit = plan
        cap_microusd = hourly_cap_cents(project, self.settings) * MICROUSD_PER_CENT
        limit = min(limit, cap_microusd)
        policy = self._policy(project)

        searched = self._offers_for(job, rental_type=rental_type, limit=limit, policy=policy)
        if searched is None:
            return False  # paced, or out of quota: it keeps its reason
        pace_key, found = searched
        if rental_type == "bid" and not self.provider.machine_is_host:
            found = interruptions.rate(self.session, self.provider.name, found, now=self.now)
        never_started = (HOST_FAILED, RUNNER_NOT_STARTED, image_copy.COPY_REFUSED)
        failed = self._failed_machines(job, *never_started, cleared=True) | self._bad_machines()
        if failed:
            found = [offer for offer in found if offer.machine_id not in failed]
        found = moves.allowed(self, job, found)
        if self.held_machines:
            runtime = timedelta(minutes=smoke.runtime_cap_minutes(job))
            found = [
                offer
                for offer in found
                if offer.machine_id not in self.held_machines
                or cluster_plan.may_use_held(runtime, self.held_machines[offer.machine_id], now=self.now)
            ]
        digest, _ = self._image_for(job)
        if (own := sif.own(job)) is not None:
            transfer = _transfer(job, own.sif_bytes)
        else:
            image_bytes = market.image_bytes(self.session, self.registry, job.image, digest, now=self.now)
            transfer = _transfer(job, image_bytes)
        choice = None
        for pool in self._by_preference(job, found):
            choice = offers.choose(
                pool,
                rental_type=rental_type,
                disk_gb=job.disk_gb,
                margin_percent=self._bid_margin(policy),
                limit_microusd=limit,
                max_microusd=min(job.max_microusd, cap_microusd),
                several_models=_several_models(job),
                exclude=taken,
                transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
                transfer=transfer,
            )
            if choice is not None:
                break
        if choice is None and fixed is not None:
            job.state_reason = "Waiting for a free machine."
            if self.provider.clusters:  # it knows its machines
                query = self._query_for(job, rental_type=rental_type, limit=limit, policy=policy)
                job.state_reason += self.client.without_room(query, cluster=False).words(job.disk_gb)
                self.lacks_machines = True
                # One that got a job in this pass may have room left: the next pass knows. A job that a person moves
                # (`moves`) still runs, or is only tried here: it takes none back.
                if self.attempt is None and not any(offer.id in taken for offer in found):
                    self.client.recall_for(query, skip=failed | set(self.held_machines), promised=self.promised)
            return False
        if choice is None:
            low = offers.cheapest(
                [o for o in found if o.id not in taken],
                rental_type=rental_type,
                disk_gb=job.disk_gb,
                margin_percent=self._bid_margin(policy),
                transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
            )
            kind = "a bid" if rental_type == "bid" else "an on-demand"
            job.state_reason = f"Waiting for {kind} offer at or under {_dollars(limit)}" + (
                f" (cheapest now {_dollars(low)})." if low is not None else " (none right now; see the price history)."
            )
            return False

        if self.free:
            # Nothing is billed, so nothing is held: the provider's per-project limit on jobs at once rations it.
            self._rented_from.add(pace_key)
            return self._rent(
                job, choice, hold_cents=0, taken=taken, image_bytes=transfer.image_bytes or None, limit_microusd=limit
            )

        short = self._credit_short(choice)
        if short is not None:
            job.state_reason = short
            return False

        # Budget: under the project's row lock, so two jobs can't hold the same dollars.
        self.session.execute(sa.select(Project.id).where(Project.id == project.id).with_for_update())
        available = budget.remaining_cents(self.session, project) - self._held_cents(project, exclude=job)
        # Before the first hour: the image pull, the inputs and the data the member expects to bring in, at this host's
        # price.
        upfront_microusd = (
            transfer.image_microusd(choice.offer)
            + transfer.in_gb * choice.offer.transfer_in_microusd_per_gb
            + offers.bytes_cost_microusd(transfer.inputs_bytes, choice.offer.transfer_in_microusd_per_gb)
        )
        hour_cents = spend.ceil_div(choice.full_microusd + upfront_microusd, MICROUSD_PER_CENT)
        if available < hour_cents:
            data = (
                f" plus ${spend.ceil_div(upfront_microusd, MICROUSD_PER_CENT) / 100:.2f} of data"
                if upfront_microusd
                else ""
            )
            job.state_reason = (
                f"Waiting for budget: one hour at {_dollars(choice.full_microusd)}{data} needs "
                f"${hour_cents / 100:.2f}, ${max(available, 0) / 100:.2f} is free."
            )
            return False
        run_cents = spend.ceil_div(
            choice.full_microusd * smoke.runtime_cap_minutes(job) + 60 * transfer.cost_microusd(choice.offer),
            60 * MICROUSD_PER_CENT,
        )
        self._rented_from.add(pace_key)
        return self._rent(
            job,
            choice,
            hold_cents=min(run_cents, available),
            taken=taken,
            image_bytes=transfer.image_bytes or None,
            limit_microusd=limit,
        )

    def _bid_margin(self, policy: ComputePolicy) -> int | None:
        """The margin over an interruptible offer's price: only where Krater bids (Vast). `None` where the provider sets
        its own price (a cloud's spot price, partner compute's fixed one): it is counted at exactly that price."""
        return policy.bid_margin_percent if self.provider.capabilities.bids else None

    def _own_sif_refused(self, job: ComputeJob, *, lock: bool = False) -> bool:
        """Fail a job on the team's own SIF that could run when it was queued (`definition_files.build_for_job`,
        `sif_upload.for_job`) and can't any more, or whose file Krater deleted. With `lock`, who takes that back waits
        until this job is committed as started, and then sees it. The project's lock comes first, as in
        `definition_build.lock_project`."""
        own = sif.own(job)
        if own is None:
            return False
        if lock:
            self.session.execute(sa.select(Project.id).where(Project.id == job.project_id).with_for_update())
        if isinstance(own, DefinitionBuild):
            return self._definition_refused(job, own, lock=lock)
        reason = sif_upload.why_off(self.session, job.project_id, self.settings)
        self.session.refresh(own)
        if reason is None and own.ready:
            return False
        if reason is None:
            self._fail_lost_sif(job, own)
        else:
            self._fail_queued(job, "sif_uploads_off", reason, sif_upload_id=str(own.id))
        return True

    def _fail_queued(self, job: ComputeJob, kind: str, reason: str, **payload: str) -> None:
        _finish(job, ComputeJobState.FAILED, reason, now=self.now)
        _event(self.session, job, kind, reason, now=self.now, **payload)

    def _definition_refused(self, job: ComputeJob, build: DefinitionBuild, *, lock: bool) -> bool:
        self.session.refresh(build.definition, with_for_update={"read": True} if lock else None)
        self.session.refresh(build)
        if build.definition.approved and self.settings.compute_definition_files:
            if build.ready:
                return False
            self._fail_lost_sif(job, build)  # deleted with its finished project (`image_cleanup.release`)
            return True
        reason = f"Version {build.definition.version} of the definition file isn't approved to run any more."
        self._fail_queued(job, "definition_not_approved", reason, build_id=str(build.id))
        return True

    def _scan_refused(self, job: ComputeJob, *, lock: bool = False) -> bool:
        """Whether the scan of `job`'s image (`krater.compute.image_scan`) lets it start on no machine: a job on a
        blocked image fails, and one whose image isn't scanned yet, or not signed (`image_signing.missing`), waits.
        Asked for every new machine, so a job that lost its machine doesn't get another once a later scan blocked its
        image. `lock` as in `_own_sif_refused`."""
        image = image_scan.image_of(job)
        if not self.settings.compute_image_scans or image is None:
            return False
        if isinstance(image, ImageImport) and image_signing.missing(image, self.settings):
            # From before signing was on, or of a key that doesn't count any more. The stored file isn't signed as it
            # is: only the database says that Krater built it.
            job.state_reason = "Waiting: Krater is building its image again, to sign it."
            job.held_since = job.held_since or self.now
            self._build_again(image, "It has no signature that counts.")
            return True
        if lock:
            self.session.execute(sa.select(Project.id).where(Project.id == job.project_id).with_for_update())
        scan = image_scan.find(self.session, image, lock=lock)
        reason, kind = image_scan.refusal(scan) if scan is not None else None, "image_blocked"
        scanned = image_scan.done_at(scan, image) is not None
        if reason is None and scanned and not image_signing.missing(image, self.settings):
            return False
        doing = "sign" if scanned else "scan"
        if reason is None and scan is not None and scan.gave_up:
            reason, kind = f"Krater couldn't {doing} its image. An admin has been told.", f"image_{doing}_failed"
        if reason is None:
            if scan is not None and scan.no_room:
                waits_for = f"Krater's import worker has no disk room to {doing} its image. An admin has been told."
            elif scanned:
                waits_for = "Krater is signing its image."
            else:
                waits_for = "Krater is scanning its image for secrets and known vulnerabilities."
            job.state_reason = f"Waiting: {waits_for}"
            job.held_since = job.held_since or self.now  # its max wait is for offers
            return True
        _finish(job, ComputeJobState.FAILED, reason, now=self.now)
        _event(self.session, job, kind, reason, now=self.now)
        return True

    @property
    def free(self) -> bool:
        """Whether this provider bills nothing (`ProviderInfo.funding == "free"`)."""
        return self.provider.funding == providers.FUNDING_FREE

    def _concurrent_short(self, job: ComputeJob) -> str | None:
        """Why `job` can't start for the provider's limit on one project's jobs at once
        (`max_concurrent_per_project`, how a provider that bills nothing is rationed), or `None`. No limit set: none
        beyond the project's machines at once."""
        cap = self.provider_settings.max_concurrent_per_project
        if cap is None:
            return None
        one_job = sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id)  # a cluster is one, whatever its machines
        running = self.session.scalar(
            sa.select(sa.func.count(sa.distinct(one_job))).where(
                ComputeJob.project_id == job.project_id,
                ComputeJob.provider == self.provider.name,
                ComputeJob.state.in_(ACTIVE_JOB_STATES),
                one_job != (job.cluster_id or job.id),
            )
        )
        running += moves.places_kept(self.session, job)
        if running < cap:
            return None
        return (
            f"Waiting: the project has {running} {'job' if running == 1 else 'jobs'} on "
            f"{self.provider.title_for(self.session, job.project)} at once, "
            "its limit there. It starts when one of them ends."
        )

    def _org_limits(self) -> compute_settings.OrgLimits:
        if self._org is None:
            self._org = compute_settings.org_limits(self.session)
        return self._org

    def _credit_out(self, *, live: bool = False) -> bool:
        """Whether the provider account has run out of credit, so the provider has stopped every machine and rents
        nothing. Asked of the provider at most once a pass: when `live` (a machine stopped without Krater stopping it),
        or when the last reading says it's out, so a top-up is seen on the next pass. Otherwise the last reading
        decides, and a missing reading or a failed check never counts as out."""
        if self._credit_out_now is not None:
            return self._credit_out_now
        latest = compute_watch.latest_credit(self.session, self.provider.name)
        known_out = latest is not None and latest.credit_microusd <= 0
        if not live and not known_out:
            return False
        try:
            credit = self.client.account_credit()
        except ProviderError:
            logger.exception("krater.compute: reading the account's credit failed")
            credit = None
        if credit is not None:
            compute_watch.record_credit(self.session, self.provider.name, credit, now=self.now)
        self._credit_out_now = known_out if credit is None else credit <= 0
        return self._credit_out_now

    def _drop_for_credit(self, row: ComputeInstance, job: ComputeJob) -> None:
        """A machine the provider stopped before it ever ran, because the account is out of credit: destroy it and
        queue the job again (the queue waits for credit). Unlike a host failure, it doesn't count towards failing
        the job."""
        reason = f"Waiting: the {self.provider.title} account is out of credit. An admin needs to add credit."
        _event(
            self.session,
            job,
            "credit_out",
            f"{self.provider.title} stopped instance {row.provider_instance_id} before it started: the account is out "
            "of credit.",
            now=self.now,
            instance=row,
        )
        if self._destroy(row, "out of credit") and self._still_active(job):
            _requeue(self.session, job, reason, now=self.now)

    def _hold_for_credit(self, row: ComputeInstance, job: ComputeJob) -> None:
        """Keep a machine the provider stopped for lack of credit, with its disk, and start it again once there is
        credit: the restart is asked for (`start_requested_at`), and the pause rules count from the last held pass,
        so the job moves only if its GPU is still taken after that."""
        row.paused_since = self.now
        if row.start_requested_at is None:
            row.start_requested_at = self.now
        reason = (
            f"{self.provider.title} stopped the machine: the account ran out of credit. Krater keeps it, with its "
            "disk, and starts it again once an admin adds credit."
        )
        if job.state_reason != reason:
            job.state_reason = reason

    def _credit_short(self, choice: offers.Choice) -> str | None:
        """Why renting `choice` would eat into the credit reserve, or `None`. Off (0 hours) by default, and without a
        fresh credit reading it never holds anything back: a missing or wrong reading mustn't stop all compute."""
        hours = self._org_limits().credit_reserve_hours
        if hours <= 0:
            return None
        credit = compute_watch.latest_credit(self.session, self.provider.name)
        if credit is None or self.now - credit.observed_at > CREDIT_FRESH:
            return None
        running = self.session.scalars(
            sa.select(ComputeInstance).where(self._ours(), ComputeInstance.state.in_(spend.BILLING_STATES))
        )
        # The provider's own prices: the credit pays those, not the multiplied ones.
        hourly = sum(spend.list_microusd(row, spend.hourly_rate_microusd(row)) for row in running) + (
            pricing.list_microusd(choice.full_microusd, self.provider_settings.price_multiplier_bp)
        )
        if credit.credit_microusd >= hourly * hours:
            return None
        return (
            f"Waiting: the {self.provider.title} account's credit (${credit.credit_microusd / 1_000_000:,.2f}) "
            f"wouldn't cover {hours} hours of Krater's machines with this one. An admin needs to add credit."
        )

    def _offers_for(
        self, job: ComputeJob, *, rental_type: RentalType, limit: int, policy: ComputePolicy
    ) -> tuple[str, list[Offer]] | None:
        """Vast's offers for `job`'s shape under `limit`, and the key its searches are paced by. Each query is sent at
        most once a pass, and only when the pacer says it's due; `None` when it wasn't searched (paced, or Vast's
        daily search quota is used up, which the job's reason then says)."""
        query = self._query_for(job, rental_type=rental_type, limit=limit, policy=policy)
        key = query.cache_key()
        # The price is part of what's paced: an escalated job (a higher limit) searches at once.
        pace_key = f"{key}|{rental_type}|{limit}"
        if key not in self._searches:
            quota = self.client.search_quota
            if quota is not None and quota.exhausted(self.now):
                job.state_reason = _quota_reason(quota.reset_at, self.provider.title)
                return None
            if not self.provider.own_offers and not self.pacer.due(pace_key, now=self.now, quota=quota):
                return None
            # Every price from here on is what the budget pays: the provider's own times its multiplier, or nothing at
            # all for a provider that bills nothing.
            self._searches[key] = [self.budget_offer(offer) for offer in self.client.search_offers(query)]
        self._searched.add(pace_key)
        return pace_key, self._searches[key]

    def _query_for(self, job: ComputeJob, *, rental_type: RentalType, limit: int, policy: ComputePolicy) -> OfferQuery:
        source = sif.source(job)
        query = offers.shape_query(
            rental_type=rental_type,
            gpu_names=tuple(job.gpu_names),
            min_gpu_ram_gb=job.min_gpu_ram_gb,
            num_gpus=job.num_gpus,
            disk_gb=job.disk_gb,
            box=job.kind is ComputeJobKind.BOX,
            reliability_floor=policy.reliability_floor,
            transfer_cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
            limit=SEARCH_LIMIT,
            max_price_microusd=limit,
            min_cuda_major=job.min_cuda_major,
            multiplier_bp=self.provider_settings.price_multiplier_bp,
            min_cpu_cores=job.cpu_cores,
            min_memory_gb=job.memory_gb,
            image_key=source.signed_by if source is not None else None,
            must_verify=source is not None and bool(self.settings.compute_image_signing_keys),
        )
        return sif.on_disk(query, job) if self.provider.clusters else query

    def budget_offer(self, offer: Offer) -> Offer:
        """The provider's offer at what the budget pays for it."""
        if self.free:
            return pricing.free_offer(offer)
        return pricing.budget_offer(offer, self.provider_settings.price_multiplier_bp)

    def _held_cents(self, project: Project, *, exclude: ComputeJob) -> int:
        """Budget other active jobs of `project` still expect to spend."""
        rows = self.session.execute(
            sa.select(ComputeJob.hold_cents, ComputeJob.spend_cents).where(
                ComputeJob.project_id == project.id,
                compute_jobs.HOLDS_BUDGET,
                ComputeJob.id != exclude.id,
            )
        )
        return sum(max(0, hold - spent) for hold, spent in rows)

    def _runs_copy(self, job: ComputeJob) -> bool:
        # Turned off again, a job that has a copy runs the member's image, as every job on a Docker provider does then:
        # Krater's registry is off too. A job with a SIF pulls nothing.
        return self.settings.compute_image_imports and job.image_copy is not None and sif.source(job) is None

    def _pulls_short(self, job: ComputeJob) -> str | None:
        """Why `job`'s machine may not pull from Krater's registry now, or `None`: the registry looks broken, and each
        machine that finds that out costs money, or enough of them share the storage's upload link already. A copy that
        just failed waits twice as long as the others, so that it isn't always the one that tries."""
        pulling = self.session.scalar(
            sa.select(sa.func.count())
            .select_from(ComputeInstance)
            .where(
                # Their login still works (`pull_login.authenticate`), so they may still be pulling.
                ComputeInstance.pull_token_hash.is_not(None),
                ComputeInstance.pull_expires_at > self.now,
                ComputeInstance.runner_starts == 0,
                ComputeInstance.destroy_requested_at.is_(None),
                ComputeInstance.state.not_in([ComputeInstanceState.DESTROYED, ComputeInstanceState.CREATE_FAILED]),
            )
        )
        fault = image_copy.registry_fault(self.session, now=self.now)
        failed = fault is not None and image_copy.refusals(self.session, job.image_copy) > 0
        if fault is not None and (self.now - fault < image_copy.FAULT_PAUSE * (2 if failed else 1) or pulling):
            return (
                "Waiting: machines can't get images from Krater right now. The image itself is fine, and an admin has "
                "been told."
            )
        if pulling >= self.settings.compute_image_max_pulls:
            return "Waiting: other machines are still getting their images from Krater. It starts after them."
        return None

    def _digest(self, image: str) -> str | None:
        """The digest `image` points to now, asked once a pass; None when the registry can't say."""
        if self.registry is None:
            return None
        if image not in self._digests:
            try:
                self._digests[image] = self.registry.resolve_digest(image)
            except RegistryError as exc:
                logger.warning("krater.compute: no digest for %s: %s", image, exc)
                if isinstance(exc, ImageUnavailable):
                    self._unavailable[image] = str(exc)
                self._digests[image] = None
        return self._digests[image]

    def _image_for(self, job: ComputeJob) -> tuple[str | None, str]:
        """(the digest `job.image` points to now, the image to launch). The digest is looked up once per pass per
        image and is None when the registry can't say; then, or with pinning off, the machine gets the tag. A job with
        a SIF (`krater.compute.image_import`) keeps the digest it was queued with, which is the one the SIF has. So
        does one with Patchwork's copy, and its machine gets the copy (`_copy_ready`)."""
        if sif.own(job) is not None:
            return None, job.image  # a label, not an image in a registry
        if job.image_import is not None:
            digest = job.image_import.source_digest
            return digest, parse_reference(job.image).pinned(digest)
        if self._runs_copy(job):
            return job.image_copy.source_digest, image_copy.reference(job.image_copy, self.settings)
        digest = self._digest(job.image)
        if digest is None or not self.settings.compute_pin_image_digest:
            return digest, job.image
        return digest, parse_reference(job.image).pinned(digest)

    def _rent(
        self,
        job: ComputeJob,
        choice: offers.Choice,
        *,
        hold_cents: int,
        taken: set[str],
        image_bytes: int | None = None,
        limit_microusd: int | None = None,
    ) -> bool:
        if moves.only_tried(self, choice):
            return False
        return self.rent_all(
            [(job, choice)], hold_cents=hold_cents, taken=taken, image_bytes=image_bytes, limit_microusd=limit_microusd
        )

    def rent_all(
        self,
        rentals: list[tuple[ComputeJob, offers.Choice]],
        *,
        hold_cents: int,
        taken: set[str],
        image_bytes: int | None = None,
        limit_microusd: int | None = None,
    ) -> bool:
        """Rent a machine for a job, or for each of a cluster's: then all of them or none. `hold_cents` is for each.
        Returns `True` when the pass should stop starting jobs (the provider doesn't answer)."""
        for job, _ in rentals:
            if job.kind is ComputeJobKind.BOX and self._account_has_ssh_keys():
                job.state_reason = (
                    f"Krater doesn't start boxes while the {self.provider.title} account has SSH keys: they may reach "
                    "every machine. "
                    "An admin must remove them."
                )
                return False
            if self._own_sif_refused(job, lock=True):
                return False  # revoked while this pass searched
            if self._scan_refused(job, lock=True):
                return False
        prepared = [
            self._prepare_rental(
                job, choice, hold_cents=hold_cents, image_bytes=image_bytes, limit_microusd=limit_microusd
            )
            for job, choice in rentals
        ]
        taken.update(choice.offer.id for _, choice in rentals)
        # Durable before Vast is called: if the response is lost, the next pass finds the machine by its label.
        self.session.commit()

        rows = [(job, row) for (job, _), (row, _) in zip(rentals, prepared, strict=True)]
        requests = [(choice.offer.id, request) for (_, choice), (_, request) in zip(rentals, prepared, strict=True)]
        try:
            if rentals[0][0].cluster_id is not None:
                given = self.client.create_group(requests)
            else:
                given = [self.client.create_instance(*requests[0])]
        except ProviderUnavailableError as exc:
            if exc.not_done:
                # It never reached the provider, so there's no machine to look for: the job keeps its place.
                for job, row in rows:
                    row.state = ComputeInstanceState.CREATE_FAILED
                    self._back_in_queue(
                        job, f"Waiting: {self.provider.title} isn't answering right now. Krater keeps trying."
                    )
                    _event(self.session, job, "create_not_sent", f"Couldn't rent: {exc}.", now=self.now, instance=row)
                self._note_error(f"renting for job {rows[0][0].id}", exc)
                return True
            for job, row in rows:
                logger.warning(
                    "krater.compute: create for %s unconfirmed; the next pass settles it by label", row.label
                )
                _event(
                    self.session,
                    job,
                    "create_unconfirmed",
                    f"{self.provider.title} didn't confirm the rental ({exc}); checking next pass.",
                    now=self.now,
                    instance=row,
                )
            self._note_error(f"renting for job {rows[0][0].id}", exc)
            return True
        except ProviderRequestFailedError as exc:
            for job, row in rows:
                self._rental_refused(job, row, exc)
            return False  # the provider answers: the next job gets its turn
        for (job, row), instance_id in zip(rows, given, strict=True):
            row.provider_instance_id = instance_id
            job.made_room_at = None  # not before: a refused rental leaves the job first in line
            row.state = ComputeInstanceState.PROVISIONING
            _event(
                self.session,
                job,
                "rented",
                f"Rented instance {instance_id}.",
                now=self.now,
                instance=row,
                provider_instance_id=instance_id,
            )
            self.result.rented.append(row.label)
        return False

    def _rental_refused(self, job: ComputeJob, row: ComputeInstance, exc: ProviderRequestFailedError) -> None:
        if exc.may_have_happened:
            # Treat it like a lost answer and let the next pass find the machine by its label.
            logger.warning("krater.compute: create for %s refused but may have happened; settling by label", row.label)
            _event(
                self.session,
                job,
                "create_unconfirmed",
                f"{self.provider.title} didn't confirm the rental ({exc}); checking next pass.",
                now=self.now,
                instance=row,
                error=exc.error,
                refused=True,
            )
            return
        row.state = ComputeInstanceState.CREATE_FAILED
        if exc.unavailable and job.cluster_id is None:
            # Nothing to destroy: this keeps the machine out of the next search. For a cluster it says nothing about
            # this one of its machines.
            row.destroy_reason = UNAVAILABLE
        self._back_in_queue(job, "The offer was taken before Krater could rent it; trying again.")
        _event(
            self.session,
            job,
            "create_refused",
            f"{self.provider.title} refused the rental: {exc}",
            now=self.now,
            instance=row,
            error=exc.error,
        )

    def _prepare_rental(
        self,
        job: ComputeJob,
        choice: offers.Choice,
        *,
        hold_cents: int,
        image_bytes: int | None,
        limit_microusd: int | None,
    ) -> tuple[ComputeInstance, object]:
        """The row and the provider's create request for one machine."""
        attempt = job.attempts + 1
        digest, image = self._image_for(job)
        ran = sif.for_job(job) if self.provider.runs_sif else None
        ran = sif.for_job(job) if self.provider.runs_sif else None
        token, token_hash = runner_api.new_token()
        market.record_wait(
            self.session,
            job,
            now=self.now,
            outcome="rented",
            rental_type=choice.rental_type,
            limit_microusd=limit_microusd,
            rented_microusd=choice.full_microusd,
        )
        label = f"{self.prefix}{job.id.hex[:12]}-{attempt}"
        row = ComputeInstance(
            job_id=job.id,
            attempt=attempt,
            provider=self.provider.name,
            label=label,
            state=ComputeInstanceState.CREATING,
            provider_offer_id=choice.offer.id,
            provider_machine_id=choice.offer.machine_id,
            gpu_name=choice.offer.gpu_name,
            interruptible=choice.rental_type == "bid",
            gpu_microusd=choice.gpu_microusd,
            disk_microusd=choice.disk_microusd,
            price_multiplier_bp=self.provider_settings.price_multiplier_bp,
            transfer_in_microusd_per_gb=choice.offer.transfer_in_microusd_per_gb,
            transfer_out_microusd_per_gb=choice.offer.transfer_out_microusd_per_gb,
            link_down_mbps=_mbps(choice.offer.inet_down_mbps),
            link_up_mbps=_mbps(choice.offer.inet_up_mbps),
            image_bytes=image_bytes,
            market_gpu_microusd=usd_to_microusd(choice.offer.gpu_price(choice.rental_type)),
            runner_token_hash=token_hash,
            image_digest=digest,
            sif_sha256=ran.sha256 if ran is not None else None,
            image_pinned=image != job.image,
            # The pass's clock, not the database's: the settle and provision timeouts compare with it.
            created_at=self.now,
        )
        self.session.add(row)
        self.session.flush()  # the "renting" event and the login name the row's id
        login = None
        if self._runs_copy(job):
            login = pull_login.issue(row, image_copy.registry_host(self.settings), now=self.now)
        job.attempts = attempt
        job.state = ComputeJobState.STARTING
        if job.cluster_id is not None:
            job.num_gpus = choice.offer.num_gpus  # it has the whole machine
        job.state_reason = f"Renting {_machine_words(job, choice.offer)} at {_dollars(choice.full_microusd)}."
        # With what earlier machines cost: `_held_cents` takes all that the job spent off its hold.
        job.hold_cents = hold_cents + (job.spend_cents or 0) if hold_cents else 0
        _event(
            self.session,
            job,
            "renting",
            job.state_reason,
            now=self.now,
            instance=row,
            offer_id=choice.offer.id,
            full_microusd=choice.full_microusd,
            bid=str(choice.bid) if choice.bid is not None else None,
        )
        request = self.provider.create_request(
            launch.launch_for(
                job,
                label=label,
                bid_price=choice.bid,
                env=launch.job_env(job, attempt, runner_url=self.runner_url, token=token),
                runner_sha256=self.runner_sha256,
                image=image,
                sif=sif.for_job(job),
                login=login,
                wait=not self.provider.ends_on_exit,
            )
        )
        return row, request


def run_all(
    session: Session,
    settings: Settings,
    *,
    now: datetime,
    runner_sha256: str | None,
    weave_client: WeaveClient,
    clients: dict[str, ComputeProvider | None] | None = None,
    pacer: SearchPacer | None = None,
    registry: Registry | None = None,
    network: network_watch.NetworkCheck | None = None,
    ssh_check: ssh_reach.SshCheck | None = None,
    image_store: ObjectStore | None = None,
    only_clusters: bool = False,
) -> PassResult:
    """One run over every enabled provider (`providers.enabled`), each in its own `try` so one failing provider
    doesn't stop the next: the shared steps once (spend, budgets, the global halt), each provider's watch, the shared
    after-steps (orphans, endings), then each provider's starts. `clients` replaces each provider's own client
    (tests); a provider without a usable client is skipped, and its queued jobs say so."""
    result = PassResult()
    passes: list[Scheduler] = []
    for info in providers.enabled(settings):
        try:
            client = clients.get(info.name) if clients is not None else info.client(settings)
        except Exception as exc:  # noqa: BLE001 - one provider's own config must not stop the others
            logger.exception("krater.compute: %s: no client", info.name)
            result.errors += 1
            result.problems.append(f"{info.title}: connecting to it: {net_errors.describe(exc, limit=400)}")
            continue
        if client is None:
            continue
        passes.append(
            Scheduler(
                session,
                client,
                settings,
                now=now,
                runner_sha256=runner_sha256,
                weave_client=weave_client,
                pacer=pacer,
                registry=registry,
                network=network,
                ssh_check=ssh_check,
                image_store=image_store,
                provider=info,
                only_clusters=only_clusters,
            )
        )
    by_name = {each.provider.name: each for each in passes}
    for each in passes:
        each.peers = by_name
    _wait_unscheduled(session, set(by_name))
    if not passes:
        return result
    first = passes[0]
    first.begin()
    for each in passes:
        each.read_halt()
    compute_halt.record(session, compute_halt.halt_reason(session, now), now=now)
    session.commit()
    for each in passes:
        _guarded(each, "watching its machines", each.watch_step)
    first.shared_after()
    for each in passes:
        _guarded(each, "starting its queued jobs", each.start_step)
    for each in passes:
        result.add(each.result)
    return result


def _guarded(each: Scheduler, what: str, step: Callable[[], None]) -> None:
    """Run one provider's step; a provider error is counted against that provider and the run carries on."""
    try:
        step()
    except ProviderError as exc:
        each.session.rollback()
        logger.exception("krater.compute: %s: %s failed", each.provider.name, what)
        each._note_error(f"{each.provider.title}: {what}", exc)


def _wait_unscheduled(session: Session, running: set[str]) -> None:
    """Queued jobs whose provider has no pass this run (turned off, or no usable account) wait, and say why."""
    stmt = sa.select(ComputeJob).where(ComputeJob.state == ComputeJobState.QUEUED, ComputeJob.provider.not_in(running))
    for job in list(session.scalars(stmt)):
        info = providers.info(job.provider)
        title = info.title if info is not None else job.provider
        reason = f"Waiting: Krater Compute isn't running on {title} right now."
        if job.state_reason != reason:
            job.state_reason = reason
    session.commit()


def run_pass(
    session: Session,
    client: ComputeProvider,
    settings: Settings,
    *,
    now: datetime,
    runner_sha256: str | None,
    weave_client: WeaveClient,
    pacer: SearchPacer | None = None,
    registry: Registry | None = None,
    network: network_watch.NetworkCheck | None = None,
    ssh_check: ssh_reach.SshCheck | None = None,
    image_store: ObjectStore | None = None,
    only_clusters: bool = False,
) -> PassResult:
    return Scheduler(
        session,
        client,
        settings,
        now=now,
        runner_sha256=runner_sha256,
        weave_client=weave_client,
        pacer=pacer,
        registry=registry,
        network=network,
        ssh_check=ssh_check,
        image_store=image_store,
        only_clusters=only_clusters,
    ).run()
