"""Reviewers editing a submitted application (docs/SPEC.md "Reviewer edits").

A submitted revision is frozen for its team. Reviewers and admins can still fix it in place, at any point, for a typo,
a clearer answer, or what a funder needs to read while the project waits on them:

- **Who.** Reviewers and admins who aren't on the team or invited to it (`reviewer_notes.can_use`): the same people
  who keep the reviewer notes. The team edits its own drafts as before.
- **What.** The title, the repository link and the application's answers (`FIELDS`). Never the budget, the estimates
  or the amount asked for: money changes only through a review decision or an admin's budget action, which the
  ledger and Quilt follow.
- **Which revision.** `target_revision`: the revision in review, else the approved one (what the funder packet and
  the gallery read), else the newest submitted one. A completion revision isn't an application. A draft the team has
  open takes the same change to any answer it hasn't changed itself, so a resubmission doesn't undo the fix; under an
  amendment in review, the approved revision takes it the same way, so a rejection doesn't undo it either.
- **A record.** Every save that changes something needs a reason, which the team reads, and writes an `AuditEvent`
  (`AUDIT_EDIT`) with each changed field's old and new value: the revision is edited in place, so the audit log is
  its history. The project page lists the edits on the revision, and the project's channel is told.
- **Reviews stand.** An edit during review doesn't reset the approvals already given; reviewers see it in the channel.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, Project, ProjectRevision, RevisionKind, RevisionOutcome
from krater.services import audit, private_keys, quilt_events, reviewer_notes, stash_archives, stash_follows
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed
from krater.services.projects import (
    AFFILIATIONS,
    SUMMARY_MAX_CHARS,
    WORD_LIMITS,
    _clean_url,
    _lock_project,
    clean_links,
    word_count,
)

AUDIT_EDIT = "reviewer_edit_application"
#: The team's own edit of its application in review (`krater.services.team_edits`), listed with these.
AUDIT_TEAM_EDIT = "team_edit_application"
REASON_MAX_CHARS = 2_000
TITLE_MAX_CHARS = 255  # the column's length, as the team's form allows

#: What a reviewer may change, in the order the form asks. `title` and `repo_url` live on the project.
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
)
FIELDS = PROJECT_FIELDS + REVISION_FIELDS

#: How each field reads in the change list.
LABELS = {
    "title": "Title",
    "repo_url": "Repository link",
    "summary": "One-sentence summary",
    "experience": "Who they are and their experience",
    "write_up": "What they're building",
    "affiliation": "Contest or professor",
    "affiliation_detail": "Which contest or professor",
    "compute_use": "How the compute is used",
    "training_data": "Where the training data comes from",
    "open_source_blocked": "Anything stopping it being open source",
    "open_source_obstacles": "What stops it being open source",
    "links": "Other links",
    # The team may change its budget too (`krater.services.team_edits`); reviewers can't.
    "budget_estimate": "Proof of concept estimate",
    "budget_requested_cents": "Amount asked for",
    "full_budget_estimate": "Finished product estimate",
    "full_budget_cents": "Finished product amount",
}


def can_edit(actor: Actor, project: Project) -> bool:
    """Whether `actor` may edit `project`'s submitted application: a reviewer or admin who isn't on its team."""
    return reviewer_notes.can_use(actor, project)


def target_revision(session: Session, project: Project) -> ProjectRevision | None:
    """The submitted application a reviewer edits: the one in review, else the approved one, else the newest one
    submitted. `None` while nothing has been submitted."""
    current = project.current_revision
    if (
        current is not None
        and current.kind is not RevisionKind.COMPLETION
        and current.submitted_at is not None
        and current.outcome is RevisionOutcome.PENDING
    ):
        return current
    if project.approved_revision is not None:
        return project.approved_revision
    return session.scalar(
        sa.select(ProjectRevision)
        .where(
            ProjectRevision.project_id == project.id,
            ProjectRevision.kind != RevisionKind.COMPLETION,
            ProjectRevision.submitted_at.is_not(None),
        )
        .order_by(ProjectRevision.number.desc())
        .limit(1)
    )


#: The answers that are free text: compared and saved with line breaks and outer whitespace normalized.
_TEXT_FIELDS = (
    "title",
    "summary",
    "experience",
    "write_up",
    "affiliation_detail",
    "compute_use",
    "training_data",
    "open_source_obstacles",
)
#: Fields whose text can carry a link Stash should keep: every one but the title and the two choices.
_LINK_FIELDS = frozenset(FIELDS) - {"title", "affiliation", "open_source_blocked"}


def values_of(project: Project, revision: ProjectRevision) -> dict:
    """The fields' values today, as the form shows them."""
    values = {field: getattr(project, field) for field in PROJECT_FIELDS}
    values.update({field: getattr(revision, field) for field in REVISION_FIELDS})
    values["repo_url"] = values["repo_url"] or ""
    values["links"] = list(values["links"] or [])
    return values


def _normalized_text(text: str | None) -> str:
    # A browser sends a textarea's line breaks as CRLF.
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _comparable(values: dict) -> dict:
    """`values` as `edit` compares them: free text normalized, so an answer stored with CRLF line breaks or trailing
    spaces (as a browser sent it) isn't "changed" by a form that sends it back the same."""
    result = dict(values)
    for field in _TEXT_FIELDS:
        result[field] = _normalized_text(result[field])
    result["repo_url"] = (result["repo_url"] or "").strip()
    result["links"] = [link.strip() for link in result["links"] or [] if link and link.strip()]
    result["open_source_blocked"] = bool(result["open_source_blocked"])
    return result


def _clean(posted: dict, changed: tuple[str, ...]) -> dict:
    """`posted`'s `changed` fields checked and tidied the way the team's form is; `ValidationFailed` keyed by field.
    Only what changes is checked, so an answer submitted before a rule existed doesn't block fixing another one."""
    errors: dict[str, str] = {}
    values = dict(posted)
    if "title" in changed:
        if not values["title"]:
            errors["title"] = "A project needs a title."
        elif len(values["title"]) > TITLE_MAX_CHARS:
            errors["title"] = f"Keep it to {TITLE_MAX_CHARS} characters."
    if "summary" in changed and len(values["summary"]) > SUMMARY_MAX_CHARS:
        errors["summary"] = f"Keep it to one sentence: {SUMMARY_MAX_CHARS} characters at most."
    for field, limit in WORD_LIMITS.items():
        if field in changed and word_count(values[field]) > limit:
            errors[field] = f"Keep it to {limit} words."
    if "affiliation" in changed and values["affiliation"] not in AFFILIATIONS:
        errors["affiliation"] = "Choose one of the answers."
    if "repo_url" in changed:
        try:
            values["repo_url"] = _clean_url("repo_url", values["repo_url"]) or ""
        except ValidationFailed as exc:
            errors.update(exc.errors)
    if "links" in changed:
        try:
            values["links"] = clean_links(values["links"])
        except ValidationFailed as exc:
            errors.update(exc.errors)
    errors |= private_keys.errors({field: values[field] for field in _TEXT_FIELDS if field in changed})
    if errors:
        raise ValidationFailed(errors)
    return values


@dataclass(frozen=True)
class Edited:
    """What `edit` changed: the revision it edited and the fields, in form order. Empty when nothing changed."""

    revision: ProjectRevision
    fields: tuple[str, ...]
    draft_fields: tuple[str, ...] = ()  # also carried into the team's open draft
    approved_fields: tuple[str, ...] = ()  # also carried into the approved revision, under an amendment in review
    #: A team edit's changed amounts, `(before, after)` in cents, by field.
    amounts: dict[str, tuple[int | None, int | None]] = dc_field(default_factory=dict)


def edit(session: Session, actor: Actor, project: Project, *, posted: dict, reason: str) -> Edited:
    """Change `project`'s submitted application (`target_revision`) to `posted`, which carries every field in
    `FIELDS`. Flushes, doesn't commit; the caller tells the project's channel after the commit.

    `NotAllowed` for anyone but a reviewer or admin off the team; `InvalidState` while nothing has been submitted;
    `ValidationFailed` keyed by field (and `reason`, required when something changes)."""
    if not can_edit(actor, project):
        raise NotAllowed("Only a reviewer or an admin who isn't on the team may edit its application.")
    missing = [field for field in FIELDS if field not in posted]
    if missing:
        raise ValueError(f"missing fields {missing!r}")
    reason = _normalized_text(reason)

    _lock_project(session, project)
    revision = target_revision(session, project)
    if revision is None:
        raise InvalidState("This project hasn't submitted an application yet, so there's nothing to edit.")
    before = values_of(project, revision)
    stored, wanted = _comparable(before), _comparable({field: posted[field] for field in FIELDS})
    if not wanted["open_source_blocked"]:
        wanted["open_source_obstacles"] = ""  # only asked while the answer is yes
    changed = tuple(field for field in FIELDS if wanted[field] != stored[field])
    if not changed:
        return Edited(revision=revision, fields=())
    values = _clean(wanted, changed)
    if not reason:
        raise ValidationFailed({"reason": "Say why you're changing it. The team reads this."})
    if len(reason) > REASON_MAX_CHARS:
        raise ValidationFailed({"reason": f"Keep it to {REASON_MAX_CHARS:,} characters."})
    private_keys.refuse({"reason": reason})

    for field in changed:
        value = values[field]
        if field == "repo_url":
            project.repo_url = value or None
        elif field in PROJECT_FIELDS:
            setattr(project, field, value)
        else:
            setattr(revision, field, list(value) if field == "links" else value)

    # The team's open draft keeps what they changed themselves, and takes the fix for the rest.
    draft_fields: tuple[str, ...] = ()
    draft = project.current_revision
    if (
        draft is not None
        and draft is not revision
        and draft.submitted_at is None
        and draft.kind is not RevisionKind.COMPLETION
    ):
        draft_fields = _carry(draft, changed, stored, values)
    # An amendment (or top-up) in review copies the approved answers: the approved revision takes the fix too, so it
    # stays fixed in the funder packet and the gallery if the amendment is rejected.
    approved_fields: tuple[str, ...] = ()
    approved = project.approved_revision
    if approved is not None and approved is not revision:
        approved_fields = _carry(approved, changed, stored, values)

    audit.record(
        session,
        actor,
        AUDIT_EDIT,
        project=project,
        payload={
            "revision_id": str(revision.id),
            "revision_number": revision.number,
            "changes": {field: {"before": before[field], "after": values[field]} for field in changed},
            "draft_fields": list(draft_fields),
            "approved_fields": list(approved_fields),
        },
        reason=reason,
    )
    session.flush()
    if "title" in changed:
        quilt_events.sync_project(session, project)
    if _LINK_FIELDS & set(changed):
        # A new link in an answer is archived like a submitted one, so reviewers keep a copy of what they point at.
        stash_archives.sync_project(session, project, revision)
    # A fixed repository link moves the follow; any edit restarts a follow Stash stopped or ended.
    stash_follows.sync(session, project)
    return Edited(revision=revision, fields=changed, draft_fields=draft_fields, approved_fields=approved_fields)


def _carry(other: ProjectRevision, changed: tuple[str, ...], stored: dict, values: dict) -> tuple[str, ...]:
    """Set each changed answer on `other` (an open draft, or the approved revision) where it still reads as the edited
    revision did before the edit; return those fields."""
    other_values = _comparable({field: getattr(other, field) for field in REVISION_FIELDS} | _PROJECT_PLACEHOLDERS)
    carried = []
    for field in changed:
        if field in REVISION_FIELDS and other_values[field] == stored[field]:
            setattr(other, field, list(values[field]) if field == "links" else values[field])
            carried.append(field)
    return tuple(carried)


_PROJECT_PLACEHOLDERS = {"title": "", "repo_url": ""}  # project fields: never carried, they're shared


@dataclass(frozen=True)
class EditRecord:
    """One reviewer edit, as the project page lists it under its revision."""

    at: datetime
    actor_id: object
    fields: tuple[str, ...]
    reason: str | None
    by_team: bool = False

    @property
    def labels(self) -> list[str]:
        return [LABELS.get(field, field) for field in self.fields]


def edits_by_revision(session: Session, project: Project) -> dict[str, list[EditRecord]]:
    """Every edit of `project`'s revisions, by reviewers and by the team (`team_edits`), oldest first, keyed by
    revision id (as a string)."""
    events = session.scalars(
        sa.select(AuditEvent)
        .where(AuditEvent.project_id == project.id, AuditEvent.action.in_((AUDIT_EDIT, AUDIT_TEAM_EDIT)))
        .order_by(AuditEvent.created_at)
    )
    result: dict[str, list[EditRecord]] = {}
    for event in events:
        payload = event.payload or {}
        record = EditRecord(
            at=event.created_at,
            actor_id=event.actor_id,
            fields=tuple(f for f in LABELS if f in (payload.get("changes") or {})),
            reason=event.reason,
            by_team=event.action == AUDIT_TEAM_EDIT,
        )
        result.setdefault(payload.get("revision_id", ""), []).append(record)
    return result


def describe(edited: Edited) -> str:
    """The line the project's channel reads."""
    labels = ", ".join(LABELS[field].lower() if i else LABELS[field] for i, field in enumerate(edited.fields))
    return f"Edited revision {edited.revision.number}'s application: {labels}."


__all__ = [
    "AUDIT_EDIT",
    "AUDIT_TEAM_EDIT",
    "FIELDS",
    "LABELS",
    "REASON_MAX_CHARS",
    "EditRecord",
    "Edited",
    "can_edit",
    "describe",
    "edit",
    "edits_by_revision",
    "target_revision",
    "values_of",
]
