"""Submitting and cancelling Krater Compute jobs. The scheduler (`krater.compute.scheduler`) does the renting.

Members choose their own target and max prices, within their project's hourly cap. Cancelling only changes the job's
state; the scheduler destroys any machine a finished job still has on its next pass.

Vast bills data into and out of a machine per GB on top of the hourly price. A member may estimate the data their
job moves; when that could cost a large share of the budget at the transfer price cap (the most Krater pays per GB),
submitting needs their confirmation (`transfer_estimate`, `ConfirmationRequired`).
"""

from __future__ import annotations

import math
import re
import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.compute import image_copy, image_import, image_scan, sif, sif_upload
from krater.config import get_settings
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
    ImageImport,
    Project,
    SifUpload,
)
from krater.models.compute_job import ACTIVE_JOB_STATES, FINISHED_JOB_STATES, one_row_each
from krater.providers import gpus
from krater.registry import DOCKER_HUB, ImageUnavailable, Registry, RegistryError, WrongPlatform, parse_reference
from krater.services import (
    audit,
    budget,
    clearance,
    compute_halt,
    compute_inputs,
    compute_settings,
    definition_files,
    funding_holds,
    image_checks,
    job_models,
    machine_fit,
    private_keys,
    provider_settings,
    smoke,
    sweeps,
    teams,
    workspaces,
)
from krater.services.actor import Actor
from krater.services.errors import ConfirmationRequired, InvalidState, NotAllowed, TooFewMachines, ValidationFailed
from krater.services.launch_rules import LAUNCHABLE_STATUSES
from krater.storage import ObjectStore
from krater.weave import WeaveClient

MICROUSD_PER_CENT = 10_000
#: How a stop the member asked for is described; a stop Krater decided on (idle, a silent runner) gets a Slack notice.
MEMBER_STOP_PREFIX = "stopped by "
#: `actor=None` audit events about a member's box, posted to the project channel by `krater.services.slack_notify`.
AUDIT_BOX_STOPPED = "compute_box_stopped"
AUDIT_BOX_DESTROY_SOON = "compute_box_destroy_soon"
AUDIT_BOX_DESTROYED = "compute_box_destroyed"
#: `actor=None`: a job's data transfer has cost a large share of its project's budget (`krater.compute.reconcile`).
AUDIT_TRANSFER_WARNING = "compute_transfer_warning"
#: A batch job ended (succeeded, failed, or was stopped by Krater or an admin): a notice in its project's channel.
AUDIT_JOB_ENDED = "compute_job_ended"
#: The highest spend cap a job can set: far above any real job, low enough to catch a typo's extra zeros.
MAX_SPEND_CAP_CENTS = 100_000_00
#: A batch job's GPU sat nearly unused for the policy's idle warning time.
AUDIT_JOB_IDLE = "compute_job_idle"
#: A running job's checkpoints stopped reaching storage (`krater.compute.checkpoint_watch`).
AUDIT_CHECKPOINT_OVERDUE = "compute_checkpoint_overdue"
#: How a member's own cancel reads (`cancel_job`): no channel notice for it, they know.
MEMBER_CANCEL_REASON = "Cancelled by a team member."
#: Machines that hold a place under a project's "machines at once" limit (`max_machines`): all but a stopped box
#: that nobody asked to resume (`machines_in_use`).
LIMITED_STATES = (
    ComputeInstanceState.CREATING,
    ComputeInstanceState.PROVISIONING,
    ComputeInstanceState.RUNNING,
    ComputeInstanceState.PAUSED,
)
IN_USE = sa.or_(
    ComputeInstance.state.in_(LIMITED_STATES),
    sa.and_(ComputeInstance.state == ComputeInstanceState.STOPPED, ComputeInstance.start_requested_at.is_not(None)),
)
_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._\-/:@]*$")
#: What the job form starts with: public, with a shell and Python, and PyTorch with CUDA for a GPU. A box that needs
#: none of that can use `ubuntu:24.04`, a much smaller pull. CUDA 12.8 or later, because the RTX 50 series (often the
#: cheapest offers) has no kernels in older PyTorch builds ("no kernel image is available"); this one ran on an RTX
#: 5060 Ti in the 2026-11-19 staging test.
DEFAULT_IMAGE = "pytorch/pytorch:2.7.1-cuda12.8-cudnn9-runtime"
_EXAMPLE_IMAGES = f"such as {DEFAULT_IMAGE} or python:3.12-slim"
#: Docker Hub's images with none of curl, wget and Python in any tag: a job's machine can't fetch Krater's runner there
#: (`krater.compute.launch`), so the job never starts, and costs money until Krater gives up. A box is set up by
#: the provider, which installs what it needs.
_BARE_IMAGES = frozenset({"library/ubuntu", "library/debian"})
#: A web address someone pasted for an image: Docker Hub's and GitHub's pages, or any URL.
_LINK_RE = re.compile(r"^(?:[a-z]+://|(?:www\.)?(?:hub\.docker\.com|github\.com)/)", re.IGNORECASE)


def _image_from_link(link: str) -> str | None:
    """The image a Docker Hub or GitHub package page is about, if `link` is one, else None."""
    path = re.sub(r"^[a-z]+://", "", link.strip(), flags=re.IGNORECASE).split("?")[0].split("#")[0].strip("/")
    host, _, path = path.partition("/")
    parts = [part for part in path.split("/") if part]
    host = host.lower().removeprefix("www.")
    if host == "hub.docker.com":
        if len(parts) >= 2 and parts[0] == "_":  # an official image: hub.docker.com/_/ubuntu
            return parts[1].lower()
        if len(parts) >= 3 and parts[0] == "r":  # hub.docker.com/r/pytorch/pytorch
            return f"{parts[1]}/{parts[2]}".lower()
        if len(parts) >= 4 and parts[0] == "layers":  # a tag's page: hub.docker.com/layers/<owner>/<name>/<tag>/...
            name = parts[2] if parts[1] == "library" else f"{parts[1]}/{parts[2]}"
            return f"{name}:{parts[3]}".lower()
    if host == "github.com" and len(parts) >= 5 and parts[2:4] == ["pkgs", "container"]:
        return f"ghcr.io/{parts[0]}/{parts[4]}".lower()  # github.com/<owner>/<repo>/pkgs/container/<name>
    return None


def image_error(image: str) -> str | None:
    """What's wrong with `image` as written (a link, a pasted `docker pull`, not a name Docker reads), or None."""
    if _LINK_RE.match(image):
        named = _image_from_link(image)
        if named:
            return f"Enter the image's name, not a web address: for that page, {named}, with a tag if you need one."
        return f"Enter the image's name, not a web address, {_EXAMPLE_IMAGES}."
    pull = re.match(r"^docker\s+pull\s+(\S+)$", image.strip(), re.IGNORECASE)
    if pull:
        return f"Enter only the image's name: {pull.group(1)}."
    if not _IMAGE_RE.match(image) or len(image) > 500:
        return f"Enter a container image's name, {_EXAMPLE_IMAGES}. Image names are lowercase."
    try:
        parse_reference(image)
    except RegistryError:
        return f"{image} isn't an image name Docker can read. Enter one {_EXAMPLE_IMAGES}."
    return None


def bare_image_error(image: str) -> str | None:
    """Says so when a job can't start on `image`, whose name `image_error` found fine."""
    named = parse_reference(image)
    if named.registry != DOCKER_HUB or named.repository not in _BARE_IMAGES:
        return None
    return (
        f"A job can't start on plain {named.repository.removeprefix('library/')}: it has none of curl, wget and "
        "Python, and Krater needs one of them. Use python:3.12-slim, or build an image of your own on it. (A box can "
        "use it.)"
    )


def check_image(
    registry: Registry | None,
    image: str,
    *,
    spec: JobSpec | None = None,
    session: Session | None = None,
    now: datetime | None = None,
) -> image_checks.ImageReport:
    """Raise `ValidationFailed` when `image`'s registry says no one can pull it without signing in (it doesn't exist,
    the tag is wrong, or it's private): a machine would be rented only to be refused the same. In production
    (2026-11-12) a box named the guide's example image with a full stop after it. When the registry can't be asked
    (down, rate-limiting, a host Krater won't reach) the job goes ahead: the scheduler still fails it as soon as a
    machine's pull is refused (`krater.compute.scheduler.pull_refused`)."""
    if registry is None:
        return image_checks.ImageReport()
    try:
        details = image_checks.describe(registry, image, session=session, now=now or datetime.now(UTC))
    except WrongPlatform as exc:
        raise ValidationFailed({"image": f"{image} can't run on Krater's machines: {exc}"}) from None
    except ImageUnavailable as exc:
        raise ValidationFailed(
            {
                "image": f"{image} can't be pulled: {exc} Check its name and tag, and that it's public: machines "
                "pull it without signing in."
            }
        ) from None
    except RegistryError:
        details = None
    # Certain to fail: refused. Likely to: warnings (`krater.services.image_checks`).
    if details is not None and (problem := image_checks.platform_problem(details)) is not None:
        raise ValidationFailed({"image": f"{image} can't run on Krater's machines: {problem}"})
    if spec is not None and details is not None and details.size_bytes > spec.disk_gb * image_checks.BYTES_PER_GB:
        raise ValidationFailed(
            {
                "disk_gb": f"The image alone is {details.size_bytes / image_checks.BYTES_PER_GB:.1f} GB compressed, "
                f"more than {spec.disk_gb} GB of disk. Ask for at least "
                f"{math.ceil(details.size_bytes * image_checks.UNPACKED_FACTOR / image_checks.BYTES_PER_GB) + 10} GB."
            }
        )
    warnings = (
        image_checks.warnings_for(
            details, image, command=spec.command, gpu_names=tuple(spec.gpu_names), disk_gb=spec.disk_gb
        )
        if spec is not None
        else []
    )
    return image_checks.ImageReport(
        warnings=warnings,
        cuda=image_checks.cuda_version(details, image),
        size_bytes=details.size_bytes if details is not None else None,
        digest=details.digest if details is not None else None,
    )


#: The event a job's image checks write for each warning (`krater.services.image_checks`).
IMAGE_WARNING = "image_warning"

#: The most data a job may say it moves each way, in GB (100 TB).
MAX_DATA_GB = 100_000
#: How often a job's runner uploads its changed checkpoint files, in minutes, unless the job chooses its own interval.
#: The same as `krater.compute.runner_api.CHECKPOINT_SYNC_SECONDS`, which a test keeps in step.
DEFAULT_CHECKPOINT_UPLOAD_MINUTES = 10
MAX_CHECKPOINT_UPLOAD_MINUTES = 60
#: The most CPU cores and memory (GB) a job may ask for.
MAX_CPU_CORES = 512
MAX_MEMORY_GB = 4096


@dataclass(frozen=True)
class JobSpec:
    """What a member asks for. Prices are full hourly cost (GPU plus disk), in micro-dollars."""

    name: str
    image: str
    target_microusd: int
    max_microusd: int
    command: str | None = None
    kind: ComputeJobKind = ComputeJobKind.JOB
    gpu_names: tuple[str, ...] = ()
    min_gpu_ram_gb: int | None = None
    # 0: CPU only (no GPU models or GPU memory), on a provider with `ProviderInfo.cpu_only`, with `cpu_cores` given.
    num_gpus: int = 1
    # CPU cores (required for CPU only; a minimum for a GPU job) and memory, GB (an optional minimum).
    cpu_cores: int | None = None
    memory_gb: int | None = None
    disk_gb: int = 32
    interruptible: bool = True
    max_wait_minutes: int = 12 * 60
    on_max_wait: ComputeEscalation = ComputeEscalation.KEEP_WAITING
    max_runtime_minutes: int = 8 * 60
    on_outbid: ComputeOutbid = ComputeOutbid.MOVE
    # The member's estimate of the data moved into and out of the machine, in GB; `None` for no estimate.
    data_in_gb: int | None = None
    data_out_gb: int | None = None
    # Names (or folders ending in /) from the project's inputs to copy onto the machine (`compute_inputs`).
    inputs: tuple[str, ...] = ()
    # Start from the stored checkpoints of this finished job of the project: its id, or the first characters of it.
    checkpoints_from: str | None = None
    # Set by `prepare`, not by the member (`compute_inputs.start_from`).
    checkpoint_sources: tuple[str, ...] = ()
    checkpoint_bytes: int = 0
    # The model whose weights the machines get before the command (`krater.services.job_models`): `owner/name` on
    # Hugging Face, or a folder of the inputs. `split_model`: each machine of a cluster gets only its own layers.
    model: str | None = None
    split_model: bool = False
    # Set by `job_models.choose`, not by the member: the model's row, and the most that one machine stores of it.
    model_id: uuid.UUID | None = None
    model_bytes: int = 0
    # A smoke test of this many minutes (`krater.services.smoke`); None for the full run.
    smoke_minutes: int | None = None
    # Upload changed checkpoint files every this many minutes; None for the default. More often loses less work when
    # the job has to move to another machine, and costs more data out (Vast bills it per GB).
    checkpoint_upload_minutes: int | None = None
    # Stop once the job has cost this many cents (a box: stop it); None for no cap of its own.
    max_spend_cents: int | None = None
    # A box's /workspace (`krater.services.workspaces`): continue this workspace of the project, or (None) start a new
    # one, named `workspace_name` (the box's name if blank). `end_holder`: end the stopped box that still holds the
    # workspace, so this one can continue it.
    workspace_id: uuid.UUID | None = None
    workspace_name: str | None = None
    end_holder: bool = False
    # Set from the image's checks, not by the member: the CUDA major version a machine's driver must support.
    min_cuda_major: int | None = None
    # Where it runs (`krater.providers`, by name). `None`: the only provider the project may use; required when it
    # may use several (`provider_settings.resolve`).
    provider: str | None = None
    # Run a SIF built from this approved definition file of the project, not an image (`definition_files`). `image` is
    # then the file's label.
    definition_id: uuid.UUID | None = None
    # Run a SIF that the project's team uploaded (`krater.compute.sif_upload`), in the same way.
    sif_id: uuid.UUID | None = None
    # A cluster job (docs/compute/clusters.md): it runs on this many machines together, each of them whole.
    machines: int = 1
    # The commands of the machines, by number from 1, that run another one than `command`.
    machine_commands: Mapping[int, str] = field(default_factory=dict)

    @property
    def needs_store(self) -> bool:
        """Whether checking it takes a look at the project's stored files."""
        return bool(self.inputs or self.model or self.checkpoints_from)


@dataclass(frozen=True)
class TransferEstimate:
    """The most a job's estimated data transfer can cost: its GB in and out at the transfer price cap. For several
    `jobs` queued together, all of theirs."""

    in_gb: int
    out_gb: int
    cap_microusd_per_gb: int
    cost_cents: int
    budget_cents: int
    remaining_cents: int
    warn_percent: int
    jobs: int = 1

    @property
    def percent_of_budget(self) -> int:
        return math.ceil(self.cost_cents * 100 / self.budget_cents) if self.budget_cents > 0 else 100

    @property
    def needs_confirmation(self) -> bool:
        if self.cost_cents <= 0:
            return False
        return self.percent_of_budget >= self.warn_percent or self.cost_cents > max(self.remaining_cents, 0)

    def message(self) -> str:
        per_tb = self.cap_microusd_per_gb / 1_000
        text = (
            f"This job's data transfer could cost up to ${self.cost_cents / 100:,.2f}: {self.in_gb:,} GB into the "
            f"machine and {self.out_gb:,} GB out, at up to ${per_tb:,.2f} per TB each way (the most Krater pays). "
        )
        if self.jobs > 1:
            text = (
                f"The data transfer of these {self.jobs} jobs could cost up to ${self.cost_cents / 100:,.2f} in all: "
                f"{self.in_gb:,} GB into the machines and {self.out_gb:,} GB out, at up to ${per_tb:,.2f} per TB each "
                "way (the most Krater pays). "
            )
        if self.cost_cents > max(self.remaining_cents, 0):
            text += f"That's more than the ${max(self.remaining_cents, 0) / 100:,.2f} left in the project's budget. "
        else:
            text += f"That's {self.percent_of_budget}% of the project's ${self.budget_cents / 100:,.2f} budget. "
        return text + (
            "It is billed on top of the hourly price, and each move to another machine pulls the image and "
            "restores checkpoints again."
        )


def transfer_estimate(
    session: Session, project: Project, spec: JobSpec, *, inputs_bytes: int = 0, jobs: int = 1
) -> TransferEstimate | None:
    """What `spec`'s estimated data transfer (with its inputs, `inputs_bytes`) could cost at most, for `jobs` like it,
    or `None` without an estimate."""
    if spec.data_in_gb is None and spec.data_out_gb is None and not inputs_bytes:
        return None
    policy = compute_settings.effective_policy(session, project)
    in_gb = jobs * ((spec.data_in_gb or 0) + math.ceil(inputs_bytes / image_checks.BYTES_PER_GB))
    out_gb = jobs * (spec.data_out_gb or 0)
    cost_microusd = (in_gb + out_gb) * policy.transfer_cap_microusd_per_gb
    return TransferEstimate(
        in_gb=in_gb,
        out_gb=out_gb,
        cap_microusd_per_gb=policy.transfer_cap_microusd_per_gb,
        cost_cents=math.ceil(cost_microusd / MICROUSD_PER_CENT),
        budget_cents=budget.ceiling_cents(session, project),
        remaining_cents=budget.remaining_cents(session, project),
        warn_percent=policy.transfer_warn_percent,
        jobs=jobs,
    )


def inputs_size(store: ObjectStore | None, project: Project, spec: JobSpec) -> int:
    """The total size of the inputs, the model and another job's checkpoints that a machine gets for `spec`; raises
    `ValidationFailed` for an input that isn't stored."""
    given = spec.model_bytes + spec.checkpoint_bytes
    if not spec.inputs:
        return given
    if store is None:
        raise ValidationFailed({"inputs": "Krater's storage isn't set up, so a job can't take inputs."})
    return given + compute_inputs.resolve(store, project.id, spec.inputs)


def can_launch_for(actor: Actor, project: Project) -> bool:
    if project.admin_test and not actor.is_admin:
        return False  # they were an admin when it was made (`krater.services.admin_tests`)
    return teams.on_team(project, actor.user.id)


def _start_from(session: Session, project: Project, spec: JobSpec, store: ObjectStore | None) -> JobSpec:
    if not (spec.checkpoints_from or "").strip():
        return replace(spec, checkpoints_from=None, checkpoint_sources=(), checkpoint_bytes=0)
    why = None
    if spec.kind is ComputeJobKind.BOX:
        why = "A box continues a workspace, not a job's checkpoints. Name them as an input instead."
    elif spec.machines != 1:
        why = "A job on several machines can't start from another job's checkpoints. Name them as an input instead."
    elif store is None:
        why = "Krater's storage isn't set up, so a job can't take another one's checkpoints."
    if why is not None:
        raise ValidationFailed({"checkpoints_from": why})
    sources, size = compute_inputs.start_from(session, store, project, spec.checkpoints_from)
    return replace(spec, checkpoints_from=sources[0], checkpoint_sources=sources, checkpoint_bytes=size)


def prepare(
    session: Session, weave_client: object, project: Project, spec: JobSpec, *, store: ObjectStore | None = None
) -> JobSpec:
    """`spec` with what its provider decides: the provider itself when `project` may use only one, and the price where
    it is fixed (`provider_settings.machine_rate`). A member who gives no price there, or a max at or above it, pays the
    fixed one. Finds the model it names too (`job_models.choose`), and the jobs whose files it takes, which need the
    `store`."""
    spec = replace(spec, inputs=compute_inputs.resolve_jobs(session, project, spec.inputs))
    spec = _start_from(session, project, spec, store)
    spec = job_models.choose(session, project, spec, store, now=datetime.now(UTC))
    chosen = provider_settings.resolve(session, weave_client, project, spec.provider)
    if chosen is None:
        return spec
    spec = replace(spec, provider=chosen.name)
    rate = provider_settings.machine_rate(session, chosen.name)
    if rate is None:
        return spec
    if 0 < spec.max_microusd < rate:
        title = chosen.title_for(session, project)
        raise ValidationFailed(
            {"max": f"{title} costs ${rate / 1_000_000:.2f} an hour for each machine. Leave the price out."}
        )
    return replace(spec, target_microusd=rate, max_microusd=rate, on_outbid=ComputeOutbid.MOVE)


def validate_spec(
    spec: JobSpec,
    *,
    cap_cents: int,
    registry: Registry | None = None,
    session: Session | None = None,
    project: Project | None = None,
) -> image_checks.ImageReport:
    """Raise `ValidationFailed` for what `submit_job` would refuse in `spec` itself (for estimating before queueing),
    and, given a `registry`, for an image it refuses (`check_image`). A spec that names a SIF of the team needs the
    `project` and `session` it is for. Returns what the image's checks warn of."""
    _validate(spec, cap_microusd=cap_cents * MICROUSD_PER_CENT, session=session)
    own = _own_sif(session, project, spec)
    return _image_report(registry, spec, own, session=session, now=datetime.now(UTC))


def machine_fit_of(
    session: Session,
    project: Project,
    spec: JobSpec,
    report: image_checks.ImageReport,
    *,
    files_bytes: int,
    jobs: int = 1,
    now: datetime,
) -> machine_fit.Fit | None:
    """How many machines can run a prepared and validated `spec`. `None` where Krater doesn't know its machines."""
    own = _own_sif(session, project, spec)
    image = dict(own=own, digest=report.digest, image_bytes=report.size_bytes)
    return machine_fit.of_spec(session, project, spec, **image, files_bytes=files_bytes, jobs=jobs, now=now)


#: A program's file in a command. The look-behind keeps a long run of letters from being tried from each of them.
_PROGRAM = re.compile(r"(?<![\w.-])([\w.-]{1,200})\.(?:py|sh|ipynb|jl|R|js)\b")


def default_name(session: Session, project_id: uuid.UUID, kind: ComputeJobKind, command: str | None) -> str:
    """What the web form calls a job whose name was left blank: the program that its command runs, so `train` for
    `python src/train.py --lr 3e-4`. Boxes are numbered, since a box's workspace takes its name and outlives it."""
    if kind is ComputeJobKind.BOX:
        boxes = sa.select(sa.func.count()).where(ComputeJob.project_id == project_id, ComputeJob.kind == kind)
        return f"box-{(session.scalar(boxes) or 0) + 1}"
    program = _PROGRAM.search(command or "")
    return program[1] if program else "job"


def count_live(session: Session, project_id: uuid.UUID) -> list[tuple[str, int]]:
    """How many of the project's jobs and boxes run, wait, are paused or stopped: `[("running", 2), ("queued", 1)]`."""
    states = [ComputeJobState.RUNNING, ComputeJobState.STARTING, ComputeJobState.QUEUED]
    states += [ComputeJobState.PAUSED, ComputeJobState.STOPPED]
    stmt = sa.select(ComputeJob.state, sa.func.count()).where(
        ComputeJob.project_id == project_id, ComputeJob.state.in_(states), one_row_each()
    )
    found = {state: count for state, count in session.execute(stmt.group_by(ComputeJob.state))}
    return [(state.value, found[state]) for state in states if state in found]


def _runtime_error(minutes: int, longest: int) -> str | None:
    if 1 <= minutes <= longest:
        return None
    return f"Choose a max runtime of 1 minute to {provider_settings.runtime_text(longest)}."


def _validate(spec: JobSpec, *, cap_microusd: int, session: Session | None = None) -> None:
    errors: dict[str, str] = {}
    if not spec.name.strip() or len(spec.name) > 200:
        errors["name"] = "Give the job a name of up to 200 characters."
    if spec.sif_id is not None:
        if spec.definition_id is not None:
            errors["sif"] = "Choose a definition file or an uploaded SIF, not both."
        elif spec.kind is ComputeJobKind.BOX:
            errors["sif"] = "An uploaded SIF is for jobs, not boxes."
    elif spec.definition_id is not None:
        if spec.kind is ComputeJobKind.BOX:
            errors["definition"] = "A definition file is for jobs, not boxes."
    elif (image_problem := image_error(spec.image)) is not None:
        errors["image"] = image_problem
    elif spec.kind is ComputeJobKind.JOB and (bare := bare_image_error(spec.image)) is not None:
        errors["image"] = bare
    if spec.kind is ComputeJobKind.JOB and (spec.workspace_id is not None or spec.workspace_name or spec.end_holder):
        errors["workspace"] = "Only a box has a workspace."
    if spec.workspace_name:
        try:
            workspaces.check_name(spec.workspace_name)
        except ValidationFailed as exc:
            errors.update(exc.errors)
    if spec.kind is ComputeJobKind.JOB and not (spec.command and spec.command.strip()):
        errors["command"] = "Enter the command to run."
    if spec.command is not None and len(spec.command) > 2000:
        errors["command"] = "The command can be up to 2,000 characters; put longer scripts in the image."
    written = {"name": spec.name, "command": spec.command, "workspace_name": spec.workspace_name}
    errors |= private_keys.errors(written, message=private_keys.FOUND_IN_JOB, refused=errors)
    if spec.num_gpus == 0:
        # CPU only: its cores instead of GPU models (docs/compute/multi-cloud.md 4.9).
        if spec.gpu_names:
            errors["gpu_names"] = "A CPU-only job has no GPU models."
        if spec.min_gpu_ram_gb is not None:
            errors["min_gpu_ram_gb"] = "A CPU-only job has no GPU memory."
        if spec.cpu_cores is None:
            errors["cpu_cores"] = f"Choose how many CPU cores a CPU-only job needs (1 to {MAX_CPU_CORES})."
    elif not 1 <= spec.num_gpus <= 8:
        errors["num_gpus"] = "Choose 1 to 8 GPUs."
    else:
        if not spec.gpu_names and spec.min_gpu_ram_gb is None:
            errors["gpu_names"] = "Choose GPU models, or a minimum amount of GPU memory."
        if spec.min_gpu_ram_gb is not None and not 1 <= spec.min_gpu_ram_gb <= 256:
            errors["min_gpu_ram_gb"] = "Choose 1 to 256 GB of GPU memory."
    if spec.cpu_cores is not None and not 1 <= spec.cpu_cores <= MAX_CPU_CORES:
        errors["cpu_cores"] = f"Choose 1 to {MAX_CPU_CORES} CPU cores."
    if spec.memory_gb is not None and not 1 <= spec.memory_gb <= MAX_MEMORY_GB:
        errors["memory_gb"] = f"Choose 1 to {MAX_MEMORY_GB:,} GB of memory, or leave it blank."
    if not 8 <= spec.disk_gb <= 2000:
        errors["disk_gb"] = "Choose 8 to 2,000 GB of disk."
    if spec.target_microusd <= 0:
        errors["target"] = "Enter a target price above zero."
    elif spec.target_microusd > spec.max_microusd:
        errors["target"] = "The target can't be above the max price."
    if spec.max_microusd > cap_microusd:
        errors["max"] = f"The project's hourly cap is ${cap_microusd / 1_000_000:.2f}/h."
    if not 1 <= spec.max_wait_minutes <= 7 * 24 * 60:
        errors["max_wait_minutes"] = "Choose a max wait of 1 minute to 7 days."
    longest = provider_settings.max_runtime(session, spec.provider or "vast")
    if (too_long := _runtime_error(spec.max_runtime_minutes, longest)) is not None:
        errors["max_runtime_minutes"] = too_long
    for name, value, way in (("data_in_gb", spec.data_in_gb, "into"), ("data_out_gb", spec.data_out_gb, "out of")):
        if value is not None and not 0 <= value <= MAX_DATA_GB:
            errors[name] = f"Estimate 0 to {MAX_DATA_GB:,} GB of data {way} the machine, or leave it blank."
    if spec.on_outbid is ComputeOutbid.HOLD and not spec.interruptible:
        errors["on_outbid"] = "Only interruptible machines are outbid: a limit order needs interruptible."
    if spec.smoke_minutes is not None:
        if spec.kind is ComputeJobKind.BOX:
            errors["smoke_minutes"] = "A smoke test is for jobs: a box already runs until you stop it."
        elif not 1 <= spec.smoke_minutes <= smoke.MAX_SMOKE_MINUTES:
            errors["smoke_minutes"] = f"Choose a smoke test of 1 to {smoke.MAX_SMOKE_MINUTES} minutes."
        elif spec.smoke_minutes >= spec.max_runtime_minutes:
            errors["smoke_minutes"] = "The smoke test must be shorter than the max runtime."
    if spec.checkpoint_upload_minutes is not None:
        if spec.kind is ComputeJobKind.BOX:
            errors["checkpoint_upload_minutes"] = (
                f"A box saves /workspace every {DEFAULT_CHECKPOINT_UPLOAD_MINUTES} minutes; the upload interval is "
                "for jobs."
            )
        elif not 1 <= spec.checkpoint_upload_minutes <= MAX_CHECKPOINT_UPLOAD_MINUTES:
            errors["checkpoint_upload_minutes"] = (
                f"Choose a checkpoint upload every 1 to {MAX_CHECKPOINT_UPLOAD_MINUTES} minutes, or leave it blank for "
                f"every {DEFAULT_CHECKPOINT_UPLOAD_MINUTES}."
            )
    if spec.max_spend_cents is not None and not 1 <= spec.max_spend_cents <= MAX_SPEND_CAP_CENTS:
        errors["max_spend"] = (
            f"Choose a spend cap of $0.01 to ${MAX_SPEND_CAP_CENTS // 100:,}, or leave it blank for none."
        )
    _check_provider(spec, errors)
    _check_machines(session, spec, errors)
    if errors:
        raise ValidationFailed(errors)


def _check_machines(session: Session | None, spec: JobSpec, errors: dict[str, str]) -> None:
    """What only a cluster job has."""
    if spec.machines == 1:
        if spec.machine_commands:
            errors["machine_commands"] = "A command for one machine is for a job on several machines."
        return
    provider = spec_provider(spec)
    most = provider_settings.max_cluster_machines(session, provider.name) if provider is not None else None
    title = provider.title if provider is not None else "Krater"
    if most is None:
        errors["machines"] = f"{title} runs each job on one machine."
    elif not 2 <= spec.machines <= most:
        errors["machines"] = f"Choose 1 to {most} machines."
    elif spec.kind is ComputeJobKind.BOX:
        errors["machines"] = "A box is one machine."
    elif spec.num_gpus == 0:
        errors["num_gpus"] = "The machines of a cluster job have GPUs."
    wrong = [number for number in spec.machine_commands if not 1 <= number <= spec.machines]
    if wrong:
        errors["machine_commands"] = f"The machines are numbered from 1 to {spec.machines}: there is no {wrong[0]}."
    for number, command in spec.machine_commands.items():
        if not command.strip():
            errors["machine_commands"] = f"Enter the command of machine {number}."
        elif len(command) > 2000:
            errors["machine_commands"] = "Each command can be up to 2,000 characters; put longer scripts in the image."
        elif private_keys.errors({"command": command}, message=private_keys.FOUND_IN_JOB):
            errors["machine_commands"] = private_keys.FOUND_IN_JOB


def spec_provider(spec: JobSpec) -> providers.ProviderInfo | None:
    """The enabled provider `spec` runs on, without a project's allowed list or gates (`submit_job` checks those):
    the one it names, or the only one enabled. `None` when compute is off, or when it names none of several."""
    enabled = providers.enabled(get_settings())
    if spec.provider:
        return next((info for info in enabled if info.name == spec.provider), None)
    return enabled[0] if len(enabled) == 1 else None


def _check_provider(spec: JobSpec, errors: dict[str, str]) -> None:
    """Refuse what the job's provider can't do (`krater.providers.Capabilities`), naming it."""
    enabled = providers.enabled(get_settings())
    provider = spec_provider(spec)
    if provider is None:
        if spec.provider and enabled:
            names = ", ".join(info.name for info in enabled)
            errors["provider"] = f"Krater Compute doesn't run on {spec.provider!r} here. Choose {names}."
        elif len(enabled) > 1:
            errors["provider"] = f"Choose where the job runs: {', '.join(info.name for info in enabled)}."
        elif spec.num_gpus == 0:
            # No provider to ask (compute is off): a job here would be Vast's, which has none.
            errors["num_gpus"] = "Krater Compute has no CPU-only machines here: choose a GPU."
        return
    can, title = provider.capabilities, provider.title
    if spec.definition_id is not None:
        if not provider.runs_sif:
            errors["definition"] = f"{title} can't run a definition file: it runs only container images."
    elif spec.sif_id is not None:
        if not provider.runs_sif:
            errors["sif"] = f"{title} can't run an uploaded SIF: it runs only container images."
    elif provider.runs_sif and not get_settings().compute_image_imports:
        # Its machines run only a SIF built from the job's image (`krater.compute.image_import`), which is off here.
        errors["provider"] = f"{title} runs only Apptainer images, and Krater doesn't build them here."
    if spec.kind is ComputeJobKind.BOX and not can.boxes:
        errors["kind"] = f"{title} machines can't be boxes: run a job instead."
    if spec.interruptible and not can.interruptible:
        errors["interruptible"] = f"{title} has no interruptible machines."
    if not spec.interruptible and not can.on_demand:
        errors["interruptible"] = f"{title} only has interruptible machines."
    if spec.on_outbid is ComputeOutbid.HOLD and not (can.bids and can.outbid_pauses):
        errors.setdefault("on_outbid", f"{title} can't hold a limit order: use a target and max price.")
    if spec.on_max_wait is ComputeEscalation.ON_DEMAND and not can.on_demand:
        errors["on_max_wait"] = f"{title} has no on-demand machines to switch to."
    if spec.on_max_wait is ComputeEscalation.RAISE_BID and not can.bids:
        errors["on_max_wait"] = f"{title} sets its own prices: there is no bid to raise."
    if spec.num_gpus == 0 and not provider.cpu_only:
        errors["num_gpus"] = f"{title} has no CPU-only machines: choose a GPU."
    if spec.num_gpus > 0 and provider.gpu_names == frozenset():
        errors["num_gpus"] = f"{title} has no GPUs: choose a CPU-only job, or another provider."
        errors.pop("gpu_names", None)  # naming one wouldn't help
    elif provider.gpu_names is not None:
        missing = [name for name in spec.gpu_names if gpus.canonical(name) not in provider.gpu_names]
        if missing:
            errors["gpu_names"] = f"{title} has no {', '.join(missing)}."


def submit_job(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    spec: JobSpec,
    cap_cents: int,
    now: datetime,
    weave_client: WeaveClient,
    confirm_transfer_cost: bool = False,
    store: ObjectStore | None = None,
    registry: Registry | None = None,
) -> ComputeJob:
    """Queue `spec` for `project`. Only the project's team (lead and accepted members) may, only while the project
    can launch, not while it has a funding hold (`funding_holds.require_not_held`), and only once Weave has cleared
    every team member (`clearance.require_team_cleared`, asking `weave_client` fresh). `cap_cents` is the project's
    hourly cap (`launch_rules.hourly_cap_cents`). Raises `ConfirmationRequired` when the job's estimated data
    transfer could cost a large share of the budget, unless `confirm_transfer_cost`. Given a `registry`, an image it
    refuses is a `ValidationFailed` (`check_image`); the shell submitter (`krater.compute.submit`) passes none."""
    [job] = submit_jobs(
        session,
        actor,
        project=project,
        spec=spec,
        sweep=sweeps.Sweep(),
        cap_cents=cap_cents,
        now=now,
        weave_client=weave_client,
        confirm_transfer_cost=confirm_transfer_cost,
        store=store,
        registry=registry,
    )
    return job


def submit_jobs(
    session: Session,
    actor: Actor,
    *,
    project: Project,
    spec: JobSpec,
    sweep: sweeps.Sweep,
    cap_cents: int,
    now: datetime,
    weave_client: WeaveClient,
    confirm_transfer_cost: bool = False,
    ask_fit: bool = False,
    store: ObjectStore | None = None,
    registry: Registry | None = None,
) -> list[ComputeJob]:
    """Queue each job of `sweep` over `spec`, all of them or none, by the rules of `submit_job`. The jobs differ only
    in their names and commands, so the rest is checked once, and the data transfer is one question for all of them. A
    smoke test queues only the first: one job that starts and runs shows that for all of them. With `ask_fit`, raises
    `TooFewMachines` for a job that needs more machines than can run it: a page asks, and a program is only told
    (`machine_fit` on the jobs)."""
    if not can_launch_for(actor, project):
        raise NotAllowed("Only the project's team can run jobs on its budget.")
    return queue_jobs(
        session,
        actor,
        submitter_id=actor.user.id,
        project=project,
        spec=spec,
        sweep=sweep,
        cap_cents=cap_cents,
        now=now,
        weave_client=weave_client,
        confirm_transfer_cost=confirm_transfer_cost,
        ask_fit=ask_fit,
        store=store,
        registry=registry,
    )


def queue_jobs(
    session: Session,
    actor: Actor,
    *,
    submitter_id: uuid.UUID,
    project: Project,
    spec: JobSpec,
    sweep: sweeps.Sweep,
    cap_cents: int,
    now: datetime,
    weave_client: WeaveClient,
    confirm_transfer_cost: bool = False,
    ask_fit: bool = False,
    store: ObjectStore | None = None,
    registry: Registry | None = None,
) -> list[ComputeJob]:
    """`submit_jobs` without its question whether `actor` may: the caller must have settled that (`submit_jobs`, and
    `krater.services.job_copies` for an admin). Every other rule holds here, for everyone. The jobs belong to
    `submitter_id`, whom the notices about them name."""
    if project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {project.status.value} project can't run jobs.")
    # The provider first: the project's allowed list and the provider's gates, then (in `_validate`) what it can do.
    spec = prepare(session, weave_client, project, spec, store=store)
    own = _own_sif(session, project, spec)
    if own is not None:
        spec = replace(spec, image=own.definition.label if isinstance(own, DefinitionBuild) else own.label)
    runs = sweeps.expand(spec, sweep)
    smoke_of_sweep = spec.smoke_minutes is not None and len(runs) > 1
    for run in runs:
        _validate(run, cap_microusd=cap_cents * MICROUSD_PER_CENT, session=session)
    runs = runs[:1] if smoke_of_sweep else runs
    report = _image_report(registry, spec, own, session=session, now=now)
    # A CPU-only machine has no GPU driver: the image's CUDA version is nothing to filter hosts on.
    spec = replace(spec, min_cuda_major=None if spec.num_gpus == 0 else report.min_cuda_major)
    funding_holds.require_not_held(project)
    clearance.require_team_cleared(session, weave_client, project)
    inputs_bytes = inputs_size(store, project, spec)
    fixed = provider_settings.machine_rate(session, spec.provider or "vast") is not None
    info = providers.info(spec.provider or "vast")
    bills_data = info is None or info.bills_data
    estimate = (
        transfer_estimate(session, project, spec, inputs_bytes=inputs_bytes, jobs=len(runs)) if bills_data else None
    )
    if estimate is not None and estimate.needs_confirmation and not confirm_transfer_cost:
        raise ConfirmationRequired(estimate.message())
    fit = machine_fit_of(session, project, spec, report, files_bytes=inputs_bytes, jobs=len(runs), now=now)
    if ask_fit and fit is not None and fit.short:
        raise TooFewMachines(fit)
    imported, copied = _own_image(session, project, spec, report, now=now)
    if get_settings().compute_image_scans and (used := own or imported or copied) is not None:
        image_scan.try_again(session, used)
    shape = dict(
        project_id=project.id,
        submitter_id=submitter_id,
        kind=spec.kind,
        provider=spec.provider or "vast",
        image=spec.image,
        gpu_names=list(spec.gpu_names),
        min_gpu_ram_gb=spec.min_gpu_ram_gb,
        num_gpus=spec.num_gpus,
        cpu_cores=spec.cpu_cores,
        memory_gb=spec.memory_gb,
        disk_gb=spec.disk_gb,
        target_microusd=spec.target_microusd,
        max_microusd=spec.max_microusd,
        interruptible=spec.interruptible,
        max_wait_minutes=spec.max_wait_minutes,
        on_max_wait=spec.on_max_wait,
        max_runtime_minutes=spec.max_runtime_minutes,
        on_outbid=spec.on_outbid,
        data_in_gb=spec.data_in_gb,
        data_out_gb=spec.data_out_gb,
        input_names=list(spec.inputs),
        inputs_bytes=inputs_bytes,
        checkpoint_sources=list(spec.checkpoint_sources) or None,
        checkpoint_source_bytes=spec.checkpoint_bytes if spec.checkpoint_sources else None,
        model_name=spec.model,
        model_id=spec.model_id,
        model_split=spec.split_model,
        model_share_bytes=spec.model_bytes if spec.model else None,
        smoke_minutes=spec.smoke_minutes,
        checkpoint_upload_minutes=spec.checkpoint_upload_minutes,
        max_spend_cents=spec.max_spend_cents,
        min_cuda_major=spec.min_cuda_major,
        image_bytes=report.size_bytes,
        image_import_id=imported.id if imported is not None else None,
        image_copy_id=copied.id if copied is not None else None,
        definition_build_id=own.id if isinstance(own, DefinitionBuild) else None,
        sif_upload_id=own.id if isinstance(own, SifUpload) else None,
        state=ComputeJobState.QUEUED,
        # While compute is stopped, say so from the start, as the scheduler's next pass would.
        state_reason=f"Waiting: {halted}."
        if (halted := compute_halt.current(session)) is not None
        else "Waiting for a free machine."
        if fixed
        else "Waiting for an offer at or under its "
        + (
            "limit."
            if spec.on_outbid is ComputeOutbid.HOLD and spec.target_microusd == spec.max_microusd
            else "target price."
        ),
        queued_at=now,
        wait_started_at=now,
    )
    payload = sweeps.keep(spec, sweep) if smoke_of_sweep else {}
    jobs = []
    for index, run in enumerate(runs):
        shape["queued_at"] = now + timedelta(microseconds=index)  # in the sweep's order, for the queue and the lists
        if run.machines > 1:
            job = _add_cluster(session, dict(shape), run)
        else:
            job = ComputeJob(name=run.name.strip(), command=run.command, **shape)
            session.add(job)
        jobs.append(job)
    session.flush()
    for job in jobs:
        session.add(ComputeEvent(job_id=job.id, kind="queued", message="Queued.", payload=payload, at=now))
        for warning in report.warnings:
            session.add(ComputeEvent(job_id=job.id, kind=IMAGE_WARNING, message=warning, payload={}, at=now))
        # Not stored on the job: what the API's submit answers with (the events above keep the warnings).
        job.image_warnings = report.warnings
        job.machine_fit = fit
    if spec.kind is ComputeJobKind.BOX:
        [box] = jobs  # a sweep has none
        if spec.workspace_id is not None:
            workspaces.attach(
                session, actor, job=box, workspace_id=spec.workspace_id, end_holder=spec.end_holder, now=now
            )
        else:
            workspaces.start_new(session, box, name=spec.workspace_name)
    session.flush()
    return jobs


def _add_cluster(session: Session, shape: dict, spec: JobSpec) -> ComputeJob:
    """A cluster and the row of each of its machines. Returns machine 1's, whose page is the cluster's."""
    cluster = ComputeCluster(
        project_id=shape["project_id"],
        submitter_id=shape["submitter_id"],
        provider=shape["provider"],
        name=spec.name.strip(),
        machines=spec.machines,
        # For all machines together; one of them alone has none.
        max_spend_cents=shape.pop("max_spend_cents"),
        state=ComputeClusterState.QUEUED,
        state_reason=shape["state_reason"],
    )
    session.add(cluster)
    session.flush()
    jobs = [
        ComputeJob(
            name=f"{spec.name.strip()[:180]} (machine {number})",
            command=spec.machine_commands.get(number, spec.command),
            cluster_id=cluster.id,
            cluster_number=number,
            **shape,
        )
        for number in range(1, spec.machines + 1)
    ]
    session.add_all(jobs)
    session.flush()
    return jobs[0]


def cluster_commands(job: ComputeJob) -> tuple[str | None, dict[int, str]]:
    """The command of a job's machines, and by number the ones of the machines with another, as they were submitted."""
    if job.cluster is None:
        return job.command, {}
    commands = [row.command for row in job.cluster.members]
    usual = Counter(commands).most_common(1)[0][0]
    return usual, {number: command for number, command in enumerate(commands, start=1) if command != usual}


def _own_sif(session: Session | None, project: Project | None, spec: JobSpec) -> sif.OwnSif | None:
    """The SIF a job on the team's own definition file, or on its upload, runs, for all its machines."""
    if spec.definition_id is not None and spec.sif_id is not None:
        return None  # `_validate` refuses it
    if spec.sif_id is not None:
        return sif_upload.for_job(session, project, spec.sif_id)
    if spec.definition_id is None:
        return None
    if not get_settings().compute_definition_files:
        raise ValidationFailed({"definition": "Definition files are off on this Krater."})
    return definition_files.build_for_job(session, project, spec.definition_id)


def _image_report(
    registry: Registry | None, spec: JobSpec, own: sif.OwnSif | None, *, session: Session | None, now: datetime
) -> image_checks.ImageReport:
    """What the checks say about what the job runs: its image, or the SIF, which is in no registry."""
    if own is None:
        return check_image(registry, spec.image, spec=spec, session=session, now=now)
    uploaded = isinstance(own, SifUpload)
    if own.sif_bytes > spec.disk_gb * image_checks.BYTES_PER_GB:
        needed, what = math.ceil(own.sif_bytes / image_checks.BYTES_PER_GB) + 10, "uploaded" if uploaded else "built"
        raise ValidationFailed({"disk_gb": f"The {what} file alone is bigger than this disk. Ask for {needed} GB."})
    warnings = []
    if uploaded:
        warnings.append(sif_upload.CHECKS_SKIPPED)
        if sif_upload.unscanned(session, own, get_settings()):
            warnings.append(sif_upload.NOT_SCANNED)
    return image_checks.ImageReport(warnings=warnings, size_bytes=own.sif_bytes)


def _own_image(
    session: Session, project: Project, spec: JobSpec, report: image_checks.ImageReport, *, now: datetime
) -> tuple[ImageImport | None, ImageCopy | None]:
    """What the job runs instead of its image as named: the SIF built from it, on a provider that runs SIF files
    (`krater.compute.image_import`), or with image imports on Patchwork's copy of it (`krater.compute.image_copy`)."""
    provider = spec_provider(spec)
    if provider is None or spec.definition_id is not None or spec.sif_id is not None:
        return None, None
    if not (provider.runs_sif or get_settings().compute_image_imports):
        return None, None
    if report.digest is None:
        doing = f"build it for {provider.title}" if provider.runs_sif else "make its private copy"
        raise ValidationFailed(
            {"image": f"Krater couldn't look up {spec.image} in its registry to {doing}. Try again in a few minutes."}
        )
    if provider.runs_sif:
        return image_import.request(session, project.id, spec.image, report.digest, now=now), None
    return None, image_copy.request(session, project.id, spec.image, report.digest, now=now)


def _who(actor: Actor, job: ComputeJob) -> str:
    """How a job's history names who acted. Not their name: Krater stores none (docs/weave-integration.md).
    The event payload keeps the actor's user id."""
    return "a team member" if can_launch_for(actor, job.project) else "an admin"


#: The audit actions for what an admin does to a job of a team they aren't on, each with a reason.
AUDIT_OVERRIDES = {
    action: f"compute_job_{action}" for action in ("cancel", "end", "stop", "resume", "move", "stay", "limits")
}
MAX_REASON = 1000


def is_override(actor: Actor, project: Project) -> bool:
    """Whether `actor` acts on the project's jobs as an admin and not as its team: that takes a reason, which the team
    reads."""
    return actor.is_admin and not can_launch_for(actor, project)


def override_reason(actor: Actor, job: ComputeJob, reason: str | None) -> str:
    """The reason of an admin's action on a team's job, checked; "" for the team's own, which needs none."""
    if not is_override(actor, job.project):
        return ""
    reason = (reason or "").strip()
    if not reason:
        raise ValidationFailed(
            {"reason": "Give a reason: you aren't on this project's team, and they read it (krater: --reason)."}
        )
    if len(reason) > MAX_REASON:
        raise ValidationFailed({"reason": f"Give a reason of up to {MAX_REASON:,} characters."})
    return reason


def _because(reason: str) -> str:
    return f" Reason: {reason}" if reason else ""


def _record_override(session: Session, actor: Actor, job: ComputeJob, action: str, reason: str, **payload) -> None:
    """The audit event of an admin's action; nothing for the team's own."""
    if reason:
        payload = {"job_id": str(job.id), **payload}
        audit.record(session, actor, AUDIT_OVERRIDES[action], project=job.project, payload=payload, reason=reason)


def cancel_job(
    session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str | None = None
) -> ComputeJob:
    """Cancel `job`, by its team or, with a `reason`, an admin. Its machine, if any, is destroyed on the scheduler's
    next pass."""
    if not (actor.is_admin or can_launch_for(actor, job.project)):
        raise NotAllowed("Only the project's team or an admin can cancel this job.")
    reason = override_reason(actor, job, reason)
    if job.cluster_id is not None:
        _cancel_cluster(session, actor, job=job, now=now, reason=reason)
        _record_override(session, actor, job, "cancel", reason)
        return job
    if job.state in FINISHED_JOB_STATES:
        raise InvalidState(f"The job is already {job.state.value}.")
    job.state = ComputeJobState.CANCELLED
    job.state_reason = f"Cancelled by {_who(actor, job)}.{_because(reason)}"
    job.ended_at = now
    job.hold_cents = 0
    session.add(
        ComputeEvent(
            job_id=job.id, kind="cancelled", message=job.state_reason, payload={"by": str(actor.user.id)}, at=now
        )
    )
    _record_override(session, actor, job, "cancel", reason)
    session.flush()
    return job


def _cancel_cluster(session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str) -> None:
    """Cancel the whole cluster of `job`: one machine alone can't leave it."""
    from krater.compute import clusters

    cluster = clusters.lock(session, job.cluster_id)
    if cluster.is_final:
        raise InvalidState(f"The job is already {cluster.state.value}.")
    why = f"Cancelled by {_who(actor, job)}.{_because(reason)}"
    clusters.event(session, job, "cancelled", why, now=now, by=str(actor.user.id))
    clusters.end(session, cluster, ComputeClusterState.CANCELLED, why, now=now)


# -- Boxes ---------------------------------------------------------------------------------------------------


def machines_in_use(session: Session, project: Project) -> int:
    """How many of `project`'s machines count against its "machines at once" limit. A cluster's don't: how many it may
    have is a setting of its provider (`provider_settings`)."""
    return session.scalar(
        sa.select(sa.func.count())
        .select_from(ComputeInstance)
        .join(ComputeJob, ComputeJob.id == ComputeInstance.job_id)
        .where(
            ComputeJob.project_id == project.id,
            ComputeJob.cluster_id.is_(None),
            IN_USE,
        )
    )


def jobs_at_once(session: Session, project_id: uuid.UUID, provider: str, *, but: ComputeJob | None = None) -> int:
    """How many of the project's jobs run on `provider` now, for its limit on them (`max_concurrent_per_project`)."""
    one_job = sa.func.coalesce(ComputeJob.cluster_id, ComputeJob.id)  # a cluster is one, whatever its machines
    stmt = sa.select(sa.func.count(sa.distinct(one_job))).where(
        ComputeJob.project_id == project_id,
        ComputeJob.provider == provider,
        ComputeJob.state.in_(ACTIVE_JOB_STATES),
    )
    if but is not None:
        stmt = stmt.where(one_job != (but.cluster_id or but.id))
    return session.scalar(stmt) or 0


def _lock_job(session: Session, job: ComputeJob) -> None:
    """Lock `job` and read it again. Before the project's lock, never after it: the scheduler and the spend accrual take
    the two in this order, and in the other one each could wait for the other."""
    session.flush()  # the re-read would drop what isn't written yet
    session.refresh(job, with_for_update=True)


def _live_instance(job: ComputeJob):
    live = [row for row in job.instances if row.is_live]
    return live[-1] if live else None


def _box_for(actor: Actor, job: ComputeJob) -> None:
    if job.kind is not ComputeJobKind.BOX:
        raise InvalidState("Only boxes can be stopped and resumed.")
    if not (actor.is_admin or can_launch_for(actor, job.project)):
        raise NotAllowed("Only the project's team or an admin can do that to this box.")


def stop_box(session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str | None = None) -> None:
    """Stop a running box: its runner saves /workspace, then the scheduler stops the machine (the disk is kept)."""
    _box_for(actor, job)
    reason = override_reason(actor, job, reason)
    row = _live_instance(job)
    if job.state is not ComputeJobState.RUNNING or row is None:
        raise InvalidState("Only a running box can be stopped.")
    if row.stop_requested_at is None:
        row.stop_requested_at = now
        row.stop_reason = f"{MEMBER_STOP_PREFIX}{_who(actor, job)}"
        session.add(
            ComputeEvent(
                job_id=job.id,
                instance_id=row.id,
                kind="stop_requested",
                message=f"Stopping the box: {row.stop_reason}.{_because(reason)}",
                payload={"by": str(actor.user.id)},
                at=now,
            )
        )
        _record_override(session, actor, job, "stop", reason)
    session.flush()


def _require_under_spend_cap(job: ComputeJob) -> None:
    """A box at its spend cap would be stopped again at once: say so instead, and how to go on."""
    if job.max_spend_cents is not None and (job.spend_cents or 0) >= job.max_spend_cents:
        raise InvalidState(
            f"This box has reached its spend cap of ${job.max_spend_cents / 100:,.2f}. Raise it under Change limits "
            "(or krater limits) first."
        )


def resume_box(
    session: Session,
    actor: Actor,
    *,
    job: ComputeJob,
    now: datetime,
    weave_client: WeaveClient,
    reason: str | None = None,
) -> None:
    """Ask the scheduler to start a stopped box on its machine again (only works while the machine's GPU is free).
    Starting it pays for its GPU again, so the team must be cleared in Weave, as for a new job."""
    _box_for(actor, job)
    reason = override_reason(actor, job, reason)
    row = _live_instance(job)
    if job.state is not ComputeJobState.STOPPED or row is None:
        raise InvalidState("Only a stopped box can be resumed.")
    _require_under_spend_cap(job)
    if job.project.status not in LAUNCHABLE_STATUSES:
        raise InvalidState(f"A {job.project.status.value} project can't run boxes.")
    funding_holds.require_not_held(job.project)
    compute_halt.require_running(session)
    clearance.require_team_cleared(session, weave_client, job.project)
    # Not before that question to Weave, which can take a while.
    _lock_job(session, job)
    session.refresh(row)
    if job.state is not ComputeJobState.STOPPED or not row.is_live:
        raise InvalidState("Only a stopped box can be resumed.")
    if row.start_requested_at is not None:
        return  # asked twice
    # Under the project's row lock, so two starts can't take the same place or hold the same dollars.
    session.execute(sa.select(Project.id).where(Project.id == job.project_id).with_for_update())
    limit = compute_settings.effective_policy(session, job.project).max_machines
    if machines_in_use(session, job.project) >= limit:
        raise InvalidState(
            f"The project already has {limit} machines at once, its limit. Resume this box once one of them ends."
        )
    # Stopped, it held only its disk (`stopped_box_hold_cents`): running again needs a run's hold, as a new job does.
    free = budget.remaining_cents(session, job.project) - held_cents(session, job.project_id, besides=job)
    hour_cents = math.ceil(row.full_microusd / MICROUSD_PER_CENT)
    if free < hour_cents:
        raise InvalidState(
            f"Resuming needs ${hour_cents / 100:,.2f} of the project's budget for its first hour, and "
            f"${max(free, 0) / 100:,.2f} is free: the project's other jobs hold the rest. Resume it once one ends."
        )
    wanted = math.ceil(row.full_microusd * smoke.runtime_cap_minutes(job) / 60 / MICROUSD_PER_CENT)
    job.hold_cents = max(job.hold_cents, (job.spend_cents or 0) + min(wanted, free))
    row.start_requested_at = now
    job.state_reason = "Resuming on the same machine."
    message = f"Resuming on the same machine: asked by an admin.{_because(reason)}" if reason else job.state_reason
    session.add(
        ComputeEvent(job_id=job.id, instance_id=row.id, kind="resume_requested", message=message, payload={}, at=now)
    )
    _record_override(session, actor, job, "resume", reason)
    session.flush()


def end_box(session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str | None = None) -> None:
    """End a box after saving /workspace ("End box"), by its team or an admin. A running box's runner saves first and
    the scheduler then cancels it and destroys its machine (`Scheduler._end_box`), as a regular stop of all compute
    saves first; a box that can't save now (queued, starting, paused, or stopped, whose stop saved already) ends at
    once. "End now" (`cancel_job`) skips the save, as an emergency stop does, and also cuts short an End box that is
    still saving. Either way the box's workspace stays (`krater.services.workspaces`)."""
    _box_for(actor, job)
    reason = override_reason(actor, job, reason)
    if job.state in FINISHED_JOB_STATES:
        raise InvalidState(f"The box is already {job.state.value}.")
    row = _live_instance(job)
    if job.state is not ComputeJobState.RUNNING or row is None or row.runner_starts == 0:
        cancel_job(session, actor, job=job, now=now, reason=reason)
        job.state_reason = f"Ended by {_who(actor, job)}.{_because(reason)}"
        return
    if job.end_requested_at is None:
        job.end_requested_at = now
        job.state_reason = "Ending: saving /workspace first, then its machine is destroyed."
        session.add(
            ComputeEvent(
                job_id=job.id,
                instance_id=row.id,
                kind="end_requested",
                message=f"Ending, after a save of /workspace: asked by {_who(actor, job)}.{_because(reason)}",
                payload={"by": str(actor.user.id)},
                at=now,
            )
        )
        _record_override(session, actor, job, "end", reason)
    session.flush()


def move_box(session: Session, actor: Actor, *, job: ComputeJob, now: datetime, reason: str | None = None) -> None:
    """Give up a stopped box's machine and start it elsewhere from its last saved workspace. The member's choice:
    Krater never destroys a stopped box's disk on its own before the destroy time, since it may hold newer work."""
    from krater.compute.scheduler import MOVED_BY_MEMBER

    _box_for(actor, job)
    reason = override_reason(actor, job, reason)
    row = _live_instance(job)
    if job.state is not ComputeJobState.STOPPED or row is None:
        raise InvalidState("Only a stopped box can be moved.")
    _require_under_spend_cap(job)
    row.destroy_requested_at = now
    row.destroy_reason = MOVED_BY_MEMBER
    job.state_reason = "Moving: starting elsewhere from the last saved workspace."
    message = f"{job.state_reason} Asked by an admin.{_because(reason)}" if reason else job.state_reason
    session.add(
        ComputeEvent(job_id=job.id, instance_id=row.id, kind="move_requested", message=message, payload={}, at=now)
    )
    _record_override(session, actor, job, "move", reason)
    session.flush()


#: `change_limits`'s `max_spend_cents` when the request leaves the cap as it is.
UNCHANGED = object()


def stopped_box_hold_cents(job: ComputeJob, row: ComputeInstance, *, destroy_hours: int) -> int:
    """What a stopped box holds of its project's budget: what it spent, plus its disk until the scheduler destroys it.
    Not a GPU run: it isn't running. Holding its whole run kept every other job of the project waiting (production,
    2026-11-20: a box stopped by the network outage held $23.77, all its project had left, for hours). Resuming takes a
    run's hold again (`resume_box`)."""
    return (job.spend_cents or 0) + math.ceil(row.disk_microusd * destroy_hours / MICROUSD_PER_CENT)


#: The jobs whose hold counts. A queued job has none, but for one that has left its machine for another that is held for
#: it (`krater.compute.moves`): another job must not take its budget in between.
HOLDS_BUDGET = sa.or_(
    ComputeJob.state.in_(ACTIVE_JOB_STATES),
    sa.and_(ComputeJob.state == ComputeJobState.QUEUED, ComputeJob.hold_cents > 0),
)


def held_cents(session: Session, project_id: uuid.UUID, *, besides: ComputeJob | None = None) -> int:
    """The budget that a project's active jobs, but for `besides`, may still spend. A new job can't count on it."""
    stmt = sa.select(ComputeJob.hold_cents, ComputeJob.spend_cents).where(
        ComputeJob.project_id == project_id, HOLDS_BUDGET
    )
    if besides is not None:
        stmt = stmt.where(ComputeJob.id != besides.id)
    return sum(max(0, hold - (spent or 0)) for hold, spent in session.execute(stmt))


def _ran_minutes(jobs: list[ComputeJob]) -> int:
    """Whole minutes, rounded up, that count towards the max runtime of `jobs`' machines now. The longest of them. A
    machine that Krater stopped (a box) starts a new run when it is resumed."""
    rows = [one for job in jobs if (one := _live_instance(job)) is not None]
    seconds = [row.run_seconds or 0 for row in rows if row.state is not ComputeInstanceState.STOPPED]
    return math.ceil(max(seconds, default=0) / 60)


#: A job in one of these has a machine that is billed as a run.
_RUNS_ON = (ComputeJobState.STARTING, ComputeJobState.RUNNING, ComputeJobState.PAUSED)


def change_limits(
    session: Session,
    actor: Actor,
    *,
    job: ComputeJob,
    now: datetime,
    max_runtime_minutes: int | None = None,
    max_spend_cents=UNCHANGED,
    reason: str | None = None,
) -> list[str]:
    """Change an unfinished job's max runtime and spend cap (None removes the cap), by its team or an admin. Raising
    the runtime of a job with a machine raises its budget hold as far as the project's free budget allows, as when
    it was rented. A box stopped at its cap can be resumed once the cap is raised. Returns what changed, in words."""
    if not (actor.is_admin or can_launch_for(actor, job.project)):
        raise NotAllowed("Only the project's team or an admin can change this job.")
    reason = override_reason(actor, job, reason)
    if job.cluster is None:  # the hold of a cluster's jobs stays as it is, so nothing here needs the project's lock
        _lock_job(session, job)
    if job.state in FINISHED_JOB_STATES:
        raise InvalidState(f"The job is already {job.state.value}.")
    # A cluster has one cap for all its machines, and each of them the same max runtime.
    cluster = job.cluster
    capped = cluster if cluster is not None else job
    errors: dict[str, str] = {}
    changed: list[str] = []
    if max_runtime_minutes is not None and max_runtime_minutes != job.max_runtime_minutes:
        if job.smoke_minutes:
            errors["max_runtime_minutes"] = "A smoke test stops after its own minutes; rerun it without --smoke."
        elif too_long := _runtime_error(max_runtime_minutes, provider_settings.max_runtime(session, job.provider)):
            errors["max_runtime_minutes"] = too_long
        elif max_runtime_minutes <= (ran := _ran_minutes(cluster.members if cluster is not None else [job])):
            errors["max_runtime_minutes"] = (
                f"It has already run {ran} minute{'' if ran == 1 else 's'}: give more than that, or cancel it."
            )
        else:
            changed.append(f"max runtime {job.max_runtime_minutes} → {max_runtime_minutes} minutes")
    if max_spend_cents is not UNCHANGED and max_spend_cents != capped.max_spend_cents:
        spent = sum(one.spend_cents or 0 for one in (cluster.members if cluster is not None else [job]))
        if max_spend_cents is not None and not 1 <= max_spend_cents <= MAX_SPEND_CAP_CENTS:
            errors["max_spend"] = "Give a spend cap of $0.01 to $100,000, or none."
        elif max_spend_cents is not None and max_spend_cents <= spent:
            errors["max_spend"] = f"It has already cost ${spent / 100:,.2f}: give a cap above that, or cancel it."
        else:
            before = "none" if capped.max_spend_cents is None else f"${capped.max_spend_cents / 100:,.2f}"
            after = "none" if max_spend_cents is None else f"${max_spend_cents / 100:,.2f}"
            changed.append(f"spend cap {before} → {after}")
    if errors:
        raise ValidationFailed(errors)
    if not changed:
        return []
    if max_runtime_minutes is not None:
        for one in cluster.members if cluster is not None else [job]:
            one.max_runtime_minutes = max_runtime_minutes
    if max_spend_cents is not UNCHANGED:
        capped.max_spend_cents = max_spend_cents
    note = ""
    live = _live_instance(job)
    rate = live.full_microusd if live else None
    # A stopped box holds only its disk until it is resumed, which takes a run's hold (`resume_box`).
    if rate is not None and max_runtime_minutes is not None and cluster is None and job.state in _RUNS_ON:
        # A hold covers what the job spent, on earlier machines too, and what it may still spend. Under the project's
        # row lock, so that two jobs can't hold the same dollars.
        session.execute(sa.select(Project.id).where(Project.id == job.project_id).with_for_update())
        minutes_left = max_runtime_minutes - _ran_minutes([job])
        wanted = (job.spend_cents or 0) + math.ceil(rate * minutes_left / 60 / MICROUSD_PER_CENT)
        free = budget.remaining_cents(session, job.project) - held_cents(session, job.project_id, besides=job)
        job.hold_cents = max(job.hold_cents, min(wanted, free + (job.spend_cents or 0)))
        if job.hold_cents < wanted:
            note = (
                f" The project's free budget covers about ${job.hold_cents / 100:,.2f} of it; it stops when the "
                "budget runs out."
            )
    message = f"Limits changed by {_who(actor, job)}: {'; '.join(changed)}.{note}{_because(reason)}"
    session.add(
        ComputeEvent(job_id=job.id, kind="limits_changed", message=message, payload={"by": str(actor.user.id)}, at=now)
    )
    _record_override(session, actor, job, "limits", reason, changed=changed)
    session.flush()
    return changed
