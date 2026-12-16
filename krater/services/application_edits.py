"""An admin's changes to a team's application, and the log of every change (docs/SPEC.md "Admin changes to an
application").

- **What.** The answers in `FIELDS`, on the revision the funder packet sends (`compute_requests.revision_for`): the
  approved one, else the newest one. The compute is changed beside them, in `krater.services.compute_requests`.
  The project's title and its budget are not answers here: the title names its Slack channels and Quilt's record,
  and Adjust budget changes the budget.
- **Why.** A partner such as OSPool can ask for changes. The admin makes them once the team agrees, so the team
  needn't resubmit.
- **In place.** An answer is changed on the revision itself, so the project page and the funder packet show the new
  answer. The old answer is kept in the `AuditEvent`, and `change_log` shows both on the project page.
- **Later revisions.** The next revision copies the answers as they are then (`projects._answers_of`). An amendment
  opened before the change gets it too, for each answer the team hasn't changed since (`_keep_newer_revision_in_step`).
- **Not on a draft.** The team may be editing a draft, and its next save sends every answer back: an admin changes a
  sent application only. (The compute can change on a draft: the team's save keeps an admin's change to it.)
- **Who.** An admin who isn't on the team (`teams.has_conflict`), with a reason. The same rules as the team's own
  form apply: the summary's length, the word limits, the affiliation's values, the links, and the answers it needs to
  be sent (`projects.application_errors`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import AuditEvent, Project, ProjectRevision, RevisionOutcome
from krater.services import audit, compute_requests, projects, stash_archives, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_EDIT = "admin_edit_application"

#: The answers an admin may change, with the label the project page and the change log give them.
FIELDS = {
    "summary": "One-sentence summary",
    "experience": "Who they are and their experience",
    "write_up": "The project: what it is, what it builds on, why it matters",
    "affiliation": "Contest or professor",
    "affiliation_detail": "The contest or professor",
    "open_source_blocked": "Anything stopping them open-sourcing it",
    "open_source_obstacles": "What stops them open-sourcing it",
    "compute_use": "How they'll use the compute",
    "training_data": "Where their training data comes from",
    "links": "Other links",
}
#: The compute, as `compute_requests` changes it, in the same log.
COMPUTE_LABELS = {"poc": "Proof-of-concept compute", "full": "Finished-product compute"}
_AFFILIATION_LABELS = {
    "none": "Neither",
    "contest": "A contest",
    "professor": "A professor",
    "both": "A contest and a professor",
}


def can_edit(actor: Actor, project: Project) -> bool:
    """Whether `actor` may change `project`'s answers: an admin not on its team, on a project with an application."""
    revision = compute_requests.revision_for(project)
    return (
        actor.is_admin
        and not teams.has_conflict(project, actor.user.id)
        and revision is not None
        and revision.submitted_at is not None
    )


def _normalized(text: str) -> str:
    # A browser sends a textarea's line breaks as CRLF.
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def _validate(answers: dict) -> dict:
    """The answers cleaned the way the team's form cleans them. Raises `ValidationFailed` by field."""
    unknown = set(answers) - set(FIELDS)
    if unknown:
        raise ValidationFailed({field: "This answer can't be changed here." for field in unknown})
    cleaned: dict = {}
    errors: dict[str, str] = {}
    for field, value in answers.items():
        if field == "open_source_blocked":
            cleaned[field] = bool(value)
        elif field == "links":
            try:
                cleaned[field] = projects.clean_links([link for link in value if link.strip()])
            except ValidationFailed as exc:
                errors.update(exc.errors)
        else:
            cleaned[field] = _normalized(str(value))
    if "summary" in cleaned and len(cleaned["summary"]) > projects.SUMMARY_MAX_CHARS:
        errors["summary"] = f"Keep it to one sentence: {projects.SUMMARY_MAX_CHARS} characters at most."
    for field, limit in projects.WORD_LIMITS.items():
        if field in cleaned and projects.word_count(cleaned[field]) > limit:
            errors[field] = f"Keep it to {limit} words."
    if "affiliation" in cleaned and cleaned["affiliation"] not in projects.AFFILIATIONS:
        errors["affiliation"] = "Choose one of the answers."
    if errors:
        raise ValidationFailed(errors)
    return cleaned


#: The answers the team must give to submit (`projects.application_errors`): an admin can't empty one either.
_REQUIRED = ("summary", "experience", "write_up", "compute_use", "training_data")


def _check_complete(revision: ProjectRevision, cleaned: dict) -> None:
    """The submit-time rules of `projects.application_errors`, on the answers as they would be after the change. Only
    what the admin changes is checked, so an old revision from before a question existed can still change."""
    merged = {field: cleaned.get(field, getattr(revision, field)) for field in FIELDS}
    errors = {field: "This answer can't be empty." for field in _REQUIRED if field in cleaned and not cleaned[field]}
    if (
        {"affiliation", "affiliation_detail"} & cleaned.keys()
        and merged["affiliation"] != "none"
        and not merged["affiliation_detail"].strip()
    ):
        errors["affiliation_detail"] = "Name the contest or professor."
    if (
        {"open_source_blocked", "open_source_obstacles"} & cleaned.keys()
        and merged["open_source_blocked"]
        and not merged["open_source_obstacles"].strip()
    ):
        errors["open_source_obstacles"] = "Say what would stop them open-sourcing it."
    if errors:
        raise ValidationFailed(errors)


def _keep_newer_revision_in_step(project: Project, revision: ProjectRevision, changes: dict) -> None:
    """An amendment opened before this change copied `revision`'s answers, and is sent once it is approved: give it
    the same change, for each answer the team hasn't changed since (it still holds the old one)."""
    newer = project.current_revision
    if newer is None or newer is revision or newer.outcome is not RevisionOutcome.PENDING:
        return
    for field, change in changes.items():
        current = list(getattr(newer, field)) if field == "links" else getattr(newer, field)
        if current == change["old"]:
            setattr(newer, field, list(change["new"]) if field == "links" else change["new"])


def edit_answers(session: Session, actor: Actor, project: Project, *, answers: dict, reason: str) -> list[str]:
    """Change `project`'s answers to `answers` (field -> new value, fields of `FIELDS` only). Returns the fields that
    changed, in `FIELDS` order. Admin only, and never on the admin's own project; `reason` is required. Flushes,
    doesn't commit."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change a team's application.")
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed("You're on this project's team, so another admin has to change it.")

    # Lock the row and reload it, as `projects._lock_project` does: two admins saving at once each audit what they
    # actually replaced.
    session.flush()
    session.expire(project)
    session.refresh(project, with_for_update=True)
    revision = compute_requests.revision_for(project)
    if revision is None:
        raise InvalidState("The project has no application, so there is nothing to change.")
    if revision.submitted_at is None:
        # The team may be editing it: their next save sends every answer and would undo the change unseen.
        raise InvalidState("The team hasn't sent this application yet: ask them to change their draft.")
    session.refresh(revision)

    # Every problem at once: the answers' and the reason's.
    errors: dict[str, str] = {}
    cleaned: dict = {}
    try:
        cleaned = _validate(answers)
    except ValidationFailed as exc:
        errors.update(exc.errors)
    try:
        compute_requests.check_reason(reason)
    except ValidationFailed as exc:
        errors.update(exc.errors)
    if errors:
        raise ValidationFailed(errors)
    if cleaned.get("open_source_blocked") is False:
        cleaned["open_source_obstacles"] = ""  # only asked while the answer is yes, as on the team's form
    _check_complete(revision, cleaned)

    changes = {}
    for field in FIELDS:
        if field not in cleaned:
            continue
        old = list(getattr(revision, field)) if field == "links" else getattr(revision, field)
        # The form sends every answer back: one that only differs by its line breaks or edges isn't a change.
        same = _normalized(old) == cleaned[field] if isinstance(old, str) else old == cleaned[field]
        if not same:
            changes[field] = {"old": old, "new": cleaned[field]}
            setattr(revision, field, cleaned[field])
    if not changes:
        return []

    _keep_newer_revision_in_step(project, revision, changes)
    audit.record(
        session,
        actor,
        AUDIT_EDIT,
        project=project,
        payload={"revision_id": str(revision.id), "revision_number": revision.number, "changes": changes},
        reason=reason.strip(),
    )
    # A new link on a submitted revision, in its links or written in an answer, is archived as a submission's are
    # (`docs/stash-integration.md`). The worker asks Stash later.
    if revision.submitted_at is not None:
        stash_archives.sync_project(session, project, revision)
    session.flush()
    return list(changes)


@dataclass(frozen=True)
class LoggedChange:
    label: str
    old: str
    new: str
    #: Long text: the page folds it away.
    long: bool


@dataclass(frozen=True)
class LogEntry:
    at: datetime
    actor_sub: str | None
    revision_number: int | None
    reason: str
    changes: list[LoggedChange]


def _text(field: str, value) -> str:
    if field in COMPUTE_LABELS:
        return compute_requests.ask_text(value) or "None"
    if field == "affiliation":
        return _AFFILIATION_LABELS.get(value, str(value))
    if field == "open_source_blocked":
        return "Yes" if value else "No"
    if field == "links":
        return "\n".join(value) if value else "None"
    return str(value) if value else "Not answered"


def change_log(session: Session, project: Project) -> list[LogEntry]:
    """Every admin change to `project`'s application and compute, newest first, with the old and new values and the
    reason. The project page shows it to the team, reviewers and admins."""
    events = session.scalars(
        sa.select(AuditEvent)
        .where(
            AuditEvent.project_id == project.id,
            AuditEvent.action.in_((AUDIT_EDIT, compute_requests.AUDIT_ADJUST)),
        )
        .order_by(AuditEvent.created_at.desc())
    )
    entries = []
    for event in events:
        changes = []
        for field, change in (event.payload.get("changes") or {}).items():
            label = COMPUTE_LABELS.get(field) or FIELDS.get(field, field)
            old, new = _text(field, change.get("old")), _text(field, change.get("new"))
            changes.append(LoggedChange(label, old, new, long=max(len(old), len(new)) > 200 or "\n" in old + new))
        entries.append(
            LogEntry(
                at=event.created_at,
                actor_sub=event.actor_sub,
                revision_number=event.payload.get("revision_number"),
                reason=event.reason or "",
                changes=changes,
            )
        )
    return entries


def actor_subs(entries: list[LogEntry]) -> set[str]:
    return {entry.actor_sub for entry in entries if entry.actor_sub}


__all__ = [
    "AUDIT_EDIT",
    "COMPUTE_LABELS",
    "FIELDS",
    "LogEntry",
    "LoggedChange",
    "actor_subs",
    "can_edit",
    "change_log",
    "edit_answers",
]
