"""An admin's change to the hours a team asked for (docs/SPEC.md "Admin overrides").

- **What.** The hours of the proof of concept's estimate and of the finished product's, on the revision the funder
  packet sends (`revision_for`): the approved one, else the newest one. The team's estimate stays as they made it,
  with its card and its dollar totals; only the hours a partner sees change. The budget doesn't change either: that
  is what Adjust budget is for.
- **Why.** A partner such as OSPool can ask a team for other hours. The admin makes the change once the team agrees,
  so the team needn't resubmit.
- **Later revisions.** The change carries to the next revision as the team's answers do (`projects._answers_of`),
  so an amendment or a reopened draft keeps it, until the team changes that estimate's card or hours: then the team's
  new answer is its request (`projects.update_draft`). A change made after the next revision opened goes to it too
  (`_keep_newer_revision_in_step`).
- **Who.** An admin who isn't on the team (`teams.has_conflict`), with a reason. Each change writes an `AuditEvent`
  with the hours before and after.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from krater.models import Project, ProjectRevision, RevisionOutcome
from krater.services import audit, teams
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, ValidationFailed

AUDIT_ADJUST = "admin_adjust_hours"
#: A little over eleven years of one machine: well past any request, and it keeps a typo out.
MAX_HOURS = 100_000.0


def revision_for(project: Project) -> ProjectRevision | None:
    """The revision whose hours an admin changes, and the one the funder packet sends: the approved revision, else
    the newest one (a draft too, as the packet sends it). `None` for a project with no revision."""
    return project.approved_revision or project.current_revision


def can_adjust(actor: Actor, project: Project) -> bool:
    """Whether `actor` may change `project`'s hours: an admin not on its team, on a revision with an estimate."""
    revision = revision_for(project)
    return (
        actor.is_admin
        and not teams.has_conflict(project, actor.user.id)
        and revision is not None
        and (bool(revision.budget_estimate) or bool(revision.full_budget_estimate))
    )


def _check(field: str, hours: float | None, estimate: dict | None, errors: dict[str, str]) -> None:
    if hours is None:
        return
    if not estimate:
        errors[field] = "The team gave no estimate here, so there are no hours to change."
    elif not 0 < hours <= MAX_HOURS:
        errors[field] = f"Enter hours above 0 and at most {MAX_HOURS:,.0f}."


def _stored(hours: float | None, estimate: dict | None) -> float | None:
    # The team's own hours are stored as no change, so the page doesn't call them an admin's.
    if hours is None or not estimate or hours == float(estimate.get("hours") or 0):
        return None
    return hours


_ESTIMATES = (("budget_estimate", "hours_adjusted"), ("full_budget_estimate", "full_hours_adjusted"))


def estimate_ask(estimate: dict | None) -> tuple | None:
    """What the team chose in an estimate: the machine and the hours, not the prices, which change each time the
    form prices it again."""
    if not estimate:
        return None
    return tuple(estimate.get(key) for key in ("accelerator_name", "accelerator_count", "cpu_cores", "hours"))


def _keep_newer_revision_in_step(project: Project, revision: ProjectRevision) -> None:
    """An amendment or completion opened before this change copied `revision`'s estimates, and is sent once it is
    approved: give it the same change, for each estimate the team hasn't changed since. An amendment's "what you need
    now" starts as the finished product's estimate (`projects.start_amendment`), so an estimate is matched by what it
    asks for, its own kind first."""
    newer = project.current_revision
    if newer is None or newer is revision or newer.outcome is not RevisionOutcome.PENDING:
        return
    for field, adjusted in _ESTIMATES:
        ask = estimate_ask(getattr(newer, field))
        if ask is None:
            continue
        sources = sorted(_ESTIMATES, key=lambda pair: pair[0] != field)
        for source_field, source_adjusted in sources:
            if estimate_ask(getattr(revision, source_field)) == ask:
                setattr(newer, adjusted, getattr(revision, source_adjusted))
                break


def adjust_hours(
    session: Session,
    actor: Actor,
    project: Project,
    *,
    hours: float | None,
    full_hours: float | None,
    reason: str,
) -> bool:
    """Set the hours of `project`'s proof of concept (`hours`) and finished product (`full_hours`). `None` gives back
    the team's own hours, and so does the team's own number. Returns whether anything changed. Admin only, and never
    on the admin's own project; `reason` is required. Flushes, doesn't commit."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change the hours a team asked for.")
    if teams.has_conflict(project, actor.user.id):
        raise NotAllowed("You're on this project's team, so another admin has to change its hours.")

    # Lock the row and reload it, as `projects._lock_project` does: two admins saving at once each audit what they
    # actually replaced, and an approval that commits first moves the change to the newly approved revision.
    session.flush()
    session.expire(project)
    session.refresh(project, with_for_update=True)
    revision = revision_for(project)
    if revision is None:
        raise InvalidState("The project has no application, so there are no hours to change.")
    session.refresh(revision)

    errors: dict[str, str] = {}
    _check("hours", hours, revision.budget_estimate, errors)
    _check("full_hours", full_hours, revision.full_budget_estimate, errors)
    if not (reason and reason.strip()):
        errors["reason"] = "A reason is required."
    if errors:
        raise ValidationFailed(errors)

    before = {"hours": revision.poc_hours, "full_hours": revision.full_hours}
    revision.hours_adjusted = _stored(hours, revision.budget_estimate)
    revision.full_hours_adjusted = _stored(full_hours, revision.full_budget_estimate)
    after = {"hours": revision.poc_hours, "full_hours": revision.full_hours}
    if after == before:
        return False

    _keep_newer_revision_in_step(project, revision)
    audit.record(
        session,
        actor,
        AUDIT_ADJUST,
        project=project,
        payload={
            "revision_id": str(revision.id),
            "old_hours": before["hours"],
            "new_hours": after["hours"],
            "old_full_hours": before["full_hours"],
            "new_full_hours": after["full_hours"],
        },
        reason=reason.strip(),
    )
    session.flush()
    return True


__all__ = ["AUDIT_ADJUST", "MAX_HOURS", "adjust_hours", "can_adjust", "estimate_ask", "revision_for"]
