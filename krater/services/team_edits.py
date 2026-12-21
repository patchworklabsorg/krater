"""The team editing its own application while it waits for review (docs/SPEC.md "Team edits in review", issue #124).

A submitted proposal used to be frozen for its team until a decision: only reviewers and admins could change it
(`krater.services.application_edits`), and withdrawing ended the project, so teams kept improving drafts instead of
submitting them. Now the team can change its submitted application in place while the project is `pending_review`:

- **Who and when.** A member of the team, while the project is `pending_review` and its proposal is the revision in
  review. Not an amendment or a completion: those have their own drafts.
- **What.** Everything the team's form asks: the answers, the title and repository link, and the budget (both
  estimates and the amount asked for; maintainer decision, Dec 20, 2026). The application must stay complete: an
  edit that leaves an answer missing or too long is refused, as a submit would be.
- **Reviews stand,** even after approvals (maintainer decision, Dec 20, 2026). Reviewers see every edit in the
  project's channel. An approval that chose no amount of its own grants what the revision asks for when the
  decision is made (`projects._granted_cents`), so a changed amount is called out in the channel.
- **A record.** Each save that changes something needs a short note for reviewers, and writes an `AuditEvent`
  (`AUDIT_TEAM_EDIT`) with each field's old and new value; the project page lists it under the revision, with the
  reviewers' edits (`application_edits.edits_by_revision`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from krater.models import Project, ProjectRevision, ProjectStatus, RevisionKind, RevisionOutcome
from krater.services import audit, private_keys, quilt_events, stash_archives, stash_follows, teams
from krater.services.actor import Actor
from krater.services.application_edits import (
    AUDIT_TEAM_EDIT,
    LABELS,
    REASON_MAX_CHARS,
    Edited,
)
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.projects import _lock_project, application_errors, apply_answers

#: What the team's form changes, in form order. `title` and `repo_url` live on the project.
PROJECT_FIELDS = ("title", "repo_url")
REVISION_FIELDS = (
    "summary",
    "experience",
    "write_up",
    "affiliation",
    "affiliation_detail",
    "compute_use",
    "training_data",
    "open_source_blocked",
    "open_source_obstacles",
    "links",
    "budget_estimate",
    "budget_requested_cents",
    "full_budget_estimate",
    "full_budget_cents",
)
FIELDS = PROJECT_FIELDS + REVISION_FIELDS
#: The fields whose text can carry a link Stash should keep.
_LINK_FIELDS = frozenset(FIELDS) - {
    "title",
    "affiliation",
    "open_source_blocked",
    "budget_estimate",
    "budget_requested_cents",
    "full_budget_estimate",
    "full_budget_cents",
}
_TEXT_FIELDS = frozenset(
    {
        "title",
        "summary",
        "experience",
        "write_up",
        "affiliation_detail",
        "compute_use",
        "training_data",
        "open_source_obstacles",
    }
)
#: What `apply_answers` takes from the form that a team edit leaves alone: the box was ticked at submit.
_IGNORED = ("criteria_read", "teammates", "demo_url", "screenshot_keys", "tags")


def _dollars(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def pending_revision(project: Project) -> ProjectRevision | None:
    """The proposal in review that the team may edit, or `None`."""
    current = project.current_revision
    if (
        project.status is ProjectStatus.PENDING_REVIEW
        and current is not None
        and current.kind is RevisionKind.PROPOSAL
        and current.submitted_at is not None
        and current.outcome is RevisionOutcome.PENDING
    ):
        return current
    return None


def can_edit(actor: Actor, project: Project) -> bool:
    """Whether `actor` may edit `project`'s application in review now: on the team, with a proposal in review."""
    return teams.on_team(project, actor.user.id) and pending_revision(project) is not None


def _value(project: Project, revision: ProjectRevision, field: str) -> Any:
    value = getattr(project if field in PROJECT_FIELDS else revision, field)
    if field in _TEXT_FIELDS:
        return (value or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if field == "repo_url":
        return value or ""
    if field == "links":
        return list(value or [])
    if field == "open_source_blocked":
        return bool(value)
    return value


def _snapshot(project: Project, revision: ProjectRevision) -> dict[str, Any]:
    return {field: _value(project, revision, field) for field in FIELDS}


def edit(session: Session, actor: Actor, project: Project, *, changes: dict[str, Any], note: str) -> Edited:
    """Apply the team's form (`changes`, as `application_form.parse` gives them) to the proposal in review. Flushes,
    doesn't commit; the caller tells the project's channel after the commit.

    `NotAllowed` off the team; `InvalidState` when no proposal is in review; `ValidationFailed` keyed by field when
    the application would no longer be complete, or `note` is missing."""
    if not teams.on_team(project, actor.user.id):
        raise NotAllowed("Only the project's team may edit its application.")
    _lock_project(session, project)
    revision = pending_revision(project)
    if revision is None:
        raise InvalidState("Only a proposal waiting for review can be edited this way.")
    note = (note or "").replace("\r\n", "\n").strip()

    before = _snapshot(project, revision)
    apply_answers(project, revision, **{k: v for k, v in changes.items() if k not in _IGNORED})
    after = _snapshot(project, revision)
    changed = tuple(field for field in FIELDS if after[field] != before[field])
    if not changed:
        return Edited(revision=revision, fields=())

    errors = {field: message for field, message in application_errors(project, revision).items()}
    errors.pop("criteria_read", None)
    if errors:
        raise ValidationFailed(errors)
    if not note:
        raise ValidationFailed({"note": "Say in a line what you changed. Reviewers read it in the channel."})
    if len(note) > REASON_MAX_CHARS:
        raise ValidationFailed({"note": f"Keep it to {REASON_MAX_CHARS:,} characters."})
    private_keys.refuse({"note": note})

    audit.record(
        session,
        actor,
        AUDIT_TEAM_EDIT,
        project=project,
        payload={
            "revision_id": str(revision.id),
            "revision_number": revision.number,
            "changes": {field: {"before": before[field], "after": after[field]} for field in changed},
        },
        reason=note,
    )
    session.flush()
    if {"title", "budget_requested_cents"} & set(changed):
        quilt_events.sync_project(session, project)
    if _LINK_FIELDS & set(changed):
        stash_archives.sync_project(session, project, revision)
    stash_follows.sync(session, project)
    return Edited(
        revision=revision,
        fields=changed,
        amounts={
            field: (before[field], after[field])
            for field in ("budget_requested_cents", "full_budget_cents")
            if field in changed
        },
    )


def describe(edited: Edited) -> str:
    """The line the project's channel reads."""
    labels = [LABELS[field] for field in edited.fields if field not in edited.amounts]
    parts = [", ".join(label.lower() if i else label for i, label in enumerate(labels))] if labels else []
    for field, (old, new) in edited.amounts.items():
        parts.append(f"{LABELS[field]} {_dollars(old or 0)} → {_dollars(new or 0)}")
    line = f"The team edited revision {edited.revision.number}'s application, in review: " + "; ".join(parts) + "."
    if "budget_requested_cents" in edited.amounts:
        line += " Approvals given so far stand; one that chose no amount of its own grants the new amount."
    return line


__all__ = ["FIELDS", "can_edit", "describe", "edit", "pending_revision"]
