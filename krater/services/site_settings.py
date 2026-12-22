"""Site-wide settings (`SiteSettings`, one row): read anywhere, changed by an admin with a reason and an audit event."""

from __future__ import annotations

from sqlalchemy.orm import Session

from krater.models import GalleryMinorNames, SiteSettings
from krater.models.site_settings import SITE_ID
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import NotAllowed, ValidationFailed

AUDIT_UPDATE = "site_settings_update"

#: What admins choose between, as the admin page words it.
GALLERY_MINOR_NAMES_LABELS = {
    GalleryMinorNames.FULL: "Full name",
    GalleryMinorNames.FIRST: "First name only",
    GalleryMinorNames.HIDDEN: "Not named",
}


#: The bounds of the draft reminders' two numbers.
DRAFT_REMINDER_IDLE_DAYS = range(1, 91)
DRAFT_REMINDER_MAX = range(1, 11)


def current(session: Session) -> SiteSettings:
    row = session.get(SiteSettings, SITE_ID)
    if row is None:
        # The migration seeds it; recreate it with the defaults if it was ever deleted.
        row = SiteSettings(id=SITE_ID, gallery_minor_names=GalleryMinorNames.FIRST)
        session.add(row)
        session.flush()
    return row


def set_gallery_minor_names(session: Session, actor: Actor, *, value: str, reason: str) -> None:
    """How the public gallery names team members under 18. Admin only; `reason` required."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change site settings.")
    try:
        choice = GalleryMinorNames(value)
    except ValueError:
        raise ValidationFailed({"gallery_minor_names": "Choose how the gallery names members under 18."}) from None
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    row = current(session)
    if row.gallery_minor_names is choice:
        return
    audit.record(
        session,
        actor,
        AUDIT_UPDATE,
        payload={"changed": {"gallery_minor_names": {"old": row.gallery_minor_names.value, "new": choice.value}}},
        reason=reason.strip(),
    )
    row.gallery_minor_names = choice
    row.updated_by_id = actor.user.id
    session.flush()


def set_draft_reminders(
    session: Session, actor: Actor, *, enabled: bool, idle_days: str, maximum: str, reason: str
) -> None:
    """Turn the weekly draft reminders (`krater.services.draft_reminders`) on or off, and set after how many days
    without a save they start and the most one draft gets. Admin only; `reason` required."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change site settings.")
    errors: dict[str, str] = {}
    new: dict[str, bool | int] = {"draft_reminders_enabled": enabled}
    for field, value, bounds, label in (
        ("draft_reminder_idle_days", idle_days, DRAFT_REMINDER_IDLE_DAYS, "The days without a save"),
        ("draft_reminder_max", maximum, DRAFT_REMINDER_MAX, "The most reminders"),
    ):
        try:
            number = int(value)
        except ValueError:
            number = -1
        if number in bounds:
            new[field] = number
        else:
            errors[field] = f"{label} must be a whole number from {bounds[0]} to {bounds[-1]}."
    if not (reason and reason.strip()):
        errors["reason"] = "A reason is required."
    if errors:
        raise ValidationFailed(errors)
    _change(session, actor, new, reason=reason)


#: The monthly reports an admin turns on one by one, and how the admin page words each.
REPORT_SETTINGS = {
    "member_reports_enabled": "Members who were active that month",
    "guardian_reports_enabled": "Parents and guardians who asked for them in Weave",
    "staff_reports_enabled": "Reviewers and admins",
    "partner_reports_enabled": "Groups that lend compute, once an admin approves each report",
}


def set_monthly_reports(session: Session, actor: Actor, *, enabled: set[str], reason: str) -> None:
    """Turn on the monthly reports in `enabled` (keys of `REPORT_SETTINGS`) and the others off
    (`krater.services.monthly_reports`). Admin only; `reason` required."""
    if not actor.is_admin:
        raise NotAllowed("Only an admin may change site settings.")
    if not (reason and reason.strip()):
        raise ValidationFailed({"reason": "A reason is required."})
    _change(session, actor, {field: field in enabled for field in REPORT_SETTINGS}, reason=reason)


def _change(session: Session, actor: Actor, new: dict[str, bool | int], *, reason: str) -> None:
    """Save the settings in `new` that differ, with one audit event."""
    row = current(session)
    changed = {field: {"old": getattr(row, field), "new": value} for field, value in new.items()}
    changed = {field: change for field, change in changed.items() if change["old"] != change["new"]}
    if not changed:
        return
    audit.record(session, actor, AUDIT_UPDATE, payload={"changed": changed}, reason=reason.strip())
    for field, change in changed.items():
        setattr(row, field, change["new"])
    row.updated_by_id = actor.user.id
    session.flush()
