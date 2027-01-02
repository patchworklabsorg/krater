"""An admin's change to the compute a team asked for (docs/SPEC.md "Admin changes to an application").

- **What.** What the proof of concept's estimate and the finished product's ask for (`ASK_KEYS`: the GPU and how
  many, or CPU only with its cores and RAM per instance and how many instances; the hours), on the revision the
  funder packet sends (`revision_for`): the approved one, else the newest one. The team's estimate stays as they made
  it, with its prices and dollar totals; only what a partner sees changes. The budget doesn't change either: that is
  what Adjust budget is for. An admin can make a GPU estimate CPU only, or the other way round: a team that picked
  "another card" for CPU work is the usual case.
- **Why.** A partner such as OSPool can ask a team for other hours or another GPU. The admin makes the change once
  the team agrees, so the team needn't resubmit.
- **Later revisions.** The change carries to the next revision as the team's answers do (`projects._answers_of`),
  so an amendment or a reopened draft keeps it, until the team changes that estimate's ask: then the team's new
  answer is its request (`projects.update_draft`). A change made after the next revision opened goes to the same
  estimate in it too, while the team hasn't changed that estimate (`_keep_newer_revision_in_step`).
- **Who.** An admin who isn't on the team (`teams.has_conflict`), with a reason. Each change writes an `AuditEvent`
  with the ask before and after (`change_log` shows it on the project page).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, Project, ProjectRevision, RevisionOutcome
from krater.models.project_revision import ASK_KEYS, team_ask
from krater.services import audit, pricing, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_ADJUST = "admin_adjust_compute"
#: A little over eleven years of one machine: well past any request, and it keeps a typo out.
MAX_HOURS = 100_000.0
#: The most GPUs one machine on Vast has.
MAX_GPUS = 16
#: The two estimates: the revision's field, its admin change, and the form's prefix for them.
ESTIMATES = (
    ("budget_estimate", "estimate_adjusted", "poc"),
    ("full_budget_estimate", "full_estimate_adjusted", "full"),
)


#: Long enough for any reason; short enough for the Slack notice, whose text Slack cuts at 3,000 characters.
MAX_REASON_CHARS = 1_000


def check_reason(reason: str) -> None:
    """Every admin change needs a reason, short enough to post. Raises `ValidationFailed` keyed `reason`."""
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    if len(reason.strip()) > MAX_REASON_CHARS:
        raise ValidationFailed({"reason": f"Keep the reason under {MAX_REASON_CHARS:,} characters."})


@dataclass(frozen=True)
class AskChange:
    """What an admin asks one estimate for. `None` keeps the team's own value of that key."""

    #: A GPU's name, or `pricing.CPU_ONLY_NAME` to make a GPU estimate CPU only.
    accelerator_name: str | None = None
    accelerator_count: int | None = None
    #: CPU only: per instance.
    cpu_cores: int | None = None
    memory_gb: float | None = None
    instances: int | None = None
    #: Partner compute only: how many machines at once.
    machines: int | None = None
    hours: float | None = None


def revision_for(project: Project) -> ProjectRevision | None:
    """The revision an admin changes, and the one the funder packet sends: the approved revision, else the newest one
    (a draft too, as the packet sends it). `None` for a project with no revision."""
    return project.approved_revision or project.current_revision


def can_adjust(actor: Actor, project: Project) -> bool:
    """Whether `actor` may change `project`'s compute: an admin not on its team, on a revision with an estimate."""
    revision = revision_for(project)
    return (
        actor.is_admin
        and not teams.has_conflict(project, actor.user.id)
        and revision is not None
        and (bool(revision.budget_estimate) or bool(revision.full_budget_estimate))
    )


def estimate_ask(estimate: dict | None) -> tuple | None:
    """What the team chose in an estimate, comparable: the machine and the hours, not the prices, which change each
    time the form prices it again."""
    ask = team_ask(estimate)
    return None if ask is None else tuple(ask[key] for key in ASK_KEYS)


def is_cpu_only(ask: dict | None) -> bool:
    """Whether `ask` (an estimate, or an ask with an admin's change on top) is CPU only."""
    return bool(ask and ask.get("cpu_cores"))


def is_partner(ask: dict | None) -> bool:
    """Whether `ask` is for partner compute, which has whole machines at one price."""
    return bool(ask and ask.get("provider") == pricing.PARTNER and not ask.get("cpu_cores"))


def ask_text(ask: dict | None) -> str:
    """`"2× A100 for 40 hours"`, `"8 machines with 2× RTX 3090 each on partner compute for 40 hours"`, or `"CPU only,
    100 instances of 4 cores, 8 GB RAM each for 10 hours"`; `""` for no ask."""
    if not ask:
        return ""
    hours = float(ask.get("hours") or 0)
    hours_text = f"{hours:g} hour{'' if hours == 1 else 's'}"
    if is_cpu_only(ask):
        shape = pricing.cpu_shape_text(ask["cpu_cores"], ask.get("memory_gb"), ask.get("instances"))
        return f"{pricing.CPU_ONLY_NAME}, {shape} for {hours_text}"
    if is_partner(ask):
        shape = pricing.machines_text(ask.get("machines"), ask.get("accelerator_count"), ask.get("accelerator_name"))
        return f"{shape} on partner compute for {hours_text}"
    return f"{ask.get('accelerator_count') or 1}× {ask.get('accelerator_name') or '?'} for {hours_text}"


def _becomes_cpu_only(change: AskChange, estimate: dict) -> bool:
    """Whether the estimate asks for CPU only once `change` is made."""
    if change.accelerator_name is None:
        return is_cpu_only(estimate)
    return change.accelerator_name.strip() == pricing.CPU_ONLY_NAME


def _validate(
    prefix: str, change: AskChange, estimate: dict | None, gpu_names: set[str], errors: dict[str, str]
) -> None:
    if change == AskChange():
        return
    if not estimate:
        errors[f"{prefix}_hours"] = "The team gave no estimate here, so there is nothing to change."
        return
    cpu_only = _becomes_cpu_only(change, estimate)
    if change.hours is not None and not 0 < change.hours <= MAX_HOURS:
        errors[f"{prefix}_hours"] = f"Enter hours above 0 and at most {MAX_HOURS:,.0f}."
    if cpu_only:
        if change.accelerator_count is not None:
            errors[f"{prefix}_gpu_count"] = "CPU only has no GPUs: leave this blank."
        if change.cpu_cores is None and not is_cpu_only(estimate):
            errors[f"{prefix}_cpu_cores"] = "Give the cores each instance needs."
    else:
        cpu_values = {"cpu_cores": change.cpu_cores, "memory_gb": change.memory_gb, "instances": change.instances}
        for field, value in cpu_values.items():
            if value is not None:
                errors[f"{prefix}_{field}"] = "Only for CPU only: leave this blank for a GPU."
        name = change.accelerator_name
        if name is not None and name.strip() not in gpu_names:
            errors[f"{prefix}_gpu"] = "Choose a GPU from the list."
    if change.machines is not None:
        if cpu_only or not is_partner(estimate):
            errors[f"{prefix}_machines"] = "Only for GPUs on partner compute: leave this blank."
        elif not 1 <= change.machines <= pricing.MAX_MACHINES:
            errors[f"{prefix}_machines"] = f"Between 1 and {pricing.MAX_MACHINES} machines."
    if change.accelerator_count is not None and not 1 <= change.accelerator_count <= MAX_GPUS:
        errors[f"{prefix}_gpu_count"] = f"Between 1 and {MAX_GPUS} GPUs."
    if change.cpu_cores is not None and not 1 <= change.cpu_cores <= pricing.MAX_CPU_CORES:
        errors[f"{prefix}_cpu_cores"] = f"Between 1 and {pricing.MAX_CPU_CORES} cores."
    if change.memory_gb is not None and not 0 < change.memory_gb <= pricing.MAX_CPU_MEMORY_GB:
        errors[f"{prefix}_memory_gb"] = f"Up to {pricing.MAX_CPU_MEMORY_GB:,} GB."
    if change.instances is not None and not 1 <= change.instances <= pricing.MAX_CPU_INSTANCES:
        errors[f"{prefix}_instances"] = f"Between 1 and {pricing.MAX_CPU_INSTANCES:,} instances."


def _stored(change: AskChange, estimate: dict | None) -> dict | None:
    # Only what differs from the team's own ask is stored, so the page doesn't call the team's values an admin's.
    ask = team_ask(estimate)
    if ask is None:
        return None
    was_cpu, cpu = is_cpu_only(ask), _becomes_cpu_only(change, ask)
    wanted = {
        "accelerator_name": change.accelerator_name.strip() if change.accelerator_name else None,
        "accelerator_count": change.accelerator_count,
        "cpu_cores": change.cpu_cores,
        "memory_gb": change.memory_gb,
        "instances": change.instances,
        "machines": change.machines,
        "hours": change.hours,
    }
    if cpu and not was_cpu:
        # A GPU estimate made CPU only: one "machine" in the GPU sense, and one instance unless the admin says more.
        wanted.update(accelerator_name=pricing.CPU_ONLY_NAME, accelerator_count=1, instances=change.instances or 1)
        if is_partner(ask):
            wanted["provider"] = ""  # it has no CPU-only machines ("", not `None`, which would keep the team's)
    elif was_cpu and not cpu:
        # Made a GPU: no cores (0, not `None`, which would keep the team's), one GPU unless the admin says more.
        wanted.update(cpu_cores=0, accelerator_count=change.accelerator_count or 1)
    # A count left out of the estimate is one GPU, as everything that reads it takes it.
    team = {**ask, "accelerator_count": ask["accelerator_count"] or 1}
    stored = {key: value for key, value in wanted.items() if value is not None and value != team[key]}
    return stored or None


def _keep_newer_revision_in_step(project: Project, revision: ProjectRevision) -> None:
    """An amendment or completion opened before this change copied `revision`'s estimates, and is sent once it is
    approved: give each of its estimates the change made to the same estimate here (the proof of concept's to its
    proof of concept, the finished product's to its finished product), while the team hasn't changed that estimate's
    ask since. Never across: an amendment's "what you need now" starts as the finished product's estimate, but a
    change to the finished product isn't a change to what the team needs now."""
    newer = project.current_revision
    if newer is None or newer is revision or newer.outcome is not RevisionOutcome.PENDING:
        return
    for field, adjusted, _ in ESTIMATES:
        ask = estimate_ask(getattr(newer, field))
        if ask is not None and ask == estimate_ask(getattr(revision, field)):
            setattr(newer, adjusted, getattr(revision, adjusted))


def adjust_compute(
    session: Session,
    actor: Actor,
    project: Project,
    *,
    poc: AskChange,
    full: AskChange,
    reason: str,
) -> bool:
    """Set what `project`'s proof of concept (`poc`) and finished product (`full`) ask for. A key left `None`, or set
    to the team's own value, gives back the team's. Returns whether anything changed. Admin only, and never on the
    admin's own project; `reason` is required. Flushes, doesn't commit."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change the compute a team asked for.")
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed("You're on this project's team, so another admin has to change it.")

    # Lock the row and reload it, as `projects._lock_project` does: two admins saving at once each audit what they
    # actually replaced, and an approval that commits first moves the change to the newly approved revision.
    session.flush()
    session.expire(project)
    session.refresh(project, with_for_update=True)
    revision = revision_for(project)
    if revision is None:
        raise InvalidState("The project has no application, so there is nothing to change.")
    session.refresh(revision)

    errors: dict[str, str] = {}
    changes = {"poc": poc, "full": full}
    priced = pricing.list_accelerator_names(session)
    for field, adjusted, prefix in ESTIMATES:
        # Krater's priced GPUs, and the ones this estimate already names: the team's own may not be priced.
        gpu_names = set(priced)
        for named in (team_ask(getattr(revision, field)), getattr(revision, adjusted)):
            if named and named.get("accelerator_name"):
                gpu_names.add(named["accelerator_name"])
        _validate(prefix, changes[prefix], getattr(revision, field), gpu_names, errors)
    try:
        check_reason(reason)
    except ValidationFailed as exc:
        errors.update(exc.errors)
    if errors:
        raise ValidationFailed(errors)

    before = {"poc": revision.poc_ask, "full": revision.full_ask}
    for field, adjusted, prefix in ESTIMATES:
        setattr(revision, adjusted, _stored(changes[prefix], getattr(revision, field)))
    after = {"poc": revision.poc_ask, "full": revision.full_ask}
    changed = {
        prefix: {"old": before[prefix], "new": after[prefix]} for prefix in after if after[prefix] != before[prefix]
    }
    if not changed:
        return False

    _keep_newer_revision_in_step(project, revision)
    audit.record(
        session,
        actor,
        AUDIT_ADJUST,
        project=project,
        payload={"revision_id": str(revision.id), "revision_number": revision.number, "changes": changed},
        reason=reason.strip(),
    )
    session.flush()
    return True


#: The compute, as the change log labels it.
COMPUTE_LABELS = {"poc": "Proof-of-concept compute", "full": "Finished-product compute"}


@dataclass(frozen=True)
class LoggedChange:
    label: str
    old: str
    new: str


@dataclass(frozen=True)
class LogEntry:
    at: datetime
    actor_sub: str | None
    revision_number: int | None
    reason: str
    changes: list[LoggedChange]


def change_log(session: Session, project: Project) -> list[LogEntry]:
    """Every admin change to `project`'s compute, newest first, with the old and new asks and the reason. The project
    page shows it to the team, reviewers and admins. (Changes to the answers are listed with their revision:
    `krater.services.application_edits.edits_by_revision`.)"""
    events = session.scalars(
        sa.select(AuditEvent)
        .where(AuditEvent.project_id == project.id, AuditEvent.action == AUDIT_ADJUST)
        .order_by(AuditEvent.created_at.desc())
    )
    return [
        LogEntry(
            at=event.created_at,
            actor_sub=event.actor_sub,
            revision_number=event.payload.get("revision_number"),
            reason=event.reason or "",
            changes=[
                LoggedChange(
                    COMPUTE_LABELS.get(field, field),
                    ask_text(change.get("old")) or "None",
                    ask_text(change.get("new")) or "None",
                )
                for field, change in (event.payload.get("changes") or {}).items()
            ],
        )
        for event in events
    ]


def actor_subs(entries: list[LogEntry]) -> set[str]:
    return {entry.actor_sub for entry in entries if entry.actor_sub}


__all__ = [
    "AUDIT_ADJUST",
    "COMPUTE_LABELS",
    "LogEntry",
    "LoggedChange",
    "actor_subs",
    "change_log",
    "ESTIMATES",
    "MAX_GPUS",
    "MAX_REASON_CHARS",
    "MAX_HOURS",
    "AskChange",
    "adjust_compute",
    "ask_text",
    "is_cpu_only",
    "is_partner",
    "can_adjust",
    "check_reason",
    "estimate_ask",
    "revision_for",
]
