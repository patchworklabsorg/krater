"""Production lends a partner's machine to staging, and takes it back (docs/compute/partner.md "Shared with staging").

A machine can be lent when it has a second agent, for staging (`PartnerMachine.loan` isn't null). An admin releases
it with `release`, also while jobs run on it: they save, move to other machines, and only then the machine goes.
`lend_kind` is the order, and `loan` is what the agent says of it. From the order on the machine gets no job here.

Krater can also lend by itself (`balance`): machines that were idle for `IDLE_FOR`, while no job waits for one. When a
job does, it takes one back (`recall`), but never one of a `FORCED` loan.

Each Krater counts the jobs that it ran, so a lent machine's hours are staging's.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Iterable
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
AUDIT_RECALLED = "partner_machine_recalled"

#: What the agent says (`runner/lend.go`).
HOME = "home"
STATES = (HOME, "leaving", "lent", "returning")

#: Why a machine is lent. `IDLE`: Krater did it by itself, and production may take it back when a job waits for it, or
#: when it has too few free ones. `ADMIN`: an admin did, and production may take it back when a job waits for it.
#: `FORCED`: it stays until its time is over, or an admin takes it back.
IDLE = "idle"
ADMIN = "admin"
FORCED = "forced"
RECALLABLE = (IDLE, ADMIN)

#: How long nothing ran on a machine before Krater lends it by itself.
IDLE_FOR = timedelta(minutes=30)
#: How many free machines it keeps here, when no admin set it.
KEEP = 2
#: What must be left of the site's window for a loan to be worth it.
WINDOW_LEFT = timedelta(hours=2)
#: A machine whose loan ended is back within this. Staging's agent has 5.5 minutes, then its files are removed. One that
#: isn't back by then has a fault, and no job waits for it.
BACK_WITHIN = timedelta(minutes=20)

HOURS_MAX = 7 * 24
#: How long after the order its jobs must be gone. They are asked to save at once.
SAVES_WITHIN = timedelta(minutes=15)


def possible(session: Session) -> bool:
    """Whether a machine here can be lent, or was. Until then the admin pages say nothing of loans."""
    can = sa.or_(PartnerMachine.loan.is_not(None), PartnerMachine.lend_ended_at.is_not(None))
    return session.scalar(sa.select(PartnerMachine.id).where(can).limit(1)) is not None


def ends_at(machine: PartnerMachine, closes: datetime | None) -> datetime | None:
    """When a job on `machine` must be gone: at the end of the site's window, or sooner when it is to be lent."""
    if machine.lend_at is None or closes is None:
        return closes
    return min(closes, machine.lend_at + SAVES_WITHIN)


def clear(machine: PartnerMachine, *, now: datetime) -> None:
    machine.lend_kind = machine.lend_at = machine.lend_until = None
    machine.lend_ended_at = now


def comes_back(machine: PartnerMachine, *, now: datetime) -> bool:
    """Its loan is over, and staging is about to give it back."""
    return (
        machine.lend_kind is None
        and machine.loan not in (None, HOME)
        and machine.lend_ended_at is not None
        and now - machine.lend_ended_at < BACK_WITHIN
    )


def recall(session: Session, machine_ids: Iterable[uuid.UUID], *, why: str, now: datetime) -> int:
    """Take back those of the machines whose loan production may end. In one order, as jobs are assigned."""
    count = 0
    for machine in session.scalars(
        sa.select(PartnerMachine)
        .where(PartnerMachine.id.in_(list(machine_ids)), PartnerMachine.lend_kind.in_(RECALLABLE))
        .order_by(PartnerMachine.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ):
        if machine.lend_kind == ADMIN:  # an admin asked for this loan
            audit.record(session, None, AUDIT_RECALLED, payload={"machine": machine.name}, reason=why)
        logger.info("krater.partner: %s: a machine is taken back from staging: %s", machine.site_code, why)
        clear(machine, now=now)
        count += 1
    session.flush()
    return count


def balance(
    session: Session,
    *,
    most: int | None,
    keep: int | None,
    lend: bool,
    held: set[str],
    fresh_since: datetime,
    open_until: Callable[[PartnerMachine], datetime | None],
    now: datetime,
) -> None:
    """Lend machines that have been idle, `most` at once with those that an admin lent, and keep `keep` free ones here:
    with fewer, take some back. `lend`: no job waits for a machine. `held`: the names of those kept for a job to come.
    `most` is `None`: end what was lent by itself."""
    keep = KEEP if keep is None else keep
    machines = list(session.scalars(sa.select(PartnerMachine).order_by(PartnerMachine.busy_at, PartnerMachine.id)))
    windows = {machine.id: open_until(machine) for machine in machines}
    ours = [machine for machine in machines if machine.lend_kind == IDLE]
    lent = [machine for machine in machines if machine.lend_kind is not None]
    if most is None:
        recall(session, [machine.id for machine in ours], why="Krater lends no machines by itself any more", now=now)
        return
    shut = [machine for machine in ours if windows[machine.id] is None]
    recall(session, [machine.id for machine in shut], why="the site's window is closed", now=now)
    ours = [machine for machine in ours if machine not in shut]
    lent = [machine for machine in lent if machine not in shut]

    used = set(session.scalars(sa.select(PartnerAssignment.machine_id).where(PartnerAssignment.released_at.is_(None))))
    free = [
        machine
        for machine in machines
        if machine.trusted
        and machine.available
        and machine.lend_kind is None
        and machine.last_seen_at >= fresh_since
        and machine.id not in used
        and machine.name not in held
        and windows[machine.id] is not None
    ]
    coming = sum(comes_back(machine, now=now) for machine in machines)
    back = max(keep - len(free) - coming, len(lent) - most, 0)
    if back:
        recall(session, [machine.id for machine in ours[:back]], why="too few machines are free here", now=now)
        return
    if not lend:
        return
    idle = [
        machine.id
        for machine in free
        if machine.loan == HOME
        and machine.busy_at is not None
        and now - machine.busy_at >= IDLE_FOR
        and windows[machine.id] - now >= WINDOW_LEFT
    ]
    for machine_id in sorted(idle[: max(min(most - len(lent), len(free) - keep), 0)]):
        machine = session.scalar(
            sa.select(PartnerMachine)
            .where(PartnerMachine.id == machine_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        taken = session.scalar(
            sa.select(PartnerAssignment.id)
            .where(PartnerAssignment.machine_id == machine_id, PartnerAssignment.released_at.is_(None))
            .limit(1)
        )
        if machine is None or taken is not None or machine.lend_kind is not None or not machine.available:
            continue  # something came meanwhile
        machine.lend_kind, machine.lend_at, machine.lend_until = IDLE, now, None
        logger.info("krater.partner: %s: an idle machine is lent to staging", machine.site_code)
    session.flush()


def answer(machine: PartnerMachine, *, empty: bool, now: datetime) -> bool:
    """Whether the agent should lend the machine now. `empty`: no job of Krater's is on it any more. The caller holds
    the machine's lock. An order whose time is over ends here."""
    if machine.lend_until is not None and now >= machine.lend_until:
        logger.info("krater.partner: %s: a loan to staging is over", machine.site_code)
        clear(machine, now=now)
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


def take_back(session: Session, actor: Actor, machine_id: uuid.UUID, *, reason: str, now: datetime) -> PartnerMachine:
    """End the loan. Staging's jobs save, and the machine gets jobs here again once its agent says that it is back."""
    machine = _locked(session, actor, machine_id, {} if reason.strip() else {"reason": "A reason is required."})
    if machine.lend_kind is None:
        raise InvalidState(f"{machine.name} isn't lent to staging.")
    payload = {"machine": machine.name, "kind": machine.lend_kind}
    clear(machine, now=now)
    audit.record(session, actor, AUDIT_TAKEN_BACK, payload=payload, reason=reason.strip())
    session.flush()
    return machine


__all__ = [
    "ADMIN",
    "FORCED",
    "HOME",
    "HOURS_MAX",
    "IDLE",
    "KEEP",
    "RECALLABLE",
    "STATES",
    "answer",
    "balance",
    "clear",
    "comes_back",
    "ends_at",
    "possible",
    "recall",
    "release",
    "take_back",
]
