"""The funder packet: the proposals an admin shares with a funder, for now OSPool (docs/SPEC.md "Funder packet").

The admin decides what goes to OSPool. The page lists every project, whatever its status, and the admin ticks the
ones to send; Krater makes them into a PDF the admin sends themselves. The packet is what leaves Krater, so the rules
here decide what a funder sees.

- **Which projects.** Exactly the ones the admin ticked. Nothing is filtered or ticked for them: the list shows each
  project's status and whether its whole team is verified US residents (OSPool takes only US residents), and the
  admin chooses.
- **Which fields.** The admin ticks them too, from `FIELDS`; the title always goes. Ticked at first: summary, compute
  use, training data, status, the proof-of-concept compute (hardware and hours, never dollars), the team's names,
  whether every member is a verified US resident, a project's OSPool usage when an OSPool grant funds it (as OSG's
  public accounting reports it, in hours), and the reviewers' notes for OSPool when a project has them
  (`krater.services.reviewer_notes`; never the internal notes). The application's other answers (write-up, experience,
  contest or professor, open source, repo, finished-project compute) go only when ticked. Members under 18 are named as
  the admin picks for the export (`parse_minor_names`; full names unless they choose otherwise), not by the gallery's
  setting. Never emails, Patchwork IDs, demographics, secrets, logs or anything else: a field is shared only when it is
  added to `FIELDS`.
- **Fresh or not.** The export reads names and residency fresh from Weave and fails closed when Weave can't be
  reached (`FunderPacketUnavailable`). The admin's page view may use the directory cache, and still lists every
  project when Weave is down.
- **Audit.** Every export writes an `AuditEvent` with the projects and the fields in it.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import GalleryMinorNames, Project, ProjectRevision, ProjectStatus
from krater.services import (
    audit,
    budget,
    compute_requests,
    funding_holds,
    grants,
    ospool_grants,
    people,
    pricing,
    residency,
)
from krater.services.actor import Actor
from krater.services.errors import FunderPacketUnavailable, NotAllowed, ValidationFailed
from krater.services.guardian import team_users
from krater.services.residency import TeamResidency
from krater.weave import WeaveClient, WeaveUnavailableError

AUDIT_EXPORT = "funder_packet_export"

FUNDER_OSPOOL = "ospool"
FORMAT_PDF = "pdf"

STATUS_LABELS = {
    ProjectStatus.DRAFT: "Draft, not submitted",
    ProjectStatus.PENDING_REVIEW: "Waiting for review",
    ProjectStatus.CHANGES_REQUESTED: "Changes requested",
    ProjectStatus.APPROVED: "Approved",
    ProjectStatus.PENDING_COMPLETION_REVIEW: "Approved, completion in review",
    ProjectStatus.COMPLETION_CHANGES_REQUESTED: "Approved, completion in review",
    ProjectStatus.COMPLETED: "Completed",
    ProjectStatus.WITHDRAWN: "Withdrawn",
}


@dataclass(frozen=True)
class Field:
    """One thing the admin may send about each project."""

    key: str
    label: str
    #: Ticked when the page opens.
    default: bool


#: What a packet may hold about each project, in order. The PDF prints the short facts (`funder_export`) in a table
#: under the title, then the answers. The title always goes.
FIELDS = (
    Field("summary", "Summary", True),
    Field("write_up", "Write-up", False),
    Field("experience", "Experience", False),
    Field("affiliation", "Contest or professor", False),
    Field("open_source", "Open source", False),
    Field("repo_url", "Repo", False),
    Field("compute_use", "Compute use", True),
    Field("training_data", "Training data", True),
    Field("status", "Status", True),
    # Compute asks go as hardware and hours, never dollars (maintainer decision, Dec 15, 2026).
    Field("gpu", "Proof-of-concept compute", True),
    Field("full_estimate", "Finished-project compute", False),
    Field("team", "Team", True),
    Field("residency", "US residency", True),
    # Only on a project with an OSPool grant (`krater.services.ospool_grants`); left out of the others' entries.
    Field("ospool_usage", "OSPool usage", True),
    # Reviewers' notes for OSPool (`krater.services.reviewer_notes`); left out of a project's entry when it has none.
    # Never the internal notes.
    Field("ospool_notes", "Notes from Patchwork reviewers", True),
)
FIELD_KEYS = tuple(field.key for field in FIELDS)
DEFAULT_FIELDS = tuple(field.key for field in FIELDS if field.default)

_AFFILIATION_LABELS = {"contest": "A contest", "professor": "A professor", "both": "A contest and a professor"}


def parse_fields(keys: Collection[str]) -> tuple[str, ...]:
    """The ticked fields, in `FIELDS` order. Raises `ValidationFailed` for a key Krater doesn't know: a field leaves
    Krater only when it is listed."""
    unknown = set(keys) - set(FIELD_KEYS)
    if unknown:
        raise ValidationFailed({"fields": f"Unknown fields: {', '.join(sorted(unknown))}."})
    return tuple(key for key in FIELD_KEYS if key in keys)


@dataclass(frozen=True)
class GpuEstimate:
    """The proposal's compute estimate, as the team made it on the application form, with any change an admin made
    (`krater.services.compute_requests`)."""

    count: int
    name: str
    hours: float
    interruptible: bool
    #: CPU only: the cores and RAM of each instance, and how many instances; `None` for GPUs.
    cpu_cores: int | None = None
    memory_gb: float | None = None
    instances: int = 1
    #: Partner compute: how many machines at once, with `count` GPUs each.
    machines: int = 1

    @property
    def core_hours(self) -> float:
        return (self.cpu_cores or 0) * self.instances * self.hours

    @property
    def text(self) -> str:
        """`"2× RTX3060 for 10 hours (20 GPU-hours), interruptible"`, or
        `"CPU only, 100 instances of 4 cores, 8 GB RAM each for 10 hours (4,000 core-hours), on-demand"`."""
        kind = "interruptible" if self.interruptible else "on-demand"
        if self.cpu_cores:
            shape = pricing.cpu_shape_text(self.cpu_cores, self.memory_gb, self.instances)
            return f"CPU only, {shape} for {_hours(self.hours)} ({_count(self.core_hours)} core-hours), {kind}"
        gpu_hours = self.machines * self.count * self.hours
        shape = f"{self.count}× {self.name}"
        if self.machines > 1:
            shape = pricing.machines_text(self.machines, self.count, self.name)
        return f"{shape} for {_hours(self.hours)} ({gpu_hours:g} GPU-hours), {kind}"


def _count(value: float) -> str:
    """`4,000`, `12.5`: thousands separated, never in exponent form."""
    return f"{int(value):,}" if value == int(value) else f"{value:,.2f}".rstrip("0").rstrip(".")


def _hours(hours: float) -> str:
    return f"{hours:g} hour{'' if hours == 1 else 's'}"


@dataclass(frozen=True)
class Candidate:
    """One project on the admin's list. Only for the admin's page: none of it leaves Krater."""

    project_id: uuid.UUID
    title: str
    summary: str
    status: ProjectStatus
    requested_cents: int
    granted_cents: int
    #: `None` when Weave couldn't be reached for the page view.
    residency: TeamResidency | None

    @property
    def status_label(self) -> str:
        return STATUS_LABELS[self.status]


@dataclass(frozen=True)
class PacketRow:
    """One project as a funder sees it. Everything here may leave Krater."""

    project_id: uuid.UUID
    title: str
    summary: str
    compute_use: str
    training_data: str
    status: ProjectStatus
    gpu: GpuEstimate | None
    team_names: list[str]
    #: Team members the packet doesn't name (Weave didn't return them, or the gallery rule hides minors' names).
    unnamed: int
    team_size: int
    #: Every team member is a verified US resident in Weave, checked when the packet was made.
    all_us_residents: bool
    write_up: str = ""
    experience: str = ""
    #: "Neither", or which and who (`_AFFILIATION_LABELS` and the team's detail).
    affiliation: str = ""
    #: Whether anything would stop the team open-sourcing it, and what.
    open_source: str = ""
    repo_url: str = ""
    full_gpu: GpuEstimate | None = None
    #: What an approved project waits on: funding, a 3rd party review or verification, or "OSPool" when an OSPool
    #: grant funds it (`funding_holds.approval_label`).
    hold_label: str = ""
    #: Its OSPool grant's usage to date (`ospool_grants.usage_text`); empty without one.
    ospool_usage: str = ""
    #: Reviewers' notes for OSPool (`krater.services.reviewer_notes`); empty without any.
    ospool_notes: str = ""

    @property
    def status_label(self) -> str:
        label = STATUS_LABELS[self.status]
        if self.hold_label == funding_holds.OSPOOL:
            return f"{label}, funded by an OSPool grant"
        return f"{label}, {self.hold_label.lower()}" if self.hold_label else label


@dataclass(frozen=True)
class Packet:
    funder: str
    generated_at: datetime
    rows: list[PacketRow]
    #: The ticked fields, in `FIELDS` order (the title always goes).
    fields: tuple[str, ...] = DEFAULT_FIELDS
    #: How it names team members under 18 (`parse_minor_names`).
    minor_names: GalleryMinorNames = GalleryMinorNames.FULL


def parse_minor_names(value: str | None) -> GalleryMinorNames:
    """The admin's choice of how the packet names team members under 18; full names when they made none. Its own
    choice, not the public gallery's: OSPool reviews the team, the gallery is public (maintainer decision, Dec 15,
    2026). Raises `ValidationFailed` for anything else."""
    if not value:
        return GalleryMinorNames.FULL
    try:
        return GalleryMinorNames(value)
    except ValueError:
        raise ValidationFailed({"minor_names": "Unknown choice for members under 18."}) from None


def _require_admin(actor: Actor) -> None:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may share proposals with funders.")


def candidates(session: Session, weave_client: WeaveClient, actor: Actor) -> list[Candidate]:
    """Every project, newest first, for the admin to pick from. Admin only. Uses the directory cache, and gives
    `residency=None` for a project whose team Weave couldn't be asked about."""
    _require_admin(actor)
    found = session.scalars(sa.select(Project).where(Project.admin_test.is_(False)).order_by(Project.created_at.desc()))
    rows = []
    for project in found:
        revision = compute_requests.revision_for(project)
        rows.append(
            Candidate(
                project_id=project.id,
                title=project.title,
                summary=revision.summary if revision else "",
                status=project.status,
                requested_cents=revision.budget_requested_cents if revision else 0,
                granted_cents=budget.ceiling_cents(session, project),
                residency=residency.team_status_for_display(session, weave_client, project),
            )
        )
    return rows


def build(
    session: Session,
    weave_client: WeaveClient,
    actor: Actor,
    *,
    project_ids: Collection[uuid.UUID],
    fields: Collection[str] = DEFAULT_FIELDS,
    minor_names: GalleryMinorNames = GalleryMinorNames.FULL,
    now: datetime | None = None,
) -> Packet:
    """The OSPool packet of the projects the admin chose (`project_ids`; ids Krater doesn't know are ignored), with
    the `fields` they ticked (`parse_fields`), naming members under 18 as `minor_names` says. Admin only. Reads names
    and residency fresh from Weave, only when those fields are ticked.

    Raises `FunderPacketUnavailable` when Weave can't be reached."""
    _require_admin(actor)
    fields = parse_fields(fields)
    chosen = list(
        session.scalars(
            sa.select(Project)
            .where(Project.id.in_(list(project_ids)), Project.admin_test.is_(False))
            .order_by(Project.created_at.desc())
        )
    )
    rows: list[PacketRow] = []
    try:
        for project in chosen:
            team = team_users(session, project)
            names, unnamed, residents = [], 0, False
            if "team" in fields:
                names, unnamed = people.public_names(weave_client, team, minors=minor_names, fresh=True)
            if "residency" in fields:
                residents = bool(team) and not residency.non_residents(session, weave_client, project, fresh=True)
            rows.append(
                _row(session, project, team_names=names, unnamed=unnamed, team_size=len(team), residents=residents)
            )
    except WeaveUnavailableError as exc:
        raise FunderPacketUnavailable() from exc
    return Packet(
        funder=FUNDER_OSPOOL, generated_at=now or datetime.now(UTC), rows=rows, fields=fields, minor_names=minor_names
    )


def _row(
    session: Session, project: Project, *, team_names: list[str], unnamed: int, team_size: int, residents: bool
) -> PacketRow:
    revision = compute_requests.revision_for(project)
    ospool_grant = ospool_grants.for_project(session, project)
    return PacketRow(
        project_id=project.id,
        title=project.title,
        summary=revision.summary if revision else "",
        compute_use=revision.compute_use if revision else "",
        training_data=revision.training_data if revision else "",
        status=project.status,
        gpu=_gpu(revision.budget_estimate, revision.poc_ask) if revision else None,
        team_names=team_names,
        unnamed=unnamed,
        team_size=team_size,
        all_us_residents=residents,
        write_up=revision.write_up if revision else "",
        experience=revision.experience if revision else "",
        affiliation=_affiliation(revision),
        open_source=_open_source(revision),
        repo_url=project.repo_url or "",
        full_gpu=_gpu(revision.full_budget_estimate, revision.full_ask) if revision else None,
        hold_label=funding_holds.approval_label(
            project,
            verification_held=grants.pending(session, project) is not None,
            ospool=ospool_grant is not None,
        )
        or "",
        ospool_usage=ospool_grants.usage_text(ospool_grant) if ospool_grant is not None else "",
        ospool_notes=project.ospool_notes,
    )


def _affiliation(revision: ProjectRevision | None) -> str:
    if revision is None:
        return ""
    label = _AFFILIATION_LABELS.get(revision.affiliation)
    if label is None:
        return "Neither"
    detail = revision.affiliation_detail.strip()
    return f"{label}: {detail}" if detail else label


def _open_source(revision: ProjectRevision | None) -> str:
    if revision is None:
        return ""
    if not revision.open_source_blocked:
        return "Nothing would stop the team open-sourcing it."
    obstacles = revision.open_source_obstacles.strip()
    return f"Something might stop it: {obstacles}" if obstacles else "Something might stop it."


def _gpu(estimate: dict | None, ask: dict | None = None) -> GpuEstimate | None:
    # `ask` is the revision's own (`ProjectRevision.poc_ask`), as an admin may have changed the team's machine or
    # hours; without it, the estimate's. The basis is always the team's.
    if not estimate or not estimate.get("accelerator_name"):
        return None
    ask = ask or estimate
    return GpuEstimate(
        count=int(ask.get("accelerator_count") or 1),
        name=str(ask.get("accelerator_name") or estimate["accelerator_name"]),
        hours=float(ask.get("hours") or 0),
        interruptible=estimate.get("basis") == "spot",
        cpu_cores=int(ask["cpu_cores"]) if ask.get("cpu_cores") else None,
        memory_gb=float(ask["memory_gb"]) if ask.get("cpu_cores") and ask.get("memory_gb") else None,
        instances=int(ask.get("instances") or 1) if ask.get("cpu_cores") else 1,
        machines=int(ask.get("machines") or 1) if compute_requests.is_partner(ask) else 1,
    )


def record_export(session: Session, actor: Actor, packet: Packet) -> None:
    """Audit an export of `packet` as a PDF. Refuses an empty packet: there is nothing to send. Flushes, doesn't
    commit."""
    _require_admin(actor)
    if not packet.rows:
        raise ValidationFailed({"project_id": "Tick at least one project to send."})
    audit.record(
        session,
        actor,
        AUDIT_EXPORT,
        payload={
            "funder": packet.funder,
            "format": FORMAT_PDF,
            "project_ids": [str(row.project_id) for row in packet.rows],
            "fields": list(packet.fields),
            "minor_names": packet.minor_names.value,
        },
    )


__all__ = [
    "AUDIT_EXPORT",
    "DEFAULT_FIELDS",
    "FIELDS",
    "parse_minor_names",
    "FIELD_KEYS",
    "Field",
    "parse_fields",
    "FORMAT_PDF",
    "FUNDER_OSPOOL",
    "STATUS_LABELS",
    "Candidate",
    "GpuEstimate",
    "Packet",
    "PacketRow",
    "build",
    "candidates",
    "record_export",
]
