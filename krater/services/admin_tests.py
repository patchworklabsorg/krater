"""Admins' test runs: a short job or box on any compute Krater can rent, from `/admin/compute/tests`.

**What can be tested** (`targets`) comes from the enabled providers and what each can do (`krater.providers`), never
from their names: a GPU job at each kind of price, a CPU-only job, and a box. A new provider shows up by itself. Each
test runs on one machine, also on a provider that has cluster jobs.

**Whose project.** Every job needs a project, so each admin has one of their own for tests (`Project.admin_test`),
made at their first test. The admin leads it alone, so every rule for a member's job holds for a test too, with no
exception to make: ID verification in Weave, the hourly cap, the budget and its hold, image scans, the organization's
spending caps and the stop switch. It has no proposal, no Slack channel and no team, never finishes, and stays out of
the lists of members' projects. Only its lead may launch on it, and only while they are an admin
(`compute_jobs._can_launch_for`). It may use every enabled provider, also one that is off until an admin turns it on
for a project (`provider_settings.choices`).

**What it may spend.** The project gets `Settings.compute_test_budget_cents` once, and never a refill: an admin can't
add to their own project's budget (docs/SPEC.md "Admin overrides"), so another admin adds more. Each run also has its
own spend cap and a short runtime. Quilt hears of no project without a proposal, so not of this one's spend.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater import providers
from krater.config import get_settings
from krater.models import (
    BudgetEntryKind,
    ComputeEscalation,
    ComputeJob,
    ComputeJobKind,
    ComputeOutbid,
    Project,
    ProjectComputeSettings,
    ProjectStatus,
    User,
)
from krater.registry import Registry
from krater.services import audit, clearance, compute_jobs, grants, provider_settings, quilt_events, smoke
from krater.services.actor import Actor
from krater.services.compute_jobs import MICROUSD_PER_CENT, JobSpec
from krater.services.errors import DomainError, NotAllowed, ValidationFailed
from krater.services.launch_rules import hourly_cap_cents
from krater.weave import WeaveClient

AUDIT_PROJECT_CREATED = "admin_test_project_created"
AUDIT_LAUNCHED = "admin_test_launched"

PROJECT_TITLE = "Admin test runs"
#: Small, and with what the runner's bootstrap needs (`krater.compute.launch`). A box's is the one checked on Vast.
JOB_IMAGE = "python:3.12-slim"
BOX_IMAGE = "ubuntu:24.04"
#: The provider puts nvidia-smi in the container, so it fails where the GPU can't be used. The file tests the upload.
GPU_COMMAND = 'nvidia-smi && nvidia-smi -L > "$KRATER_OUTPUT_DIR/test.txt" && echo "Krater test passed"'
CPU_COMMAND = 'nproc && uname -a > "$KRATER_OUTPUT_DIR/test.txt" && echo "Krater test passed"'
MIN_GPU_RAM_GB = 8
CPU_CORES = 2
DISK_GB = 16
#: A test that finds no machine this soon is cancelled, and says what the cheapest one costs.
MAX_WAIT_MINUTES = 30
#: A job ends by itself long before this; a box is stopped then, and destroyed an hour later.
MAX_RUNTIME_MINUTES = 30
BOX_DESTROY_HOURS = 1
#: "All" of them at once, rather than one after another.
MAX_MACHINES = 10
#: The most a machine may cost an hour unless the admin says otherwise (or the project's cap, if lower). For "any GPU"
#: Krater takes the best value, not the cheapest: with only the cap over it, a test could rent an H100.
DEFAULT_MAX_MICROUSD = 1_000_000
#: What one run may cost, unless the admin says otherwise, and at most.
DEFAULT_SPEND_CAP_CENTS = 100
MAX_SPEND_CAP_CENTS = 1_000
RECENT = 25


@dataclass(frozen=True)
class Target:
    """One thing to test: a kind of machine of one provider, at one kind of price."""

    provider: str
    provider_title: str
    kind: ComputeJobKind
    cpu_only: bool
    interruptible: bool

    @property
    def key(self) -> str:
        what = "box" if self.kind is ComputeJobKind.BOX else "cpu" if self.cpu_only else "gpu"
        return f"{self.provider}-{what}-{'interruptible' if self.interruptible else 'on-demand'}"

    @property
    def what(self) -> str:
        return "Box" if self.kind is ComputeJobKind.BOX else "CPU-only job" if self.cpu_only else "GPU job"

    @property
    def price(self) -> str:
        return "Interruptible" if self.interruptible else "On demand"

    @property
    def title(self) -> str:
        return f"{self.provider_title}: {self.what}, {self.price.lower()}"

    def matches(self, job: ComputeJob) -> bool:
        return (job.provider, job.kind, job.cpu_only, job.interruptible) == (
            self.provider,
            self.kind,
            self.cpu_only,
            self.interruptible,
        )


@dataclass(frozen=True)
class Launched:
    """What became of one target: its queued job, or why it wasn't queued."""

    target: Target
    job: ComputeJob | None = None
    refused: str | None = None


def targets() -> list[Target]:
    """Everything the enabled providers can run, in the order they are configured."""
    found = []
    for info in providers.enabled(get_settings()):
        can = info.capabilities
        prices = [each for each, has in ((True, can.interruptible), (False, can.on_demand)) if has]

        def add(kind: ComputeJobKind, interruptible: bool, *, cpu_only: bool = False, info=info) -> None:
            found.append(Target(info.name, info.title, kind, cpu_only, interruptible))

        # `gpu_names` is `None` for any GPU, and empty for a provider with none: only CPU-only jobs run there.
        has_gpus = info.gpu_names is None or bool(info.gpu_names)
        if has_gpus:
            for interruptible in prices:
                add(ComputeJobKind.JOB, interruptible)
        if info.cpu_only:
            for interruptible in prices:
                add(ComputeJobKind.JOB, interruptible, cpu_only=True)
        if can.boxes and has_gpus:
            for interruptible in prices:
                add(ComputeJobKind.BOX, interruptible)
    return found


def project_of(session: Session, actor: Actor) -> Project | None:
    """The actor's test project, if they have run a test."""
    return session.scalar(sa.select(Project).where(Project.submitter_id == actor.user.id, Project.admin_test.is_(True)))


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may run tests on Krater's compute.")


def ensure_project(session: Session, actor: Actor, weave_client: WeaveClient) -> Project:
    """The actor's test project, made and funded now if they have none. Refused until Weave clears the admin, as for
    any budget (`clearance.require_team_cleared`). Flushes, doesn't commit."""
    _require_admin(actor)
    # The admin's own row, so two first tests at once make one project.
    session.execute(sa.select(User.id).where(User.id == actor.user.id).with_for_update())
    project = project_of(session, actor)
    if project is not None:
        return project
    project = Project(title=PROJECT_TITLE, submitter_id=actor.user.id, status=ProjectStatus.APPROVED, admin_test=True)
    session.add(project)
    session.flush()
    session.refresh(project)
    clearance.require_team_cleared(session, weave_client, project)
    # Fixed numbers, not the admin's choice: changing a project's own settings takes another admin.
    session.add(
        ProjectComputeSettings(
            project_id=project.id,
            max_machines=MAX_MACHINES,
            box_destroy_hours=BOX_DESTROY_HOURS,
            updated_by_id=actor.user.id,
        )
    )
    budget_cents = get_settings().compute_test_budget_cents
    audit.record(session, actor, AUDIT_PROJECT_CREATED, project=project, payload={"budget_cents": budget_cents})
    if budget_cents:
        grants.grant(
            session,
            weave_client,
            project=project,
            kind=BudgetEntryKind.ADMIN_ADJUSTMENT,
            amount_cents=budget_cents,
            actor=actor,
            reason="The fixed budget of an admin's test project.",
        )
        quilt_events.sync_project(session, project)
    return project


def spec_for(
    target: Target,
    *,
    max_microusd: int,
    max_spend_cents: int = DEFAULT_SPEND_CAP_CENTS,
    gpu_name: str | None = None,
    max_runtime_minutes: int = MAX_RUNTIME_MINUTES,
) -> JobSpec:
    """The short run that tests `target`, on a `gpu_name` or, without one, any GPU of `MIN_GPU_RAM_GB`. The target
    price is the max, so it takes the first machine it may. A max of 0 is for a provider with a fixed price
    (`compute_jobs.prepare` fills it in)."""
    box = target.kind is ComputeJobKind.BOX
    any_gpu = not target.cpu_only and not gpu_name
    return JobSpec(
        name=f"Test: {target.title}"[:200],
        kind=target.kind,
        provider=target.provider,
        image=BOX_IMAGE if box else JOB_IMAGE,
        command=None if box else CPU_COMMAND if target.cpu_only else GPU_COMMAND,
        gpu_names=(gpu_name,) if gpu_name and not target.cpu_only else (),
        min_gpu_ram_gb=MIN_GPU_RAM_GB if any_gpu else None,
        num_gpus=0 if target.cpu_only else 1,
        cpu_cores=CPU_CORES if target.cpu_only else None,
        disk_gb=DISK_GB,
        target_microusd=max_microusd,
        max_microusd=max_microusd,
        interruptible=target.interruptible,
        max_wait_minutes=MAX_WAIT_MINUTES,
        on_max_wait=ComputeEscalation.CANCEL,
        on_outbid=ComputeOutbid.MOVE,
        max_runtime_minutes=max_runtime_minutes,
        # As a smoke test it ends sooner, and its files aren't archived (`result_archive`). It must be shorter than the
        # max runtime.
        smoke_minutes=None if box else min(smoke.DEFAULT_SMOKE_MINUTES, max_runtime_minutes - 1) or None,
        max_spend_cents=max_spend_cents,
    )


def launch(
    session: Session,
    actor: Actor,
    weave_client: WeaveClient,
    *,
    keys: list[str],
    now: datetime,
    max_microusd: int | None = None,
    max_spend_cents: int = DEFAULT_SPEND_CAP_CENTS,
    gpu_name: str | None = None,
    registry: Registry | None = None,
) -> list[Launched]:
    """Queue a test of each target in `keys` on the actor's test project. Admin only. One that is refused doesn't stop
    the others: each result says which. `max_microusd` is the most a machine may cost an hour (`None`:
    `DEFAULT_MAX_MICROUSD`, or the project's hourly cap if that is lower; a provider with a fixed price takes that
    price). Raises `ValidationFailed` for a wrong form, and `InvalidState` while Weave hasn't cleared the admin.
    Flushes, doesn't commit."""
    _require_admin(actor)
    known = {target.key: target for target in targets()}
    errors = {}
    if not keys:
        errors["targets"] = "Choose at least one thing to test."
    elif any(key not in known for key in keys):
        errors["targets"] = "Krater Compute doesn't have one of those any more. Choose again."
    if not 1 <= max_spend_cents <= MAX_SPEND_CAP_CENTS:
        errors["max_spend"] = f"Choose a spend cap of $0.01 to ${MAX_SPEND_CAP_CENTS // 100} for each test."
    if errors:
        raise ValidationFailed(errors)
    project = ensure_project(session, actor, weave_client)
    cap_cents = hourly_cap_cents(project, get_settings())
    chosen_max = max_microusd
    if max_microusd is None:
        max_microusd = min(DEFAULT_MAX_MICROUSD, cap_cents * MICROUSD_PER_CENT)
    if not 0 < max_microusd <= cap_cents * MICROUSD_PER_CENT:
        raise ValidationFailed({"max": f"Your test project's hourly cap is ${cap_cents / 100:,.2f}/h."})
    results = []
    for target in [known[key] for key in dict.fromkeys(keys)]:
        # The default max isn't the admin's choice, so it mustn't refuse a fixed price above it.
        fixed = chosen_max is None and provider_settings.machine_rate(session, target.provider) is not None
        spec = spec_for(
            target,
            max_microusd=0 if fixed else max_microusd,
            max_spend_cents=max_spend_cents,
            gpu_name=gpu_name,
            # An admin may allow a provider's jobs less than a test's usual limit.
            max_runtime_minutes=min(MAX_RUNTIME_MINUTES, provider_settings.max_runtime(session, target.provider)),
        )
        try:
            with session.begin_nested():
                job = compute_jobs.submit_job(
                    session,
                    actor,
                    project=project,
                    spec=spec,
                    cap_cents=cap_cents,
                    now=now,
                    weave_client=weave_client,
                    registry=registry,
                )
        except ValidationFailed as exc:
            results.append(Launched(target, refused=" ".join(exc.errors.values())))
        except DomainError as exc:
            results.append(Launched(target, refused=exc.message))
        else:
            results.append(Launched(target, job=job))
    audit.record(
        session,
        actor,
        AUDIT_LAUNCHED,
        project=project,
        payload={
            "queued": [each.target.key for each in results if each.job is not None],
            "refused": [each.target.key for each in results if each.job is None],
            "max_microusd": max_microusd,
            "max_spend_cents": max_spend_cents,
        },
    )
    return results


def _tests() -> sa.Select:
    return (
        sa.select(ComputeJob)
        .join(Project, Project.id == ComputeJob.project_id)
        .where(Project.admin_test.is_(True))
        .order_by(ComputeJob.queued_at.desc(), ComputeJob.id)
    )


def recent(session: Session, actor: Actor, *, limit: int = RECENT) -> list[ComputeJob]:
    """Every admin's latest tests, newest first."""
    _require_admin(actor)
    return list(session.scalars(_tests().limit(limit)))


def last_of(session: Session, actor: Actor, target: Target) -> ComputeJob | None:
    """The latest test of `target`, whoever ran it."""
    _require_admin(actor)
    return session.scalar(
        _tests()
        .where(
            ComputeJob.provider == target.provider,
            ComputeJob.kind == target.kind,
            ComputeJob.interruptible.is_(target.interruptible),
            ComputeJob.num_gpus == 0 if target.cpu_only else ComputeJob.num_gpus > 0,
        )
        .limit(1)
    )


def stopped(session: Session, target: Target) -> bool:
    """Whether an admin has stopped the target's provider: a test would wait until it starts again."""
    return provider_settings.get(session, target.provider).paused


__all__ = [
    "AUDIT_LAUNCHED",
    "AUDIT_PROJECT_CREATED",
    "DEFAULT_MAX_MICROUSD",
    "DEFAULT_SPEND_CAP_CENTS",
    "Launched",
    "Target",
    "ensure_project",
    "last_of",
    "launch",
    "project_of",
    "recent",
    "spec_for",
    "stopped",
    "targets",
]
