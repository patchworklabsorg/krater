"""Production lends a partner's machine to staging, and takes it back (docs/compute/partner.md "Shared with staging").

A machine can be lent when it has a second agent, for staging (`PartnerMachine.loan` isn't null). An admin releases
it with `release`, also while jobs run on it: they save, move to other machines, and only then the machine goes.
`lend_kind` is the order, and `loan` is what the agent says of it. From the order on the machine gets no job here.

Each Krater counts the jobs that it ran, so a lent machine's hours are staging's.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.orm import Session

from krater.models import PartnerAssignment, PartnerMachine
from krater.services import audit
from krater.services.actor import Actor
from krater.services.errors import InvalidState, NotAllowed, NotFound, ValidationFailed

logger = logging.getLogger(__name__)

AUDIT_RELEASED = "partner_machine_released_to_staging"
AUDIT_TAKEN_BACK = "partner_machine_taken_back"

#: What the agent says (`runner/lend.go`).
HOME = "home"
STATES = (HOME, "leaving", "lent", "returning")

#: Why a machine is lent. `ADMIN`: production may take it back when a job waits for it. `FORCED`: it stays until its
#: time is over, or an admin takes it back.
ADMIN = "admin"
FORCED = "forced"

HOURS_MAX = 7 * 24
#: How long after the order its jobs must be gone. The scheduler asks them to save when the policy's box sync deadline
#: is left of it, so at once when that is 15 minutes or more.
SAVES_WITHIN = timedelta(minutes=15)


def ends_at(machine: PartnerMachine, closes: datetime | None) -> datetime | None:
    """When a job on `machine` must be gone: at the end of the site's window, or sooner when it is to be lent."""
    if machine.lend_at is None or closes is None:
        return closes
    return min(closes, machine.lend_at + SAVES_WITHIN)


def clear(machine: PartnerMachine) -> None:
    machine.lend_kind = machine.lend_at = machine.lend_until = None


def answer(machine: PartnerMachine, *, empty: bool, now: datetime) -> bool:
    """Whether the agent should lend the machine now. `empty`: no job of Krater's is on it any more. The caller holds
    the machine's lock. An order whose time is over ends here."""
    if machine.lend_until is not None and now >= machine.lend_until:
        logger.info("krater.partner: %s: a loan to staging is over", machine.site_code)
        clear(machine)
    return machine.lend_kind is not None and machine.loan is not None and empty


def _locked(session: Session, actor: Actor, machine_id: uuid.UUID, errors: dict[str, str]) -> PartnerMachine:
    if not actor.is_admin:
        raise NotAllowed("Only an admin may lend a partner machine to staging.")
    if errors:
        raise ValidationFailed(errors)
    machine = session.scalar(
        sa.select(PartnerMachine)
        .where(PartnerMachine.id == machine_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if machine is None:
        raise NotFound("No such machine.")
    return machine


def release(
    session: Session,
    actor: Actor,
    machine_id: uuid.UUID,
    *,
    hours: int | None,
    keep: bool,
    stop_jobs: bool,
    reason: str,
    now: datetime,
) -> PartnerMachine:
    """Lend the machine to staging for `hours`. `keep`: also when a job waits for it here. `stop_jobs`: also when jobs
    run on it, which then save and move. On a machine that is lent already this sets a new end."""
    errors = {}
    if hours is None or not 1 <= hours <= HOURS_MAX:
        errors["hours"] = f"Enter 1 to {HOURS_MAX} hours."
    if not reason.strip():
        errors["reason"] = "A reason is required."
    machine = _locked(session, actor, machine_id, errors)
    if machine.loan is None:
        raise InvalidState(f"{machine.name} has no agent for staging, so it can't be lent.")
    if not machine.trusted:
        raise InvalidState(f"{machine.name} isn't approved here.")
    jobs = session.scalar(
        sa.select(sa.func.count())
        .select_from(PartnerAssignment)
        .where(PartnerAssignment.machine_id == machine.id, PartnerAssignment.ended_at.is_(None))
    )
    if jobs and not stop_jobs:
        raise InvalidState(
            f"{machine.name} has {jobs} running job{'' if jobs == 1 else 's'}. Tick the box to stop them: they save "
            "first and go on elsewhere."
        )
    machine.lend_kind = FORCED if keep else ADMIN
    machine.lend_at = machine.lend_at or now
    machine.lend_until = now + timedelta(hours=hours)
    payload = {"machine": machine.name, "hours": hours, "kind": machine.lend_kind, "jobs": jobs}
    audit.record(session, actor, AUDIT_RELEASED, payload=payload, reason=reason.strip())
    session.flush()
    return machine


def take_back(session: Session, actor: Actor, machine_id: uuid.UUID, *, reason: str) -> PartnerMachine:
    """End the loan. Staging's jobs save, and the machine gets jobs here again once its agent says that it is back."""
    machine = _locked(session, actor, machine_id, {} if reason.strip() else {"reason": "A reason is required."})
    if machine.lend_kind is None:
        raise InvalidState(f"{machine.name} isn't lent to staging.")
    payload = {"machine": machine.name, "kind": machine.lend_kind}
    clear(machine)
    audit.record(session, actor, AUDIT_TAKEN_BACK, payload=payload, reason=reason.strip())
    session.flush()
    return machine


__all__ = ["ADMIN", "FORCED", "HOME", "HOURS_MAX", "STATES", "answer", "clear", "ends_at", "release", "take_back"]
