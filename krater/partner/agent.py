"""What a partner machine's agent may ask Krater, and nothing more (docs/compute/partner.md "The agent").

The agent on each partner machine polls Krater over HTTPS; Krater never connects into the partner's network. (The
site's machines do connect to each other, for models, when an admin turns that on: `krater.partner.model_sharing`.) It
authenticates with its machine's own token, which it asks for with its site's token (`ask_for_token`,
`krater.partner.machine_tokens`). A machine from before these tokens may poll with the site's until it asks. Each poll:

- says what the machine is (an opaque machine key, never a host name; its GPUs, CUDA and free disk) and whether the
  partner lets Krater use it now (`available`; false takes back every job on it);
- may say what the machine's own use is (`use`, `krater.compute.machine_use`), never while the partner uses it or
  outside the site's hours;
- reports each of its jobs' phase: `starting`, `running`, `exited` or `interrupted`, the last one with
  `image_unverified` when the job's image failed the machine's check;
- gets back the work Krater gives the machine, and which jobs to stop. A job's environment, which holds its runner's
  token, is sent until the agent first reports the job, and Krater drops its copy then. Until the job runs, each answer
  also has a fresh, short link to the job's SIF.

`stop_by` is when the site's window closes (now, while it's closed): the agent stops its jobs by then even when Krater
can't be reached. A machine without a token of its own that an admin has yet to approve gets no jobs.
Framework-free; `krater.web.routers.partner_agent` maps it onto HTTP.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from krater import providers
from krater.config import get_settings
from krater.compute import clusters, machine_use, model_parts, moves, relays, sif
from krater.models import (
    ComputeCluster,
    ComputeInstance,
    ComputeJob,
    ComputeJobState,
    PartnerAssignment,
    PartnerMachine,
)
from krater.models.compute_cluster import ACTIVE_CLUSTER_STATES
from krater.partner import loans, machine_tokens, model_sharing, models_ahead
from krater.partner.client import (
    AGENT_FRESH,
    AGENT_PHASES,
    ENDING_PHASES,
    LOST,
    UNVERIFIED,
    WITHHELD,
    checks_out,
    could_run,
)
from krater.partner.sites import BusyTimes, Site, Sites
from krater.providers import gpus
from krater.services import provider_settings, queue_priority
from krater.services.errors import NotAllowed, ValidationFailed
from krater.signing_keys import MAX_KEYS
from krater.storage import ObjectStore

logger = logging.getLogger(__name__)

#: How often the agent polls.
POLL_SECONDS = 30
#: How often it polls with a free GPU, when it may have work: a job that got this machine starts at its next poll.
FREE_SECONDS = 10
#: How often it polls while a cluster gets its machines, or another one for a machine it lost: all of them wait. Also
#: while a job of the machine's ends: its GPUs are free once a poll leaves the job out.
HURRY_SECONDS = 5
#: How long after its last report a job that the agent leaves out of its polls counts as lost, at the earliest.
LOST_AFTER = timedelta(seconds=2 * POLL_SECONDS)
#: How long a link to a SIF starts downloads: ten polls. A download that has started goes on after it.
SIF_URL_SECONDS = 300
#: Of the queue, a machine gets the images of this many jobs in advance, and looks at this many.
AHEAD_IMAGES = 2
AHEAD_JOBS = 50
#: The furthest `stop_by` while Krater doesn't know when the partner is busy (its portal just started, say). Each poll
#: moves it on, so running jobs carry on; if Krater goes away too, they stop soon and not at the window's end.
UNKNOWN_STOP = timedelta(minutes=30)
MACHINE_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
#: `krater.signing_keys.key_id`.
IMAGE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_GPUS = 16
MAX_JOBS = 16
MAX_CLUSTERS = 64
MAX_IMAGES = 64
#: The projects whose shared folders a report may name.
MAX_PROJECTS = 256
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
#: Machines one site may register; a new machine key past it is refused.
MAX_MACHINES = 256
#: The largest GPU memory (MB) and free disk (GB) Krater records; past them a figure is surely wrong.
MAX_MEMORY_MB = 1_000_000
MAX_DISK_GB = 1_000_000

#: Busy times for `stop_by`, kept between requests to this process.
_busy = BusyTimes()


@dataclass(frozen=True)
class Report:
    """One of the machine's jobs, as the agent says."""

    id: uuid.UUID
    phase: str
    detail: str | None
    #: It ended because its image failed the machine's check. Nothing of it ran.
    unverified: bool = False


@dataclass(frozen=True)
class Poll:
    machine_key: str
    gpu_name: str
    num_gpus: int
    gpu_ram_mb: int | None
    cuda: str | None
    disk_free_gb: int | None
    available: bool
    agent_version: str | None
    jobs: tuple[Report, ...]
    #: The keys that the machine checks each image's signature against. An older agent sends none.
    image_keys: tuple[str, ...] = ()
    #: The clusters whose checkpoint copies are on it. An older agent has none.
    clusters: tuple[uuid.UUID, ...] = ()
    #: The images on its disk. `None`: an older agent, which also gets none in advance.
    images: tuple[str, ...] | None = None
    #: Its agent can download a model before the job that needs it comes.
    fetches_models: bool = False
    #: It can also get one that is stored in parts (from 1.6.0).
    model_parts: bool = False
    #: Its agent can pass models on to the site's other machines, and how they reach it, once it does.
    shares_models: bool = False
    share: dict[str, Any] | None = None
    #: How many servers of the relay its settings name.
    relays: int = 1
    #: Where a machine is that can be lent to staging (`krater.partner.loans`). `None`: it can't.
    loan: str | None = None
    #: The machine's own use. `None`: not said, or nothing usable.
    use: machine_use.Reading | None = None
    #: The plain figures of its disk (`PartnerMachine.disk`). `None`: not said, or not usable.
    disk: dict[str, Any] | None = None
    #: Whether the escape test with a shell held there (docs/compute/shell.md). `None`: an older
    #: agent, which doesn't say.
    shell_proven: bool | None = None


def polling(machine: PartnerMachine, now: datetime) -> bool:
    """Whether `machine`'s agent reported so lately that Krater gives it new jobs."""
    return machine.last_seen_at >= now - AGENT_FRESH


def _text(value: object, limit: int) -> str | None:
    if value is None:
        return None
    # Postgres takes no NUL and no half of a surrogate pair (JSON can carry both).
    text = str(value).replace("\x00", "").encode("utf-8", "ignore").decode("utf-8").strip()
    return text[:limit] or None


def _whole(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _ids(value: object, most: int) -> tuple[uuid.UUID, ...]:
    found = []
    for item in value[:most] if isinstance(value, list) else []:
        try:
            found.append(uuid.UUID(item))
        except (ValueError, AttributeError, TypeError):
            continue
    return tuple(found)


def _sums(value: list) -> tuple[str, ...]:
    return tuple(sorted({s for s in value[:MAX_IMAGES] if isinstance(s, str) and SHA256_RE.fullmatch(s)}))


def _disk(value: object) -> dict[str, Any] | None:
    """The figures of the disk, only as a whole: without one of them Krater could count too little for a job."""
    if not isinstance(value, dict):
        return None
    free, shared, left = value.get("free_gb"), value.get("shared_gb"), value.get("shared_left_gb")
    here, images = value.get("projects_here"), value.get("images_in_use")
    if not _whole(free, 0, MAX_DISK_GB) or not _whole(shared, 0, MAX_DISK_GB) or not isinstance(left, dict):
        return None
    if len(left) > MAX_PROJECTS or not isinstance(images, list) or not isinstance(here, list):
        return None
    known = {key: gb for key, gb in left.items() if _ids([key], 1) and _whole(gb, 0, shared)}
    return {
        "free_gb": free,
        "shared_gb": shared,
        "shared_left_gb": known,
        "projects_here": [str(each) for each in _ids(here, MAX_JOBS)],
        "images_in_use": list(_sums(images)),
    }


def parse(body: dict[str, Any]) -> Poll:
    """The poll's body, checked. Raises `ValidationFailed`."""
    errors: dict[str, str] = {}
    machine_key = body.get("machine")
    if not isinstance(machine_key, str) or not MACHINE_KEY_RE.fullmatch(machine_key):
        errors["machine"] = "Give the machine key: 1 to 64 letters, digits, dots, dashes or underscores."
    raw_gpus = body.get("gpus")
    if not isinstance(raw_gpus, list) or not 1 <= len(raw_gpus) <= MAX_GPUS:
        errors["gpus"] = f"List the machine's GPUs (1 to {MAX_GPUS})."
        raw_gpus = []
    names, memory = set(), []
    for item in raw_gpus:
        name = _text(item.get("name"), 64) if isinstance(item, dict) and isinstance(item.get("name"), str) else None
        if name is None:
            errors["gpus"] = "Each GPU needs a name."
            break
        names.add(gpus.canonical(name) or name)
        if _whole(item.get("memory_mb"), 1, MAX_MEMORY_MB):
            memory.append(item["memory_mb"])
    if len(names) > 1:
        errors["gpus"] = "Krater runs machines with one GPU model each."
    raw_jobs = body.get("jobs") or []
    reports = []
    if not isinstance(raw_jobs, list) or len(raw_jobs) > MAX_JOBS:
        errors["jobs"] = f"List at most {MAX_JOBS} jobs."
        raw_jobs = []
    for item in raw_jobs:
        try:
            job_id = uuid.UUID(str(item.get("id")))
        except (ValueError, AttributeError):
            errors["jobs"] = "Each job needs the id Krater gave it."
            break
        if item.get("phase") not in AGENT_PHASES:
            errors["jobs"] = f"A job's phase is one of {', '.join(AGENT_PHASES)}."
            break
        unverified = item.get("image_unverified") is True and item["phase"] == "interrupted"
        detail = _text(item.get("detail"), 300)
        reports.append(Report(id=job_id, phase=item["phase"], detail=detail, unverified=unverified))
    image_keys = body.get("image_keys") or []
    if (
        not isinstance(image_keys, list)
        or len(image_keys) > MAX_KEYS
        or not all(isinstance(each, str) and IMAGE_KEY_RE.fullmatch(each) for each in image_keys)
    ):
        errors["image_keys"] = f"List the ids of at most {MAX_KEYS} keys."
        image_keys = []
    disk = body.get("disk_free_gb")
    available = body.get("available", True)
    if not isinstance(available, bool):
        errors["available"] = "Say true or false."
    if errors:
        raise ValidationFailed(errors)
    return Poll(
        machine_key=machine_key,
        gpu_name=next(iter(names)),
        num_gpus=len(raw_gpus),
        gpu_ram_mb=min(memory) if memory else None,
        cuda=_text(body.get("cuda"), 16),
        disk_free_gb=disk if _whole(disk, 0, MAX_DISK_GB) else None,
        available=available,
        agent_version=_text(body.get("agent_version"), 32),
        jobs=tuple(reports),
        image_keys=tuple(image_keys),
        clusters=_ids(body.get("clusters"), MAX_CLUSTERS),
        images=_sums(body["images"]) if isinstance(body.get("images"), list) else None,
        fetches_models=body.get("fetches_models") is True,
        model_parts=body.get("model_parts") is True,
        shares_models=body.get("shares_models") is True,
        share=model_sharing.parse(body.get("share")),
        relays=body["relays"] if _whole(body.get("relays"), 1, relays.MOST) else 1,
        loan=body["loan"] if body.get("loan") in loans.STATES else None,
        use=machine_use.parse(body.get("use")),
        disk=_disk(body.get("disk")),
        shell_proven=body["shell_proven"] is True if "shell_proven" in body else None,
    )


def ask_for_token(session: Session, sites: Sites, token: str, body: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    """The agent asks for a token of its machine's own: `body` is a poll's with `token_sha256`, and `token` the site's.
    Answers with one of `machine_tokens`' words. Raises as `poll`. Commits."""
    site = sites.for_token(token)
    if site is None:
        raise NotAllowed("No live partner site has this token.")
    machine = _machine(session, site.code, parse(body), now)
    state = machine_tokens.ask(session, machine, body.get("token_sha256"), now=now)
    session.commit()
    return {"state": state}


def _sign_in(session: Session, sites: Sites, token: str, body: dict[str, Any]) -> tuple[Site, Poll, bool]:
    """The live site and the checked report of the agent whose `token` this is, and whether it is the machine's own
    token rather than the site's."""
    site = sites.for_token(token)
    own = machine_tokens.machine_for(session, sites, token) if site is None else None
    if site is None and own is None:
        raise NotAllowed("No live partner site or machine has this token.")
    report = parse(body)
    if own is not None:
        site, machine = own
        if machine.machine_key != report.machine_key:
            logger.warning("krater.partner: the token of %s was used for another machine", machine.name)
            raise NotAllowed("This token is another machine's.")
    return site, report, own is not None


def _check_token(session: Session, machine: PartnerMachine, token: str, now: datetime, *, own: bool) -> None:
    """Under the machine's lock, so that a token which an admin cancelled in the meantime gets nothing any more."""
    if own:
        if machine.token_sha256 != machine_tokens.digest(token):
            raise NotAllowed("No live partner site or machine has this token.")
    elif machine.token_sha256 is not None:
        machine_tokens.refuse_site_token(machine, now=now)
        session.commit()
        raise NotAllowed("This machine has a token of its own, so the site's doesn't work for it.")


def poll(
    session: Session,
    sites: Sites,
    token: str,
    body: dict[str, Any],
    *,
    store: ObjectStore,
    now: datetime,
    runner_sha256: str | None = None,
    freed: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Record what the agent says and answer with the machine's work. `store` holds the jobs' SIF files, and
    `runner_sha256` is the checksum of the runner Krater serves now (`None`: keep the assignment's). `freed` is called
    when a job ended here or its GPUs became free while others wait, so that the scheduler can look at once. Raises
    `NotAllowed` for a token that isn't this machine's, `ValidationFailed` for a body Krater can't read."""
    site, report, own = _sign_in(session, sites, token, body)
    # Before any lock: a busy source may be slow.
    busy, known = _busy.get(site, now)
    closes = site.open_until(now, busy)
    if closes is not None and not known:
        closes = min(closes, now + UNKNOWN_STOP)
    machine = _machine(session, site.code, report, now)
    _check_token(session, machine, token, now, own=own)
    # Without a token it gets no jobs and keeps none, as when the partner takes it back.
    takes_jobs = report.available and machine.trusted
    previous_poll = machine.last_seen_at
    machine.gpu_name, machine.num_gpus, machine.gpu_ram_mb = report.gpu_name, report.num_gpus, report.gpu_ram_mb
    machine.cuda, machine.disk_free_gb, machine.disk = report.cuda, report.disk_free_gb, report.disk
    machine.available, machine.agent_version, machine.last_seen_at = report.available, report.agent_version, now
    machine.image_keys = list(report.image_keys)
    machine.loan = report.loan
    over = clusters.over_ones(session, report.clusters)
    machine.clusters = sorted(str(each) for each in report.clusters if each not in over)
    machine.images = list(report.images or ())
    share_port = model_sharing.port(session) if takes_jobs and closes is not None and report.shares_models else None
    model_sharing.record(session, machine, report.share if share_port is not None else None)
    machine.shell_proven = report.shell_proven
    machine_use.record(session, machine, report.use, hours=closes is not None, now=now)
    session.flush()

    live = {
        row.id: row
        for row in session.scalars(
            sa.select(PartnerAssignment)
            .where(PartnerAssignment.machine_id == machine.id, PartnerAssignment.ended_at.is_(None))
            .order_by(PartnerAssignment.created_at)
            # Against a destroy in the meantime: it would free the GPUs of a job this answer still hands out.
            .with_for_update(of=PartnerAssignment)
        )
    }
    reported = {item.id for item in report.jobs}
    # An ended job's GPUs are free once the agent stops reporting it, and held again if it reports the job after all
    # (one it had lost track of): its processes still run on them.
    stopping: set[int] = set()
    ended = False
    for row in session.scalars(
        sa.select(PartnerAssignment).where(
            PartnerAssignment.machine_id == machine.id,
            PartnerAssignment.ended_at.is_not(None),
            sa.or_(PartnerAssignment.released_at.is_(None), PartnerAssignment.id.in_(reported)),
        )
    ):
        row.released_at = None if row.id in reported else now
        ended = ended or row.id not in reported
        if row.id in reported:
            row.stop_told_at = row.stop_told_at or now  # it is in this answer's `stop`
            stopping.update(row.gpu_indexes)
    started = _started(session, live)
    stop = []
    for item in report.jobs:
        row = live.get(item.id)
        if row is None:
            stop.append(str(item.id))  # ended, or never this machine's
            continue
        # An ending is final: a job told to stop still reports `running` until its process is down.
        if row.agent_phase not in ENDING_PHASES:
            row.agent_phase = UNVERIFIED if item.unverified else item.phase
            ended = ended or item.phase in ENDING_PHASES
        row.agent_detail, row.agent_seen_at = item.detail, now
        # The agent has the job: Krater no longer keeps its runner's token.
        row.launch_env = None
        if item.phase == "running" and row.running_at is None:
            row.running_at = now
        if not takes_jobs and row.agent_phase not in ENDING_PHASES:
            # Told to stop below: it stays ended even if the machine is free again before the next pass.
            row.agent_phase = "interrupted"
        if item.detail and item.phase in ENDING_PHASES:
            logger.info("krater.partner: %s: %s %s: %s", site.code, row.label, item.phase, item.detail)
    for row in live.values():
        if row.id not in reported and row.agent_phase not in ENDING_PHASES and _lost(row, previous_poll, now):
            row.agent_phase = LOST if takes_jobs else "interrupted"
            logger.warning("krater.partner: %s: the agent no longer reports %s", site.code, row.label)
    jobs = []
    shares = provider_settings.get(session, "partner").relay_shares
    for row in live.values():
        if not takes_jobs or row.agent_phase in ENDING_PHASES:
            # Ended on the machine, or the machine takes no jobs now: the next pass ends it in Krater too.
            if row.id in reported:
                stop.append(str(row.id))
            continue
        if row.agent_seen_at is None and stopping.intersection(row.gpu_indexes):
            continue  # assigned while its GPUs looked free: the agent gets it once the old job is gone
        if row.agent_seen_at is None and not _would_run(machine, row):
            # The machine's keys changed since the assignment, and it would refuse the image. The job goes elsewhere.
            row.agent_phase = WITHHELD
            logger.info(
                "krater.partner: %s: %s doesn't run an image of %s's key", site.code, machine.machine_key, row.label
            )
            continue
        ran = row.running_at is not None or row.id in started
        if runner_sha256 is not None and not ran and row.launch.get("runner_sha256") != runner_sha256:
            # A deploy since the assignment: only the new runner can be downloaded.
            row.launch = {**row.launch, "runner_sha256": runner_sha256}
        job = {
            "id": str(row.id),
            "label": row.label,
            "gpu_indexes": row.gpu_indexes,
            "disk_gb": row.disk_gb,
            **{key: value for key, value in row.launch.items() if not key.startswith("sif_")},
            "runner_sha256": row.launch.get("runner_sha256"),
            "sif": _sif(row, store, now, link=not ran),
            "relays": relays.for_job(shares, report.relays, row.id),
            "models": [] if ran else model_sharing.files_of_job(session, row.label),
        }
        if row.launch_env is not None:
            job["env"] = row.launch_env
            row.delivered_at = row.delivered_at or now
        jobs.append(job)
    if live or stopping or reported or not report.available or machine.busy_at is None:
        machine.busy_at = now
    lend = loans.answer(machine, empty=not live and not stopping and not reported, now=now)
    stays = takes_jobs and closes is not None and machine.lend_kind is None
    ahead = _prefetch(session, machine, store) if report.images is not None and stays else []
    model = (
        models_ahead.for_machine(session, store, machine, now=now, in_parts=report.model_parts)
        if report.fetches_models and stays
        else None
    )
    forget = model_sharing.spare_files(session, machine, now=now)  # last: it takes a lock
    leaving = bool(stop) or bool(stopping)
    used = {index for row in live.values() for index in row.gpu_indexes}
    # One that goes to staging or comes back is asked for soon, too.
    free = (
        (stays and len(used) < machine.num_gpus)
        or machine.lend_kind is not None
        or machine.loan not in (None, loans.HOME)
    )
    session.commit()
    if ended and freed is not None and _partner_job_waits(session):
        freed()
    hurry = leaving or clusters.waits_for_machines(session)
    return {
        "poll_seconds": HURRY_SECONDS if hurry else FREE_SECONDS if free else POLL_SECONDS,
        "stop_by": (closes or now).isoformat(),
        "jobs": jobs,
        "stop": stop,
        "prefetch": ahead,
        "prefetch_model": model,
        "lend": lend,
        "relays": relays.order(shares, report.relays),
        "share": {"port": share_port} if share_port is not None else None,
        "forget_files": forget,
        "forget_clusters": sorted(str(each) for each in over),
    }


def _would_run(machine: PartnerMachine, row: PartnerAssignment) -> bool:
    must_verify = bool(get_settings().compute_image_signing_keys)
    return row.launch.get("sif_key") is None or checks_out(
        machine, row.launch.get("sif_signed_by"), must_verify=must_verify
    )


def source(session: Session, sites: Sites, token: str, body: dict[str, Any], *, now: datetime) -> dict[str, Any]:
    """Where the agent of the machine with this `token` gets a file of a model that it downloads for a job that waits
    (`model_sharing.source`). Raises `NotAllowed`. Commits."""
    signed = machine_tokens.machine_for(session, sites, token)
    if signed is None:
        raise NotAllowed("No live partner machine has this token.")
    _, machine = signed
    file_id = body.get("file")
    model = model_sharing.model_ahead(session, machine, file_id) if isinstance(file_id, str) else None
    answer = model_sharing.source(session, machine, model, body, now=now)
    session.commit()
    return answer


def parts(session: Session, store: ObjectStore, sites: Sites, token: str, body: dict[str, Any]) -> dict[str, Any]:
    """The stored parts of a file of the model that the machine with this `token` downloads for a job that waits
    (`model_parts.answer`). Raises `NotAllowed` and `ValidationFailed`."""
    signed = machine_tokens.machine_for(session, sites, token)
    if signed is None:
        raise NotAllowed("No live partner machine has this token.")
    file_id = body.get("file")
    model = model_sharing.model_ahead(session, signed[1], file_id) if isinstance(file_id, str) else None
    return model_parts.answer(session, store, model, body)


def _partner_job_waits(session: Session) -> bool:
    waiting = sa.select(ComputeJob.id).where(
        ComputeJob.provider == "partner", ComputeJob.state == ComputeJobState.QUEUED
    )
    return session.scalar(waiting.limit(1)) is not None


def _lost(row: PartnerAssignment, previous_poll: datetime, now: datetime) -> bool:
    """Whether the agent had `row`'s job and lost it: this poll and the one before leave it out, and its last report is
    `LOST_AFTER` old. One poll without it may be a mistake. The agent can't start it again, since the job's environment
    was sent once."""
    seen = row.agent_seen_at
    return seen is not None and seen < previous_poll and now - seen >= LOST_AFTER


def _started(session: Session, live: dict[uuid.UUID, PartnerAssignment]) -> set[uuid.UUID]:
    """The assignments in `live` whose runner has reported to Krater, whatever the agent says of them."""
    if not live:
        return set()
    stmt = sa.select(ComputeInstance.provider_instance_id).where(
        ComputeInstance.provider == "partner",
        ComputeInstance.provider_instance_id.in_([str(key) for key in live]),
        ComputeInstance.runner_starts > 0,
    )
    return {uuid.UUID(key) for key in session.scalars(stmt)}


def _sif(row: PartnerAssignment, store: ObjectStore, now: datetime, *, link: bool) -> dict[str, Any] | None:
    """The job's image as the agent gets it: what to check the file against, and until the job runs a `link` to it.

    The link is made for each answer and is nowhere else, neither in the database nor in the log: whoever has it can
    read a private image until it expires. It reads that one file, and only a live job's own machine gets it, and the
    ones that would replace a machine of a cluster (`_prefetch`)."""
    key = row.launch.get("sif_key")
    if key is None:
        return None
    url = None
    if link:
        try:
            url = store.presign_download(key, expires=SIF_URL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - the poll also says what to stop: storage must not break it
            logger.error("krater.partner: %s: no link to the image (%s)", row.label, type(exc).__name__)
    return {
        "sha256": row.launch["sif_sha256"],
        "bytes": row.launch["sif_bytes"],
        "url": url,
        "url_expires_at": (now + timedelta(seconds=SIF_URL_SECONDS)).isoformat() if url is not None else None,
    }


def _clusters_off(session: Session, job: ComputeJob) -> bool:
    if job.cluster is None:
        return False
    most = provider_settings.max_cluster_machines(session, job.provider)
    return most is None or job.cluster.machines > most


def _next_jobs(session: Session, machine: PartnerMachine) -> list[ComputeJob]:
    """The queued jobs that `machine` may get next, first in line first: one for each image, `AHEAD_IMAGES` at most. A
    job that waits for something else than a machine, such as budget, counts too: that may end sooner than a download.
    """
    info = providers.registered()["partner"]
    stmt = (
        sa.select(ComputeJob)
        .where(
            ComputeJob.state == ComputeJobState.QUEUED,
            ComputeJob.provider == "partner",
            ComputeJob.num_gpus <= machine.num_gpus,
        )
        .order_by(*queue_priority.order())
        .limit(AHEAD_JOBS)
    )
    found: dict[str, ComputeJob] = {}
    for job in session.scalars(stmt):
        if len(found) == AHEAD_IMAGES:
            break
        image = sif.for_job(job)
        if image is None or image.sha256 in found or not could_run(machine, job):
            continue
        if provider_settings.allows(session, job.project, info) and not _clusters_off(session, job):
            found[image.sha256] = job
    return list(found.values())


def _prefetch(session: Session, machine: PartnerMachine, store: ObjectStore) -> list[dict[str, Any]]:
    """The images that the machine should have before it gets a job with them. First those of the jobs that move to it
    (`krater.compute.moves`), then those of the running clusters that
    would turn to it if they lost a machine (`cluster_schedule.name_spares`), then those of the next queued jobs that it
    could run. Until it has one, each answer has a new link."""
    ahead = []
    clusters_jobs = [
        cluster.members[0]
        for cluster in session.scalars(
            sa.select(ComputeCluster)
            .where(
                ComputeCluster.provider == "partner",
                ComputeCluster.state.in_(ACTIVE_CLUSTER_STATES),
                ComputeCluster.spares.contains([machine.name]),
            )
            .order_by(ComputeCluster.created_at)
        )
    ]
    for job in [*moves.coming_to(session, machine.name), *clusters_jobs, *_next_jobs(session, machine)]:
        image = sif.for_job(job)
        if image is None or image.sha256 in machine.images or any(each["sha256"] == image.sha256 for each in ahead):
            continue
        try:
            url = store.presign_download(image.key, expires=SIF_URL_SECONDS)
        except Exception as exc:  # noqa: BLE001 - as in `_sif`
            logger.error("krater.partner: %s: no link to an image in advance (%s)", machine.name, type(exc).__name__)
            continue
        ahead.append({"sha256": image.sha256, "bytes": image.bytes, "url": url})
    return ahead


def _machine(session: Session, code: str, report: Poll, now: datetime) -> PartnerMachine:
    """The reporting machine's row, locked; new machines are added (two first polls at once add one row)."""
    where = (PartnerMachine.site_code == code, PartnerMachine.machine_key == report.machine_key)
    locked = sa.select(PartnerMachine).where(*where).with_for_update().execution_options(populate_existing=True)
    machine = session.scalar(locked)
    if machine is not None:
        return machine
    count = session.scalar(sa.select(sa.func.count()).where(PartnerMachine.site_code == code))
    if count >= MAX_MACHINES:
        raise ValidationFailed({"machine": f"A site has at most {MAX_MACHINES} machines."})
    session.execute(
        insert(PartnerMachine)
        .values(
            id=uuid.uuid4(),
            site_code=code,
            machine_key=report.machine_key,
            gpu_name=report.gpu_name,
            num_gpus=report.num_gpus,
            available=False,
            first_seen_at=now,
            last_seen_at=now,
        )
        .on_conflict_do_nothing(index_elements=["site_code", "machine_key"])
    )
    logger.info("krater.partner: %s: new machine %s", code, report.machine_key)
    return session.scalar(locked)


__all__ = [
    "MACHINE_KEY_RE",
    "POLL_SECONDS",
    "Poll",
    "Report",
    "ask_for_token",
    "parse",
    "parts",
    "poll",
    "polling",
    "source",
]
