"""Reviewers' notes on a project: one internal note and one for OSPool (docs/SPEC.md "Reviewer notes").

- **Who.** Reviewers and admins read and edit both, except on a project they lead, are on or are invited to
  (`teams.has_conflict`): notes about a team must not reach it. The team never sees either.
- **Where they go.** The internal notes stay in Krater. The notes for OSPool go in the funder packet when an admin
  ticks them (`krater.services.funder_packet`), and nowhere else.
- **Audit.** Each save that changes a note writes an `AuditEvent` with the new text of what changed, so the audit
  log holds every version.
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import Project
from krater.services import audit, teams
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, ValidationFailed

AUDIT_UPDATE = "reviewer_notes_update"
MAX_CHARS = 10_000


def can_use(actor: Actor, project: Project) -> bool:
    """Whether `actor` may read and edit `project`'s notes."""
    return (actor.is_reviewer or actor.is_admin) and not teams.has_conflict(project, actor.user.id)


def normalized_text(text: str | None) -> str:
    # A browser sends a textarea's line breaks as CRLF.
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def update(session: Session, actor: Actor, project: Project, *, internal: str, ospool: str) -> bool:
    """Set `project`'s internal notes and its notes for OSPool. Returns whether either changed. Flushes, doesn't
    commit."""
    if not can_use(actor, project):
        raise NotAllowed("Only a reviewer or an admin who isn't on the team may edit its notes.")
    new = {"reviewer_notes": normalized_text(internal), "ospool_notes": normalized_text(ospool)}
    errors = {key: f"Keep it under {MAX_CHARS:,} characters." for key, text in new.items() if len(text) > MAX_CHARS}
    if errors:
        raise ValidationFailed(errors)

    # Lock the row so two reviewers saving at once each audit what they actually replaced.
    session.execute(sa.select(Project.id).where(Project.id == project.id).with_for_update())
    session.refresh(project, attribute_names=["reviewer_notes", "ospool_notes"])
    changed = {key: text for key, text in new.items() if getattr(project, key) != text}
    if not changed:
        return False
    for key, text in changed.items():
        setattr(project, key, text)
    audit.record(session, actor, AUDIT_UPDATE, project=project, payload=changed)
    session.flush()
    return True


__all__ = ["AUDIT_UPDATE", "MAX_CHARS", "can_use", "update"]
