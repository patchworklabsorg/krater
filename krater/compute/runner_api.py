"""What the runner on a rented machine may ask Krater, and nothing more.

The runner authenticates with its instance's token (`KRATER_JOB_TOKEN`, generated when the instance is rented;
Krater keeps only its sha256). A token works only while its instance is live and not being destroyed, so a moved
job's old machine is locked out. With it the runner can:

- `start`: say it started, and learn its command, whether this is a restart, its timings and its project's secrets
  (`krater.services.project_secrets`: they reach the machine only this way, never in Vast's create request);
- `heartbeat`: report GPU use and open sessions, and learn whether to stop;
- `exit`: report the command's exit code, and which of its last files aren't stored (the scheduler destroys the machine
  on its next pass);
- `checkpoints`: list, download and upload its own job's checkpoints and outputs, through presigned URLs;
- `workspace/saved`, `workspace/save-failed` (a box): report how each save of /workspace went, for its page.

Framework-free; `krater.web.routers.runner` maps it onto HTTP.
"""

from __future__ import annotations

import hashlib
import math
import re
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import clusters, job_refs, job_shell, limits, moves, preparing, sif
from krater.compute.stored_usage import USAGE_CACHE_SECONDS, cached_usage, forget_stored, keep_listed
from krater.config import Settings
from krater.models import (
    ComputeEvent,
    ComputeInstance,
    ComputeJob,
    ComputeJobKind,
    ComputeJobState,
    Project,
    StorageReservation,
)
from krater.models.compute_job import ACTIVE_JOB_STATES, FINISHED_JOB_STATES
from krater.services import (
    audit,
    box_access,
    compute_settings,
    job_models,
    project_secrets,
    saved_files,
    smoke,
    workspaces,
)
from krater.services.errors import NotAllowed, ValidationFailed
from krater.storage import ObjectStore
from krater.storage.types import ListedObject

#: The runner's timings, sent with `start` so they can change without a new runner build.
HEARTBEAT_SECONDS = 60
#: How often changed checkpoint files go up, unless the job chose its own interval (`checkpoint_upload_minutes`). A
#: box saves /workspace on this timer too (`runner/box.go`).
CHECKPOINT_SYNC_SECONDS = 600
#: How often the job's output log goes up, so its team can watch it on the job page.
LOG_SYNC_SECONDS = 60
#: How long a cluster's command may take to save and end after Krater (a cancel, a limit) or the machine's agent asks
#: it to stop, before the runner kills it; other jobs get the runner's 30 seconds. A cluster can only stop a step under
#: way after its other machines have finished what is in flight, and then write its last step. Within the 4 minutes
#: that the agent of a partner machine gives a job it stops (`runner/jobspec.go` stopLead and 30 seconds), with 90
#: seconds left for the last uploads (`runner/main.go` uploadReserve). Not when the machine must be clear sooner.
CLUSTER_STOP_GRACE_SECONDS = 120
#: Uploads at most this big go up in one PUT; bigger ones in parts of this size. Under Cloudflare's 100 MB cap on a
#: proxied request body.
PART_BYTES = 64 * 1024 * 1024
MAX_UPLOAD_BYTES = 500 * 1024**3
#: Presigned URLs live this long: a 64 MB part on a slow link still makes it.
URL_EXPIRES_SECONDS = 3600

AREAS = ("checkpoints", "outputs", "workspace", "logs", "inputs")
#: The project's inputs (`krater.services.compute_inputs`): a machine may list and download the ones its job asked
#: for, and never change them.
INPUTS = "inputs"
WORKSPACE = "workspace"
# How many stored files one delete call may name, and one upload call may begin.
MAX_DELETE_NAMES = 1000
STEP_FILE = re.compile(r"step-[0-9]+/.")
MAX_BATCH_UPLOADS = 500
# Wide enough for the names ML tools write (Lightning's `epoch=3-step=100.ckpt`), with no control characters or
# backslashes, which would trip the CLI writing them to a member's disk.
NAME_RE = re.compile(r"^[A-Za-z0-9._\-=+,@~][A-Za-z0-9._\-=+,@~ /]{0,511}$")


def new_token() -> tuple[str, str]:
    """A fresh runner token and the hash Krater stores."""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def authenticate(session: Session, token: str) -> ComputeInstance:
    """The live instance `token` belongs to. Raises `NotAllowed` for anything else (unknown, destroyed, being
    destroyed, or its job finished)."""
    if not token or len(token) > 200:
        raise NotAllowed("No runner token.")
    instance = session.scalar(sa.select(ComputeInstance).where(ComputeInstance.runner_token_hash == hash_token(token)))
    if instance is None or not instance.is_live or instance.destroy_requested_at is not None:
        raise NotAllowed("This machine is no longer Krater's to run.")
    return instance


def _event(session: Session, instance: ComputeInstance, kind: str, message: str, *, now: datetime, **payload):
    session.add(
        ComputeEvent(
            job_id=instance.job_id, instance_id=instance.id, kind=kind, message=message, payload=payload, at=now
        )
    )


@dataclass(frozen=True)
class StartInfo:
    job_id: str
    attempt: int
    resumed: bool
    command: str | None
    kind: str
    # A box's authorized_keys: its submitter's SSH keys and every admin's (`box_access`), as `type base64` lines.
    ssh_keys: tuple[str, ...] = ()
    heartbeat_seconds: int = HEARTBEAT_SECONDS
    checkpoint_sync_seconds: int = CHECKPOINT_SYNC_SECONDS
    log_sync_seconds: int = LOG_SYNC_SECONDS
    # How long the command may take to end after a stop before it is killed; 0: the runner's own 30 seconds.
    stop_grace_seconds: int = 0
    # With no answer from Krater for this long, the runner stops its own machine (the policy's
    # `runner_self_stop_minutes`), through Vast's API with the instance's own key, which Vast puts in the container.
    # -1 turns the switch off, for a provider whose machines can't stop themselves (`Capabilities.self_stop`).
    self_stop_after_seconds: int = 0
    # How the runner stops its machine: `{"method": "vast_api", "url", "instance_id"}`, `{"method": "shutdown"}`,
    # `{"method": "flag_file", "path"}`, or None when the provider has no self-stop. Built from the provider's
    # `self_stop_method`, never from its name.
    self_stop: dict[str, str] | None = None
    # What the runner does when the job is done: `{"on_exit": "wait"}` (stay up until Krater destroys the machine) or
    # `{"on_exit": "exit"}` (return, and the provider frees the machine: `Capabilities.ends_on_exit`). A runner that
    # gets none waits, as before.
    lifecycle: dict[str, str] = field(default_factory=lambda: {"on_exit": "wait"})
    # Whether the job asked for any of its project's inputs: the runner copies them in before the command.
    inputs: bool = False
    # The runner may delete the job's stored checkpoints that the program deleted and replaced (`delete_files`). It does
    # so only when this says it, because an older Krater refuses.
    frees_checkpoints: bool = False
    # The model that the job named (`krater.services.job_models.start`): the runner gets its files from `/model`.
    model: dict[str, Any] | None = None
    # Legacy wire names, still sent for runners already on Vast machines, which know only Vast's integer id for the
    # machine and its API's address (`runner/api.go` ignores them when `self_stop` is present). `None` for any other
    # provider's machine, and then left off the wire (`wire`).
    vast_instance_id: int | None = None
    vast_api_url: str | None = None
    # The project's secrets, name -> value. Never logged or shown (kept out of the repr).
    secrets: dict[str, str] = field(default_factory=dict, repr=False)
    # A smoke test (`krater.services.smoke`): the runner sets KRATER_SMOKE=1 and stops the command after this many
    # seconds, then reports its exit with `smoke_stopped`. 0 for an ordinary job.
    smoke_seconds: int = 0
    # One of the machines of a cluster job (`krater.compute.clusters`): its number, from 1, and how many there are. The
    # runner then joins the others before it starts the command.
    cluster: dict[str, Any] | None = None
    # The job can have a shell (`krater.compute.job_shell`): the runner makes it ready.
    shell: dict[str, Any] | None = None

    def wire(self) -> dict:
        """The JSON body of the answer to /start."""
        body = {**self.__dict__, "ssh_keys": list(self.ssh_keys)}
        if self.vast_api_url is None:
            del body["vast_instance_id"], body["vast_api_url"]
        if self.cluster is None:
            del body["cluster"]
        if self.model is None:
            del body["model"]
        if self.shell is None:
            del body["shell"]
        return body


#: Where a `flag_file` runner writes its stop request: a host directory mounted into the container, watched by a helper
#: on the host that ends the machine (an Azure VM deallocates itself through its managed identity).
SELF_STOP_FLAG_PATH = "/krater/selfstop/stop"


def _vast_wire_id(instance: ComputeInstance) -> int | None:
    pid = instance.provider_instance_id
    if instance.provider != "vast" or pid is None or not (pid.isascii() and pid.isdigit()):
        return None
    return int(pid)


def _self_stop_descriptor(method: str | None, instance: ComputeInstance, settings: Settings) -> dict[str, str] | None:
    if method == "vast_api":
        # The id is a string for every provider (AWS ids aren't integers); the runner parses what its method needs.
        return {"method": method, "url": settings.vast_api_url, "instance_id": instance.provider_instance_id or ""}
    if method == "shutdown":
        return {"method": method}
    if method == "flag_file":
        return {"method": method, "path": SELF_STOP_FLAG_PATH}
    return None


#: What the runner says about the time before its start (`Preparing` in runner/api.go), and the most of each.
_PREPARING = {"setup_seconds": 86_400, "waited_seconds": 3_600, "tries": 1_000}
#: From this many seconds on, the start's event says where the time went.
SLOW_SETUP_SECONDS, SLOW_CONTACT_SECONDS = 60, 20
#: The ways a try fails, as the runner names them (`failedHow` in runner/dial.go). Nothing else it says is kept.
_FAILED = re.compile(r"connect|name lookup|refused|no answer|other|answer [1-5][0-9]{2}")


def _preparing(said: dict[str, Any]) -> dict[str, Any]:
    """What an older runner, or one that says nonsense, leaves out is left out here."""
    kept: dict[str, Any] = {
        name: said[name] for name, most in _PREPARING.items() if type(said.get(name)) is int and 0 <= said[name] <= most
    }
    if isinstance(said.get("failed"), str) and _FAILED.fullmatch(said["failed"]):
        kept["failed"] = said["failed"]
    return kept


def _slow_start(before: dict[str, Any]) -> str:
    words = ""
    if (setup := before.get("setup_seconds", 0)) >= SLOW_SETUP_SECONDS:
        words += f" The machine took {setup} seconds to get ready."
    if (waited := before.get("waited_seconds", 0)) >= SLOW_CONTACT_SECONDS:
        words += f" It couldn't reach Krater for {waited} seconds before that."
    return words


def start(
    session: Session,
    instance: ComputeInstance,
    said: dict[str, Any] | None = None,
    *,
    now: datetime,
    settings: Settings,
) -> StartInfo:
    """The runner started (again). A restart on the same machine (Vast restarts the container after a pause) or a
    later attempt on another one is a resume: the member's code should restore its last checkpoint. `said` is what the
    runner says about the time before."""
    job = instance.job
    if job.state not in ACTIVE_JOB_STATES:
        raise NotAllowed("This job has ended.")
    before = _preparing(said or {})
    waited = timedelta(seconds=before.get("waited_seconds", 0) + 2)  # it sends whole seconds
    if before.get("tries") and instance.runner_started_at and instance.runner_started_at >= now - waited:
        instance.runner_starts -= 1  # the same start: Krater's answer to an earlier try got lost
    instance.runner_starts += 1
    instance.runner_started_at = now
    instance.pull_token_hash = None  # the image is on the machine (`krater.compute.pull_login`)
    if instance.pull_expires_at is not None and instance.pulled_at is None:
        instance.pulled_at = now
    instance.last_heartbeat_at = now
    resumed = instance.attempt > 1 or instance.runner_starts > 1
    ran_before = instance.runner_starts > 1 or any(
        other.runner_starts > 0 for other in job.instances if other.attempt < instance.attempt
    )
    if job.checkpoint_sources and not ran_before:
        words = "The runner started, from the checkpoints of another job."
    elif not resumed:
        words = "The runner started."
    elif ran_before:
        words = "The runner started. Resuming."
    else:  # KRATER_RESUMED is still 1, as documented for any later attempt, but nothing ran before to resume from
        words = f"The runner started (attempt {instance.attempt}; no earlier attempt got this far)."
    _event(
        session,
        instance,
        "runner_started",
        words + _slow_start(before),
        now=now,
        runner_starts=instance.runner_starts,
        **before,
    )
    session.flush()
    # Another job's checkpoints are there to go on from, so the first attempt is a resume too. The runner then also
    # fails the job when it can't restore them, rather than start it from nothing.
    resumed = resumed or bool(job.checkpoint_sources)
    keys = tuple(box_access.authorized_keys(session, job, now=now)) if job.kind is ComputeJobKind.BOX else ()
    secrets_env = project_secrets.environment(session, job.project_id, settings)
    # The provider this machine was rented from, whichever providers are enabled now.
    with_shell = job_shell.started(session, instance, now=now)
    provider = providers.info(instance.provider) or providers.active(settings)
    if provider is None or provider.capabilities.self_stop:
        self_stop_seconds = compute_settings.effective_policy(session, job.project).runner_self_stop_minutes * 60
    else:
        self_stop_seconds = -1
    self_stop = _self_stop_descriptor(provider.self_stop_method, instance, settings) if provider else None
    return StartInfo(
        job_id=str(job.id),
        attempt=instance.attempt,
        resumed=resumed,
        command=job.command,
        kind=job.kind.value,
        ssh_keys=keys,
        self_stop_after_seconds=self_stop_seconds,
        self_stop=self_stop,
        lifecycle={"on_exit": "exit" if provider is not None and provider.ends_on_exit else "wait"},
        vast_instance_id=_vast_wire_id(instance),
        vast_api_url=settings.vast_api_url if instance.provider == "vast" else None,
        secrets=secrets_env,
        inputs=bool(job.input_names),
        frees_checkpoints=_one_machine_job(job),
        model=job_models.start(job, now=now),
        smoke_seconds=(job.smoke_minutes or 0) * 60,
        checkpoint_sync_seconds=checkpoint_sync_seconds(job),
        cluster={"number": job.cluster_number, "machines": job.cluster.machines, "fetches": True}
        if job.cluster is not None
        else None,
        heartbeat_seconds=clusters.HEARTBEAT_SECONDS if job.cluster is not None else HEARTBEAT_SECONDS,
        stop_grace_seconds=CLUSTER_STOP_GRACE_SECONDS if job.cluster is not None else 0,
        shell={"offered": True} if with_shell else None,
    )


def _one_machine_job(job: ComputeJob) -> bool:
    return job.kind is ComputeJobKind.JOB and job.cluster_id is None


def checkpoint_sync_seconds(job: ComputeJob) -> int:
    """How often the job's runner uploads its changed checkpoint files: the job's own interval, or the default. A box
    keeps the default whatever its row says, since the same timer saves its /workspace."""
    if job.kind is ComputeJobKind.JOB and job.checkpoint_upload_minutes:
        return job.checkpoint_upload_minutes * 60
    return CHECKPOINT_SYNC_SECONDS


# `key_updates`: the runner applies `ssh_keys` from a heartbeat reply (`krater.services.box_access`).
_HEARTBEAT_FIELDS = {
    "gpu_util": (int, float),
    "cpu_util": (int, float),
    "sessions": int,
    "phase": str,
    "key_updates": bool,
    # Bytes the container received and sent since its job's first start on this machine (runner/netcount.go).
    "net_in_bytes": int,
    "net_out_bytes": int,
    # How far the job's model and large inputs are, while they come (runner/weights.go).
    "files_bytes": int,
    "files_total": int,
    # How long the machine needs to save the job's files once its command is stopped (`krater.compute.limits`). A runner
    # that sends it stops the command by itself in time for the job's limits.
    "save_seconds": int,
}

#: The link speed assumed when the host's offer gave none, Mbps.
DEFAULT_LINK_MBPS = 10_000
#: Headroom over the host's measured speed: Vast's figure is a past measurement, not a hard limit.
LINK_SLACK = 1.5
#: The interval a report may cover at least, seconds: a first report covers the start, restores included.
MIN_REPORT_SECONDS = 120


def _bounded(reported: Any, previous: int, mbps: int | None, seconds: float) -> int:
    """The new total: what the runner reported, never less than before, and never more than the link could have
    carried since the last report. The runner runs the member's code as root and holds the token, so a report is a
    claim: it may only raise the estimate, and only by what is physically possible (it can't trip the project's
    budget stop or the organization's spending caps with an invented terabyte)."""
    if not isinstance(reported, int) or isinstance(reported, bool) or reported <= previous:
        return previous
    allowance = int((mbps or DEFAULT_LINK_MBPS) * 1_000_000 / 8 * max(seconds, MIN_REPORT_SECONDS) * LINK_SLACK)
    return min(reported, previous + allowance)


def _record_net_use(instance: ComputeInstance, kept: dict[str, Any], *, now: datetime) -> None:
    if "net_in_bytes" not in kept and "net_out_bytes" not in kept:
        return  # an older runner, or one that can't tell it sees only its own network
    since = instance.net_reported_at or instance.created_at or now
    seconds = (now - since).total_seconds()
    instance.net_in_bytes = _bounded(kept.get("net_in_bytes"), instance.net_in_bytes, instance.link_down_mbps, seconds)
    instance.net_out_bytes = _bounded(kept.get("net_out_bytes"), instance.net_out_bytes, instance.link_up_mbps, seconds)
    instance.net_reported_at = now


@dataclass(frozen=True)
class HeartbeatReply:
    stop: bool  # the job has ended: stop the command
    sync: bool  # save /workspace (a box) or the checkpoints (a batch job) and confirm: Krater is about to stop it
    # A box's whole authorized_keys: the owner's keys and every admin's (`box_access`). None for a batch job, and the
    # runner leaves the file alone when the reply has none.
    ssh_keys: tuple[str, ...] | None = None
    # A cluster's machine: which round it should be in, and whether the cluster is over (`clusters.beat`).
    cluster: dict[str, Any] | None = None
    # How long the job has until its max runtime or spend cap (`limits.wire`). None: the runner has nothing to stop.
    limit: dict[str, Any] | None = None
    # A job that can have a shell: the session that may be open now, or none (`job_shell.beat`).
    shell: dict[str, Any] | None = None


def heartbeat(session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime) -> HeartbeatReply:
    """Record a heartbeat and say what Krater wants next."""
    if instance.job.cluster_id is not None:
        clusters.lock_to_judge(session, instance, payload.get("cluster"))
    kept = {k: v for k, v in payload.items() if k in _HEARTBEAT_FIELDS and isinstance(v, _HEARTBEAT_FIELDS[k])}
    if isinstance(kept.get("phase"), str):
        kept["phase"] = kept["phase"][:32]
    before = instance.last_heartbeat
    if instance.shell_offered:
        kept["shell"] = job_shell.said(payload.get("shell"))
    instance.last_heartbeat_at = now
    instance.last_heartbeat = kept
    _record_net_use(instance, kept, now=now)
    session.flush()
    wants_sync = instance.stop_requested_at is not None and (
        instance.last_synced_at is None or instance.last_synced_at < instance.stop_requested_at
    )
    if moves.asked(instance):
        wants_sync = moves.wants_save(session, instance, now=now)
    job = instance.job
    keys = tuple(box_access.authorized_keys(session, job, now=now)) if job.kind is ComputeJobKind.BOX else None
    together = clusters.beat(session, instance, payload.get("cluster"), now=now) if job.cluster_id else None
    preparing.note(session, instance, before, now=now)
    session.flush()
    ended = job.state not in ACTIVE_JOB_STATES
    limit = None if ended else limits.wire(session, instance, now=now)
    shell = job_shell.beat(session, instance, now=now) if instance.shell_offered else None
    return HeartbeatReply(stop=ended, sync=wants_sync, ssh_keys=keys, cluster=together, limit=limit, shell=shell)


def synced(session: Session, instance: ComputeInstance, *, now: datetime) -> None:
    """The runner saved /workspace (a box) or its checkpoints (a batch job, when a regular stop of all compute asked).
    Once Krater asked for it, the scheduler stops the machine on its next pass."""
    instance.last_synced_at = now
    saved = "The box saved /workspace." if instance.job.kind is ComputeJobKind.BOX else "The job saved its checkpoints."
    _event(session, instance, "synced", saved, now=now)
    session.flush()


#: The longest a save may say it took (its scan began this long before it reported): a bigger figure is cut to this.
MAX_SAVE_SECONDS = 6 * 3600
#: How many saves in a row may fail before the box's team is told in Slack (three timed saves: 30 minutes).
SAVE_FAILURES_TO_NOTIFY = 3
#: How much of the runner's reason for a failed save Krater keeps.
SAVE_ERROR_MAX = 500
#: The exit code with which the runner says that the command never ran (`SetupFailed` in runner/main.go).
SETUP_FAILED = 125
#: How much of a runner's reason for not starting a job is kept.
SETUP_ERROR_MAX = 500
AUDIT_BOX_SAVE_FAILING = "compute_box_save_failing"


def _box_only(instance: ComputeInstance) -> None:
    if instance.job.kind is not ComputeJobKind.BOX:
        raise NotAllowed("Only a box saves /workspace.")


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def workspace_saved(session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime) -> None:
    """A box's runner saved /workspace and everything is stored, timed or before a stop. The save counts as of when
    it began looking at the files (`scan_seconds` before now, by Krater's own clock): a file changed during a long save
    may not be in it. `files` and `bytes` are what the stored workspace holds."""
    _box_only(instance)
    raw = payload.get("scan_seconds")
    seconds = float(raw) if isinstance(raw, int | float) and not isinstance(raw, bool) else 0.0
    if not math.isfinite(seconds):
        seconds = 0.0
    saved_at = now - timedelta(seconds=min(max(seconds, 0.0), MAX_SAVE_SECONDS))
    files, size = _count(payload.get("files")), _count(payload.get("bytes"))
    if instance.workspace_saved_at is None or saved_at >= instance.workspace_saved_at:
        instance.workspace_saved_at = saved_at
        instance.workspace_files, instance.workspace_bytes = files, size
    if instance.save_failures:
        _event(
            session,
            instance,
            "workspace_saves_ok",
            f"/workspace saves work again, after {instance.save_failures} that failed.",
            now=now,
        )
    instance.save_failures = 0
    instance.last_save_error = None
    instance.last_save_error_at = None
    instance.save_failure_notified_at = None
    workspaces.record_save(instance.job, saved_at, files, size)
    session.flush()


def workspace_save_failed(
    session: Session, instance: ComputeInstance, payload: dict[str, Any], *, now: datetime
) -> None:
    """A box's runner tried to save /workspace and not everything was stored. The reason shows on the box's page;
    after `SAVE_FAILURES_TO_NOTIFY` in a row its team hears in Slack (`AUDIT_BOX_SAVE_FAILING`), once until a save
    works again."""
    _box_only(instance)
    raw = payload.get("error")
    why = " ".join(raw.split())[:SAVE_ERROR_MAX] if isinstance(raw, str) and raw.strip() else "no reason given"
    instance.save_failures += 1
    instance.last_save_error = why
    instance.last_save_error_at = now
    if instance.save_failures == 1:
        _event(session, instance, "workspace_save_failed", f"A save of /workspace failed: {why}", now=now)
    job = instance.job
    if instance.save_failures >= SAVE_FAILURES_TO_NOTIFY and instance.save_failure_notified_at is None:
        instance.save_failure_notified_at = now
        audit.record(
            session,
            None,
            AUDIT_BOX_SAVE_FAILING,
            project=job.project,
            payload={
                "job_id": str(job.id),
                "job_name": job.name,
                "owner_id": str(job.submitter_id),
                "failures": instance.save_failures,
                "error": why,
                "saved_at": instance.workspace_saved_at.isoformat() if instance.workspace_saved_at else None,
            },
        )
    session.flush()


def _never_started(setup_error: str | None) -> str | None:
    if not setup_error:
        return None
    why = " ".join(setup_error.replace("\x00", "").split())[:SETUP_ERROR_MAX].rstrip(".")
    return f"it never started: {why}"


#: So many attempts in a row that end because the project's shared folder is over its limit end the job. A job that
#: fills the folder by itself does so on every machine, and would otherwise be started again without an end.
SHARED_FULL_MOST = 3
SHARED_FULL = "shared_full"


def _shared_full_reason(times: int) -> str:
    # Not "the job filled it": another job of the project on the same machine may have.
    return (
        f"The project's shared folder was over its limit {times} times in a row while this job ran, so Krater doesn't "
        "start it again. All jobs of the project on a machine share that folder. $KRATER_SHARED_GB says how much fits. "
        "The job's checkpoints are kept: see its files."
    )


def shared_full(session: Session, instance: ComputeInstance, *, now: datetime) -> str | None:
    """This attempt was stopped because the project's shared folder on the machine was over its limit, or its files
    couldn't be counted. Returns why the job ends for that, or None: Krater then starts it on another machine. Asked
    again (its answer got lost), it says the same."""
    job = instance.job
    if job.state not in ACTIVE_JOB_STATES:
        return None
    times = 1 + _shared_full_before(session, instance)
    ends = times >= SHARED_FULL_MOST
    if _shared_full_event(session, instance) is None:
        _event(
            session,
            instance,
            SHARED_FULL,
            "The project's shared folder on the machine was over its limit, or its files couldn't be counted "
            f"({times} of {SHARED_FULL_MOST} in a row).",
            now=now,
            times=times,
            ends=ends,
        )
        session.flush()
    return _shared_full_reason(times) if ends else None


def _shared_full_event(session: Session, instance: ComputeInstance) -> ComputeEvent | None:
    return session.scalars(
        sa.select(ComputeEvent)
        .where(ComputeEvent.instance_id == instance.id, ComputeEvent.kind == SHARED_FULL)
        .limit(1)
    ).first()


def _shared_full_before(session: Session, instance: ComputeInstance) -> int:
    """How many attempts just before this one ended that way. One that never started says nothing either way."""
    earlier = [row for row in instance.job.instances if row.attempt < instance.attempt and row.runner_starts > 0]
    times = 0
    for row in sorted(earlier, key=lambda row: row.attempt, reverse=True):
        if _shared_full_event(session, row) is None:
            break
        times += 1
    return times


def _ended_for_shared(session: Session, instance: ComputeInstance) -> str | None:
    event = _shared_full_event(session, instance)
    return _shared_full_reason(event.payload["times"]) if event is not None and event.payload.get("ends") else None


def exit_files(
    store: Callable[[], ObjectStore], instance: ComputeInstance, said: dict[str, Any]
) -> dict[str, Any] | None:
    """What an exit report says of the job's last files or, for a runner from before it said so, what its log does. Ask
    before `report_exit` and before anything is locked: reading the log can take seconds."""
    if (files := saved_files.from_report(said.get("unsaved"))) is not None:
        return files
    ran = said.get("setup_error") is None and said.get("exit_code") != SETUP_FAILED
    if not ran or instance.job.state not in ACTIVE_JOB_STATES:
        return None
    return saved_files.from_log(store(), instance)


def report_exit(
    session: Session,
    instance: ComputeInstance,
    exit_code: int,
    *,
    now: datetime,
    smoke_stopped: bool = False,
    setup_error: str | None = None,
    limit_stopped: bool = False,
    saved: bool = True,
    files: dict[str, Any] | None = None,
) -> ComputeJob:
    """The member's command exited. Idempotent: only the first report counts. The scheduler destroys the machine.
    `smoke_stopped`: the runner stopped a smoke test's command at the test's end, so `exit_code` is its answer to
    being stopped (143 for SIGTERM), not a failure; the test passed. Only a smoke job's runner may say so.
    `setup_error`: the command never ran, because its inputs or checkpoints couldn't be brought to the machine.
    `limit_stopped`: the runner stopped the command for the job's max runtime or spend cap, and `saved` says whether all
    of its files are stored (`krater.compute.limits`).
    `files`: what is known of its last files (`krater.services.saved_files`), None when nothing is."""
    job = instance.job
    if setup_error is not None:
        files = None  # nothing ran on this machine that could have written any
    elif limit_stopped and not saved and (files is None or files["state"] == saved_files.UNKNOWN):
        files = saved_files.lost([])  # an older runner, which doesn't say which
    full = _ended_for_shared(session, instance)
    if job.cluster_id is not None:
        why = full[0].lower() + full[1:].rstrip(".") if full else _never_started(setup_error)
        clusters.machine_exited(session, instance, exit_code, now=now, why=why, saved=files)
        return job
    if job.state in ACTIVE_JOB_STATES:
        stopped = smoke_stopped and bool(job.smoke_minutes) and not full
        limit = limits.left(session, [instance], now=now) if limit_stopped else None
        if full:
            # Whatever the command answered to being stopped: also a 0 is not its own end.
            job.exit_code = exit_code
            job.state, job.state_reason = ComputeJobState.FAILED, full
        elif stopped:
            job.exit_code = None  # the stop's signal, not the command's own answer: kept in the event
            job.state = ComputeJobState.SUCCEEDED
            job.state_reason = smoke.passed_reason(job.smoke_minutes, stopped=True)
        elif limit is not None:
            job.exit_code = None  # as for the smoke test
            said = saved if files is None or files["state"] == saved_files.SAVED else None
            job.state, job.state_reason = ComputeJobState.FAILED, limits.stopped_reason(limit.what, saved=said)
        else:
            job.exit_code = exit_code
            job.state = ComputeJobState.SUCCEEDED if exit_code == 0 else ComputeJobState.FAILED
            if exit_code != 0:
                job.state_reason = f"The command exited with code {exit_code}."
                if why := _never_started(setup_error):
                    kept = " Its checkpoints are kept: see its files." if instance.attempt > 1 else ""
                    job.state_reason = f"{why[0].upper()}{why[1:]}.{kept}"
                if job.smoke_minutes:
                    job.state_reason = f"Smoke test failed: {job.state_reason[0].lower()}{job.state_reason[1:]}"
            elif job.smoke_minutes:
                job.state_reason = smoke.passed_reason(job.smoke_minutes, stopped=False)
            else:
                job.state_reason = "Finished."
        job.ended_at = now
        job.hold_cents = 0
        job.saved_files = files
        _event(
            session,
            instance,
            "exited",
            job.state_reason,
            now=now,
            exit_code=exit_code,
            smoke_stopped=stopped,
            limit_stopped=limit is not None,
        )
        if (trouble := saved_files.warning(job)) is not None:
            _event(session, instance, "files_not_saved", trouble.text, now=now, **files)
        session.flush()
    return job


# -- Checkpoints and outputs -------------------------------------------------------------------------------


def inputs_prefix(project_id: uuid.UUID) -> str:
    return f"projects/{project_id}/inputs/"


def _prefix(instance: ComputeInstance, area: str) -> str:
    if area not in AREAS:
        raise ValidationFailed({"area": f"area must be one of {', '.join(AREAS)}"})
    job = instance.job
    if area == INPUTS:
        return inputs_prefix(job.project_id)
    if area == WORKSPACE:
        # The box's workspace, which an earlier box may have started (`krater.services.workspaces`).
        return workspaces.prefix_for(job)
    return f"projects/{job.project_id}/jobs/{job.id}/{area}/"


def check_name(name: str) -> str:
    """`name` if it's a usable relative path for a stored file; raises `ValidationFailed` otherwise."""
    segments = name.split("/")
    if not NAME_RE.match(name) or any(s in ("", ".", "..") for s in segments) or name != name.strip():
        raise ValidationFailed(
            {"name": "Use a relative path of letters, digits, spaces and . _ - = + , @ ~, with '/' between folders."}
        )
    return name


def _key(instance: ComputeInstance, area: str, name: str) -> str:
    return _prefix(instance, area) + check_name(name)


def selected(names: list[str], wanted: list[str]) -> list[str]:
    """The stored input `names` a job's `wanted` list picks: exact names, and everything under a name ending in /."""
    folders = tuple(w for w in wanted if w.endswith("/"))
    exact = set(wanted)
    return [n for n in names if n in exact or (folders and n.startswith(folders))]


def list_files(store: ObjectStore, instance: ComputeInstance, area: str) -> list[dict[str, Any]]:
    job = instance.job
    if area == INPUTS:
        # Only what the job asked for; a job that asked for none gets none.
        files, missing = asked_for(store, job.project_id, list(job.input_names or []))
        if missing:
            # Deleted since the job was queued: the runner fails the job rather than run it without them.
            raise ValidationFailed({"inputs": f"The job's inputs {', '.join(missing)} are no longer stored."})
    else:
        prefix = _prefix(instance, area)
        files = {item.key[len(prefix) :]: item for item in store.list_prefix(prefix)}
        if area == "checkpoints" and job.checkpoint_sources:
            # Always with the other jobs' files, not only while this one has none: the runner uploads only what
            # changed since it restored them, so an attempt on another machine needs both. Its own go first.
            files = {**source_checkpoints(store, job.project_id, job.checkpoint_sources), **files}
    return [
        {
            "name": name,
            "size": item.size_bytes,
            "url": store.presign_download(item.key, expires=URL_EXPIRES_SECONDS),
            **({"version": _version(item)} if area == INPUTS else {}),
        }
        for name, item in files.items()
    ]


def asked_for(
    store: ObjectStore, project_id: uuid.UUID, wanted: list[str]
) -> tuple[dict[str, ListedObject], list[str]]:
    """The stored files that a job's `wanted` inputs pick, by their name in `$KRATER_INPUT_DIR`, and which of `wanted`
    pick none: the project's own inputs, and other jobs' files (`job_refs`)."""
    found: dict[str, ListedObject] = {}
    missing: list[str] = []
    listed: dict[str, dict[str, ListedObject]] = {}

    def under(prefix: str) -> dict[str, ListedObject]:
        if prefix not in listed:
            listed[prefix] = {item.key[len(prefix) :]: item for item in store.list_prefix(prefix)}
        return listed[prefix]

    for name in wanted:
        ref = job_refs.parse(name)
        if ref is None:
            stored = under(inputs_prefix(project_id))
            picked = {each: stored[each] for each in selected(list(stored), [name])}
        else:
            stored = under(job_refs.area_prefix(project_id, ref.job, ref.area))
            picked = {ref.folder + each: item for each, item in stored.items() if ref.picks(each)}
        found.update(picked)
        if not picked:
            missing.append(name)
    return found, missing


def source_checkpoints(store: ObjectStore, project_id: uuid.UUID, sources: list[str]) -> dict[str, ListedObject]:
    """The checkpoints that a job starts from, by name: of `sources`, nearest first, the first that has a file."""
    found: dict[str, ListedObject] = {}
    for source in reversed(sources):
        prefix = job_refs.area_prefix(project_id, source, "checkpoints")
        found.update({item.key[len(prefix) :]: item for item in store.list_prefix(prefix)})
    return found


def _version(item: ListedObject) -> str:
    """Names what is stored under a key now. A machine keeps large inputs under it for the project's next job."""
    return hashlib.sha256(f"{item.key}\n{item.size_bytes}\n{item.last_modified}".encode()).hexdigest()


def _no_inputs(area: str) -> None:
    if area == INPUTS:
        raise NotAllowed("A machine can read its project's inputs but not change them.")


def _writable(instance: ComputeInstance, area: str) -> None:
    """A machine may change its files only while its job is live. A finished box's workspace may already be another
    box's (the team ended it to continue there): a late save from its machine, before Krater destroys it, would
    overwrite and prune the new box's work."""
    _no_inputs(area)
    if area == WORKSPACE and instance.job.state in FINISHED_JOB_STATES:
        raise NotAllowed("This box has ended: its machine can't change the workspace any more.")
    if area == WORKSPACE and instance.job.workspace is not None and instance.job.workspace.deleted_at is not None:
        # An admin deleted it while this box held it (`workspaces.delete`): a save would leave files no row owns.
        raise NotAllowed("An admin deleted this box's workspace: its machine can't save to it any more.")


def begin_upload(
    session: Session,
    store: ObjectStore,
    instance: ComputeInstance,
    area: str,
    name: str,
    size: int,
    *,
    quota_bytes: int,
    now: datetime,
) -> dict[str, Any]:
    """One presigned PUT for a small file; for a big one, a multipart upload with a presigned URL per part. Each URL
    is signed for its exact size, and the upload must fit the project's storage quota (replacing a file counts only
    the difference).

    Storage lists a file only once its upload finishes, so the size is reserved (`StorageReservation`) until the URLs
    expire, and the quota counts each file at the larger of what's stored and what's reserved for it. What's stored
    comes from a listing up to USAGE_CACHE_SECONDS old (`stored_usage.cached_usage`). The project's row lock makes two
    uploads check the quota one after the other. Commits (`reserve_upload`)."""
    _writable(instance, area)
    return reserve_upload(
        session,
        store,
        instance.job.project_id,
        _key(instance, area, name),
        name,
        size,
        quota_bytes=quota_bytes,
        now=now,
    )


def reserve_upload(
    session: Session,
    store: ObjectStore,
    project_id: uuid.UUID,
    key: str,
    name: str,
    size: int,
    *,
    quota_bytes: int,
    now: datetime,
    with_built: bool = False,
) -> dict[str, Any]:
    """`begin_upload` for any key under the project: a machine's files, or, `with_built`, a member's inputs.

    Commits: before it asks storage for anything, it lets go of the project's row lock and of its database connection.
    With storage slow, the uploads of one project's machines otherwise wait for each other, each with a connection,
    until no request of anybody gets one (staging, 2026-12-24: 14 machines that saved large checkpoints at once)."""
    session.commit()
    keep_listed(store, project_id, now=now)
    usage = _QuotaUsage.take(session, store, project_id, now=now, with_built=with_built)
    usage.reserve(key, size, quota_bytes=quota_bytes)
    session.commit()
    return _upload_urls(store, key, name, size)


class StorageFull(ValidationFailed):
    """The project's storage quota has no room for the file."""


class _QuotaUsage:
    """What a project stores, counting each key at the larger of its stored and reserved size, under the project's
    row lock. `reserve` checks one more upload against the quota and counts it, so a batch checks file N with files
    1 to N-1 already counted.

    `with_built` also counts the project's own SIFs (`sif.built`), for what a person chooses to store. A
    running job's checkpoints and outputs leave them out: its work must not be lost to a build. So an active
    project can store up to twice its quota. Its SIFs go with its other files (`krater.compute.image_cleanup`)."""

    def __init__(
        self,
        session: Session,
        store: ObjectStore,
        project_id: uuid.UUID,
        usage: dict[str, int],
        reservations: dict[str, StorageReservation],
        now: datetime,
        built: int,
    ):
        self.session, self.store, self.project_id, self.now = session, store, project_id, now
        self.usage, self.reservations = usage, reservations
        self.built = built
        self.total = sum(usage.values()) + built

    @classmethod
    def take(
        cls, session: Session, store: ObjectStore, project_id: uuid.UUID, *, now: datetime, with_built: bool = False
    ) -> _QuotaUsage:
        session.execute(sa.select(Project.id).where(Project.id == project_id).with_for_update())
        # A reservation that expired before a listing was taken is in that listing if its upload landed, and gone if
        # it didn't. Listings are reused for up to USAGE_CACHE_SECONDS, so one is kept that long past its expiry.
        session.execute(
            sa.delete(StorageReservation).where(
                StorageReservation.project_id == project_id,
                StorageReservation.expires_at <= now - timedelta(seconds=USAGE_CACHE_SECONDS),
            )
        )
        listed_at, usage = cached_usage(store, project_id, now=now)
        # Loaded once, so a batch of uploads doesn't look each one up (a key holds its project's id: no other
        # project's reservation can have it).
        reservations = {
            r.key: r
            for r in session.scalars(sa.select(StorageReservation).where(StorageReservation.project_id == project_id))
        }
        for reserved_key, reservation in reservations.items():
            # Its upload could land after the listing began until its URLs expire, so until then it counts.
            if reservation.expires_at > listed_at:
                usage[reserved_key] = max(usage.get(reserved_key, 0), reservation.size_bytes)
        built = sum(sif.built(session, project_id)) if with_built else 0
        return cls(session, store, project_id, usage, reservations, now, built)

    def reserve(self, key: str, size: int, *, quota_bytes: int) -> None:
        if not 0 <= size <= MAX_UPLOAD_BYTES:
            raise ValidationFailed({"size": f"Files can be up to {MAX_UPLOAD_BYTES // 1024**3} GB."})
        current = self.usage.get(key, 0)
        used = self.total - current
        if used + size > quota_bytes:
            images = f", {self.built} of them the project's own SIFs" if self.built else ""
            raise StorageFull(
                {
                    "size": f"The project's storage quota of {quota_bytes // 1024**3} GB is full "
                    f"({used} bytes used{images})."
                }
            )
        reservation = self.reservations.get(key)
        if reservation is None:
            reservation = StorageReservation(key=key, project_id=self.project_id)
            self.session.add(reservation)
            self.reservations[key] = reservation
        reservation.size_bytes = size
        reservation.expires_at = self.now + timedelta(seconds=URL_EXPIRES_SECONDS)
        counted = max(current, size)
        self.usage[key] = counted
        self.total += counted - current


def stored_total(session: Session, store: ObjectStore, project_id: uuid.UUID, *, now: datetime) -> int:
    """What the project stores, with its own SIFs (`sif.built`) and the uploads that may still land. Takes the project's
    row lock."""
    return _QuotaUsage.take(session, store, project_id, now=now, with_built=True).total


def _upload_urls(store: ObjectStore, key: str, name: str, size: int) -> dict[str, Any]:
    if size <= PART_BYTES:
        return {"name": name, "url": store.presign_put(key, content_length=size, expires=URL_EXPIRES_SECONDS)}
    upload_id = store.create_multipart_upload(key)
    return {
        "name": name,
        "upload_id": upload_id,
        "part_bytes": PART_BYTES,
        "parts": part_urls(store, key, upload_id, size, expires=timedelta(seconds=URL_EXPIRES_SECONDS)),
    }


def part_urls(store: ObjectStore, key: str, upload_id: str, size: int, *, expires: timedelta) -> list[str]:
    """The URL of each part of `PART_BYTES` (the last one is smaller) of an upload of `size` bytes."""
    return [
        store.presign_upload_part(
            key,
            upload_id=upload_id,
            part_number=number,
            content_length=min(PART_BYTES, size - (number - 1) * PART_BYTES),
            expires=max(1, int(expires.total_seconds())),
        )
        for number in range(1, math.ceil(size / PART_BYTES) + 1)
    ]


def finish_parts(store: ObjectStore, key: str, upload_id: str, size: int, etags: object) -> None:
    """End the upload that `part_urls` was for. From then on none of its URLs works."""
    parts = math.ceil(size / PART_BYTES)
    if not isinstance(etags, list) or len(etags) != parts:
        raise ValidationFailed({"etags": f"Send the ETag of each of the {parts} parts, in order."})
    finish_upload(store, key, upload_id, etags)


def begin_uploads(
    session: Session,
    store: ObjectStore,
    instance: ComputeInstance,
    area: str,
    files: Any,
    *,
    quota_bytes: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """`begin_upload` for up to MAX_BATCH_UPLOADS files in one call, with one quota count for all of them. A box's
    workspace can be thousands of small files, and one call per file (each listing the whole project) was too slow
    to save a Python virtual environment before its box stopped (staging, 2026-11-12: 2,357 files, over 10 minutes).

    A file that can't be uploaded (a bad name, a repeated name, the quota) gets `{"name", "error"}` in its place,
    and the others still get URLs. With the quota it has `"full": true` too: then a cluster's machine makes room
    (docs/compute/clusters.md "Checkpoints"). Commits before it asks storage for anything, as `reserve_upload` does."""
    _writable(instance, area)
    _prefix(instance, area)
    return reserve_uploads(
        session,
        store,
        instance.job.project_id,
        files,
        key=lambda name: _key(instance, area, name),
        quota_bytes=quota_bytes,
        now=now,
    )


def reserve_uploads(
    session: Session,
    store: ObjectStore,
    project_id: uuid.UUID,
    files: Any,
    *,
    key: Callable[[str], str],
    quota_bytes: int,
    now: datetime,
    with_built: bool = False,
) -> list[dict[str, Any]]:
    """`begin_uploads` for any files of the project: a machine's, or, `with_built`, a member's inputs. `key` gives the
    place of a name, or raises `ValidationFailed`."""
    if not isinstance(files, list) or not 0 < len(files) <= MAX_BATCH_UPLOADS:
        raise ValidationFailed({"files": f"Send a list of 1 to {MAX_BATCH_UPLOADS} files."})
    wanted: list[tuple[str, int]] = []
    for item in files:
        name = item.get("name") if isinstance(item, dict) else None
        size = item.get("size") if isinstance(item, dict) else None
        if not isinstance(name, str) or not isinstance(size, int) or isinstance(size, bool):
            raise ValidationFailed({"files": "Each file needs a name (a string) and a size (an integer)."})
        wanted.append((name, size))
    session.commit()
    keep_listed(store, project_id, now=now)
    usage = _QuotaUsage.take(session, store, project_id, now=now, with_built=with_built)
    uploads: list[dict[str, Any]] = []
    seen: set[str] = set()
    for name, size in wanted:
        try:
            if name in seen:
                raise ValidationFailed({"name": "The same name is twice in this batch."})
            seen.add(name)
            place = key(name)
            usage.reserve(place, size, quota_bytes=quota_bytes)
            uploads.append({"name": name, "key": place, "size": size})
        except ValidationFailed as exc:
            full = {"full": True} if isinstance(exc, StorageFull) else {}
            uploads.append({"name": name, "error": "; ".join(exc.errors.values()), **full})
    session.commit()
    return [_upload_urls(store, up["key"], up["name"], up["size"]) if "key" in up else up for up in uploads]


def complete_upload(
    store: ObjectStore, instance: ComputeInstance, area: str, name: str, upload_id: str, etags: list[str]
) -> None:
    _writable(instance, area)
    finish_upload(store, _key(instance, area, name), upload_id, etags)


def delete_files(store: ObjectStore, instance: ComputeInstance, area: str, names: Any) -> int:
    """Removes stored files of a box's workspace: the runner deletes what the member deleted on the machine, so it
    doesn't come back on the next restore (docs/compute/runner.md "Boxes"). And of a cluster's machine, files of the
    steps in its own checkpoints (docs/compute/clusters.md "Checkpoints"). And of a job on one machine, its own
    checkpoints that the program deleted, once newer ones are stored: the runner decides that (docs/compute/runner.md
    "Checkpoints that the job deleted"). Other checkpoints, outputs, logs and inputs are never deleted by a machine."""
    job = instance.job
    steps = area == "checkpoints" and job.cluster_id is not None
    own = area == "checkpoints" and _one_machine_job(job)
    if not steps and not own and (area != WORKSPACE or job.kind is not ComputeJobKind.BOX):
        raise NotAllowed("A machine can delete files only from its box's /workspace, or its job's own checkpoints.")
    if own and (job.state in FINISHED_JOB_STATES or any(other.attempt > instance.attempt for other in job.instances)):
        # A machine that was given up and comes back must not touch what the next one goes on from.
        raise NotAllowed("This job has ended or runs on another machine: its checkpoints stay.")
    _writable(instance, area)
    if not isinstance(names, list) or len(names) > MAX_DELETE_NAMES or not all(isinstance(name, str) for name in names):
        raise ValidationFailed({"names": f"Send a list of up to {MAX_DELETE_NAMES} stored names."})
    if steps and not all(STEP_FILE.match(name) for name in names):
        raise NotAllowed("A machine of a cluster can delete only its step folders' files.")
    if own and job.checkpoint_sources and names:
        # Without this job's file, the next attempt would get the older one of the same name that it started from.
        older = source_checkpoints(store, job.project_id, job.checkpoint_sources)
        names = [name for name in names if check_name(name) not in older]
    keys = [_key(instance, area, name) for name in names]
    for key in keys:
        store.delete(key)
    forget_stored(store, instance.job.project_id, keys)
    return len(keys)


def finish_upload(store: ObjectStore, key: str, upload_id: str, etags: list[str]) -> None:
    if not upload_id or not etags or not all(isinstance(e, str) and e for e in etags):
        raise ValidationFailed({"etags": "Send the ETag of every part, in order."})
    store.complete_multipart_upload(key, upload_id=upload_id, parts=list(enumerate(etags, start=1)))
